#!/usr/bin/env python3
"""State layer: paths, constants, locking, JSON IO, journal, process identity.

Split out of send_replies.py (2026-12-07) so the claim / deliver / settle
layers stop re-implementing the same read, atomic write and file lock.
Every path and timeout is defined here once. Nothing here sends anything.
"""
import fcntl
import json
import os
import socket
import time
from contextlib import contextmanager

BRIDGE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(BRIDGE_DIR, "bridge_config.json")
INBOX = os.path.join(BRIDGE_DIR, "inbox.jsonl")
PROCESSED = os.path.join(BRIDGE_DIR, "processed.json")
PROCESSING = os.path.join(BRIDGE_DIR, "processing.json")
REPLIES = os.path.join(BRIDGE_DIR, "replies.jsonl")
TO_REPLY = os.path.join(BRIDGE_DIR, "to_reply.json")
LOCK = os.path.join(BRIDGE_DIR, ".state.lock")
SENDING = os.path.join(BRIDGE_DIR, "sending.json")
ACKED = os.path.join(BRIDGE_DIR, "acked.json")

# Per-send subprocess timeouts. Media is much slower than text: bridge.py
# send-image/send-file/send-video can spend 60 s encrypting (openssl), then
# two getuploadurl (20 s) + two CDN uploads (120 s) + 2 s backoff, then
# sendmessage (30 s) -- 372 s worst case before process startup. The old
# 360 s cap could kill the child exactly while sendmessage was in flight and
# then report "definitely not sent", which is a duplicate on retry.
def _cfg_int(key, default):
    """Read a positive int from bridge_config.json, falling back quietly.

    bridge_config.json is the single source of truth for these timing
    constants (README/AGENTS already claim it is). send_replies.py runs as a
    new process per round, so the values are re-read every time; editing the
    config takes effect without touching code.
    """
    try:
        with open(CONFIG) as f:
            val = int(json.load(f).get(key, default))
        return val if val > 0 else default
    except (OSError, ValueError, TypeError, AttributeError):
        return default


SEND_TIMEOUT_TEXT = _cfg_int("send_timeout_text_secs", 180)
SEND_TIMEOUT_MEDIA = _cfg_int("send_timeout_media_secs", 420)
CLAIM_TTL_SECS = _cfg_int("claim_ttl_secs", 480)  # floor: covers one 420 s media send plus slack
MAX_CLAIM_TTL_SECS = _cfg_int("max_claim_ttl_secs", 1800)

JOURNAL = os.path.join(BRIDGE_DIR, "sending_lines.jsonl")
UNCONFIRMED = os.path.join(BRIDGE_DIR, "unconfirmed_sends.jsonl")
MEDIA_RETRY = os.path.join(BRIDGE_DIR, "media_retry.jsonl")
MEDIA_RETRY_MAX_ATTEMPTS = _cfg_int("media_retry_max_attempts", 3)
MEDIA_RETRY_DELAY = _cfg_int("media_retry_delay_secs", 90)

JOURNAL_COMPACT_MIN_LINES = 5000
JOURNAL_MAX_AGE_SECS = 7 * 86400
# unconfirmed_sends.jsonl is evidence, not a queue; cap it so a pathological
# streak cannot fill the disk, keeping exactly one previous generation.
UNCONFIRMED_MAX_BYTES = 1024 * 1024

KIND_RANK = {"ack": 0, "status": 1, "final": 2}
MEDIA_FIELDS = (("image", "send-image"), ("file", "send-file"),
                ("video", "send-video"))
MEDIA_CMD_FIELD = {"send-image": "image", "send-file": "file",
                   "send-video": "video"}


class StateCorrupt(Exception):
    """A state file exists but cannot be trusted.

    Missing files are a fresh install (empty state); an unreadable or
    wrongly-shaped one is a state error. Callers fail closed: no claim, no
    truncation, no overwrite, because "empty" would replay all history.
    """


@contextmanager
def state_lock():
    """Exclusive lock on .state.lock. Never nest two of these."""
    fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def load_sending(now):
    """sending.json with expired claims already dropped."""
    return prune_claims(load_json(SENDING, {}), now)


def prune_claims(sending, now):
    """Drop claims whose own expiry has passed (shared by every claim site)."""
    if not isinstance(sending, dict):
        return {}
    return {k: v for k, v in sending.items()
            if isinstance(v, dict) and isinstance(v.get("at"), int)
            and (v.get("expires_ts") or v["at"] + CLAIM_TTL_SECS) > now}


# --- process identity -----------------------------------------------------
# A bare pid cannot tell "the sender that claimed this" from "an unrelated
# process that later reused that pid". Identity = host + boot id + pid +
# process start time; all of them must match for the owner to be alive.
def _boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return ""


def _proc_start(pid):
    """Field 22 (starttime) of /proc/<pid>/stat, or None."""
    try:
        with open("/proc/%d/stat" % int(pid)) as f:
            data = f.read()
        rest = data[data.rfind(")") + 2:].split()
        return int(rest[19])
    except (OSError, ValueError, IndexError, TypeError):
        return None


def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def run_identity():
    return {"pid": os.getpid(), "boot": _boot_id(),
            "start": _proc_start(os.getpid()), "host": socket.gethostname()}


def identity_alive(ident):
    """True only when the recorded run is still that same live process."""
    if not isinstance(ident, dict):
        return False
    host = ident.get("host")
    if host and host != socket.gethostname():
        return False
    boot = ident.get("boot")
    if boot and _boot_id() and boot != _boot_id():
        return False
    pid = ident.get("pid")
    if not _pid_alive(pid):
        return False
    start = ident.get("start")
    if start is not None:
        live = _proc_start(pid)
        if live is not None and live != start:
            return False   # pid reused by an unrelated process
    return True


def torn_tail(fd):
    """True when the file does not end in a newline (a torn last write).

    A half-finished append (ENOSPC, power loss) leaves a fragment without a
    newline; the next append would be glued onto it and both become one
    unparseable line that every reader skips. Appenders start a fresh line
    first, so only the fragment is lost.
    """
    try:
        size = os.fstat(fd).st_size
        return size > 0 and os.pread(fd, 1, size - 1) != b"\n"
    except OSError:
        return False


def _append_jsonl(f, records):
    if torn_tail(f.fileno()):
        f.write("\n")
    for r in records:
        f.write(json.dumps(r, ensure_ascii=False) + "\n")
    f.flush()
    os.fsync(f.fileno())


def append_unconfirmed(records):
    """Append loss records, rotating the file once it passes the cap."""
    records = [r for r in records if r]
    if not records:
        return False
    try:
        if os.path.exists(UNCONFIRMED) and os.path.getsize(UNCONFIRMED) > UNCONFIRMED_MAX_BYTES:
            os.replace(UNCONFIRMED, UNCONFIRMED + ".1")
    except OSError:
        pass
    try:
        with open(UNCONFIRMED, "a+", encoding="utf-8") as f:
            _append_jsonl(f, records)
        return True
    except OSError:
        return False


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default

def load_processed():
    """Read processed.json, failing closed on corruption.

    send_state is the single state reader for the send layers; returning
    [] for a truncated file would re-answer every message in the inbox.
    A missing file is a fresh install and is fine.
    """
    if not os.path.exists(PROCESSED):
        return []
    try:
        with open(PROCESSED) as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise StateCorrupt("processed.json is unreadable: %s" % e)
    if not isinstance(data, list):
        raise StateCorrupt("processed.json is not a JSON array")
    return data

def atomic_write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, ensure_ascii=False)
        # Flush before the rename: without fsync a power cut can leave an
        # empty or truncated .json file behind the atomic rename, and an
        # empty processed.json replays history (every message re-answered).
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)

def atomic_write_lines(path, records):
    """Atomically rewrite a JSONL file and fsync it before the rename."""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

def read_lines(path):
    out = []
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except FileNotFoundError:
        pass
    return out

@contextmanager
def journal_file(mode):
    """Open the journal's *current* inode with an exclusive flock on it.

    compact_journal rewrites the journal with os.replace, and senders run
    concurrently (serve's trigger_sender has no throttle). Without a lock
    an append that lands between the compactor's read and its rename goes
    into the old, now unlinked inode and vanishes: a lost "claimed" record
    is a crash that leaves no trace, a lost outcome record is a false
    "unconfirmed" report later. .state.lock cannot be used here because
    journal_append is called both inside it (claim) and outside it
    (deliver), and flock does not nest.

    Appenders and the compactor take a flock on the journal file itself.
    An appender that was waiting on the old inode while it was replaced
    sees the inode change once it gets the lock, and reopens the new file.
    """
    while True:
        f = open(JOURNAL, mode, encoding="utf-8")
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            cur = os.fstat(f.fileno())
            try:
                disk = os.stat(JOURNAL)
                same = (cur.st_ino, cur.st_dev) == (disk.st_ino, disk.st_dev)
            except FileNotFoundError:
                same = False
        except BaseException:
            f.close()
            raise
        if same:
            break
        f.close()   # replaced while we waited: retry on the new file
    try:
        yield f
    finally:
        f.close()   # closing the file releases the flock


def journal_append(records):
    """Durably record what was claimed and how each send ended.

    Claiming rewrites replies.jsonl, so without this a process killed
    mid-send (machine swaps every ~2 h, kills by PID) leaves the claimed
    replies nowhere: no file, no retry, no trace. Appended and fsynced
    before the rewrite for exactly that reason. A failure is reported to
    the claim layer, which then aborts without removing any line.
    """
    records = [r for r in records if r]
    if not records:
        return False
    try:
        with journal_file("a+") as f:
            _append_jsonl(f, records)
        return True
    except OSError:
        return False

def recover_journal(now=None):
    """Name the replies a dead run claimed but never reported an outcome for.

    Reads the journal, keeps the last state per claim key, and returns the
    ones still marked "claimed" whose owning pid is gone and whose claim is
    older than its TTL. They are copied to unconfirmed_sends.jsonl and
    reported, but never re-sent: after a crash an interrupted send and a
    completed one look exactly alike, and a duplicate reply is worse than a
    logged, visible loss.
    """
    now = int(time.time() if now is None else now)
    # Find-and-mark under .state.lock. Senders run concurrently (serve's
    # trigger_sender has no throttle, plus the worker's own run and the
    # scheduled media retry); without the lock two runs that start
    # together both read the same "claimed" record before either writes
    # "unconfirmed", and the loss is reported twice (two rows in
    # unconfirmed_sends.jsonl, two WARNINGs) for one missing reply.
    # journal_append takes the journal's own flock inside this, exactly as
    # claim_replies does; compaction stays outside.
    with state_lock():
        lost = _find_and_mark_lost(now)
    compact_journal(now)
    return lost


def _find_and_mark_lost(now):
    states = {}
    try:
        with open(JOURNAL) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue   # would raise and block every sender run
                key = rec.get("ckey")
                if key:
                    states[key] = rec
    except FileNotFoundError:
        return []
    lost = []
    for key, rec in states.items():
        if rec.get("state") != "claimed":
            continue
        ttl = rec.get("expires_ts") or (int(rec.get("at") or 0) + CLAIM_TTL_SECS)
        if now < ttl:
            continue   # the run that claimed it may still be sending
        ident = rec.get("ident")
        if ident is not None:
            # Identity, not the bare pid: a reused pid must not pass for
            # the crashed run that claimed this line.
            if identity_alive(ident):
                continue
        elif _pid_alive(rec.get("pid")):
            continue
        lost.append(rec)
    if lost:
        journal_append([dict(r, state="unconfirmed", reported_ts=now) for r in lost])
        append_unconfirmed(lost)
    return lost

def compact_journal(now=None):
    """Keep the journal bounded without losing an unresolved claim.

    recover_journal only ever looks at the LAST record per claim key, so
    dropping superseded records changes no decision. Settled records older
    than JOURNAL_MAX_AGE_SECS are dropped for good; a record still marked
    "claimed" is always kept, however old, because that is the only
    evidence that a reply may have been lost.

    Runs only when the file is large, and rewrites atomically: the journal
    is the crash-forensics log, it must never be left half-written.
    """
    now = int(time.time() if now is None else now)
    try:
        # Read, filter and replace under the journal's own lock, so no
        # concurrent journal_append can land in the inode being replaced.
        with journal_file("r") as f:
            return _compact_locked(f, now)
    except OSError:
        return False


def _compact_locked(f, now):
    lines = [ln for ln in f.read().splitlines() if ln.strip()]
    if len(lines) < JOURNAL_COMPACT_MIN_LINES:
        return False
    last = {}
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        key = rec.get("ckey") or ("anon:%s" % rec.get("at"))
        last[key] = rec
    kept = []
    for rec in last.values():
        if rec.get("state") == "claimed":
            kept.append(rec)
            continue
        try:
            at = int(rec.get("at") or 0)
        except (TypeError, ValueError):
            at = 0
        if now - at <= JOURNAL_MAX_AGE_SECS:
            kept.append(rec)
    # Same fsync-then-rename as every other rewrite; also removes the
    # .tmp on failure (the old inline copy left it behind).
    atomic_write_lines(JOURNAL, kept)
    return True
