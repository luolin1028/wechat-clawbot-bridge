#!/usr/bin/env python3
"""Prepare the reply task for the WeChat worker (mechanical, no LLM).

Reads inbox.jsonl, processed.json, processing.json, and the existing
to_reply.json. Computes unprocessed messages (in inbox, not processed,
not freshly in-progress) and MERGES them into to_reply.json — it never
deletes a pending task (an earlier version overwrote to_reply.json,
which wiped a task when a second prepare ran before the worker read it).
Newly added messages are marked in-progress in processing.json
(atomic, under a file lock). Entries whose message is now in
processed.json are dropped from to_reply.json. A surviving task whose
in-progress mark is stale (or missing) gets its timestamp refreshed so
the hook wakes at most one rescue worker per 120 s window instead of one
per tick. Self-heal: a message that is freshly in-progress but missing
from to_reply.json gets its task re-created.

Each task carries a "tier" (2026-12-06 speed fix): "light" for plain
greetings / acknowledgements / laughter / pure emoji with no image, no
task verb and no deictic word; everything else is "full". The tier is
decided here, in the scheduler, never by the worker judging itself
(by the time the worker starts, its context is already loaded, so a
prompt-level judgement would be too late). Conservative on purpose:
a complex task sent down the light path costs correctness, a simple
greeting sent down the full path only costs speed.

Prints {"count": N, "message_ids": [...], "added": [...],
"tiers": {"light": n, "full": m}} where N is the number of messages
in to_reply.json after merging and "added" lists the ids newly inserted
into to_reply.json by this run (self-healed tasks are not counted: they
were queued before, so they may already have been acknowledged).
Exit 0 unless files are broken.
"""
import fcntl
import json
import os
import sys
import time

BRIDGE_DIR = os.path.dirname(os.path.abspath(__file__))
INBOX = os.path.join(BRIDGE_DIR, "inbox.jsonl")
PROCESSED = os.path.join(BRIDGE_DIR, "processed.json")
PROCESSING = os.path.join(BRIDGE_DIR, "processing.json")
TO_REPLY = os.path.join(BRIDGE_DIR, "to_reply.json")
LOCK = os.path.join(BRIDGE_DIR, ".state.lock")
CONFIG = os.path.join(BRIDGE_DIR, "bridge_config.json")
# "Fresh in-progress" window, in seconds, read from bridge_config.json so
# this script, the hook and touch_processing.py can never disagree (the
# old hardcoded hook 600 s vs prepare 120 s mismatch is what let a
# stranded message wait 10 minutes). A live worker refreshes its own mark
# every worker_touch_secs, so the window only has to be comfortably
# longer than that plus the longest single blocking tool call.
DEFAULT_STALE_SECS = 120  # fallback only; bridge_config.json wins


def load_stale_secs():
    try:
        with open(CONFIG) as f:
            cfg = json.load(f)
        val = int(cfg.get("stale_secs", DEFAULT_STALE_SECS))
        return val if val > 0 else DEFAULT_STALE_SECS
    except (OSError, ValueError, TypeError):
        return DEFAULT_STALE_SECS


STALE_SECS = load_stale_secs()


# --- Tier classification (2026-12-06 speed fix) ---------------------------
# Light only when the message is plainly a greeting / acknowledgement /
# laughter / pure emoji. Anything else is full.
LIGHT_TOKENS_2 = ("你好", "您好", "在吗", "在么", "哈喽", "好的", "收到",
                  "谢谢", "谢了", "哈哈", "嘿嘿", "呵呵", "嘻嘻", "嗯嗯")
LIGHT_TOKENS_1 = ("在", "嗨", "嗯", "好", "哈", "嘿", "呵", "嘻")
LIGHT_LATIN = ("hello", "hi", "ok")
# Any of these in the text means the user wants something done.
TASK_VERBS = ("查", "帮", "发", "改", "做", "部署", "装", "写", "搜",
              "找", "买", "订")
# Deictic words: the reply needs earlier context to make sense.
DEIXIS = ("上次", "之前", "刚才", "这个", "那个", "那")
TRAILING_PARTICLES = ("呀", "啊", "哦", "呢", "吧", "啦", "哟", "哇")
_STRIP_CHARS = set(" \t\n\r。，、；：？！·…—-「」『』（）《》〈〉\"'“”‘’"
                   "!?.,;:()[]{}~～")


def _is_emoji(ch):
    o = ord(ch)
    return (0x1F000 <= o <= 0x1FAFF or 0x2600 <= o <= 0x27BF
            or 0x2B00 <= o <= 0x2BFF or o in (0xFE0F, 0x200D, 0x20E3))


def _segment_light(s):
    """True if s can be split entirely into light greeting tokens."""
    tokens = sorted(
        list(LIGHT_TOKENS_2) + list(LIGHT_LATIN) + list(LIGHT_TOKENS_1),
        key=len, reverse=True)
    i = 0
    while i < len(s):
        for tok in tokens:
            if s.startswith(tok, i):
                i += len(tok)
                break
        else:
            return False
    return i > 0


def classify_tier(text, has_image):
    """'light' or 'full'. Conservative: only explicitly simple -> light."""
    if has_image:
        return "full"
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    raw = text.strip()
    if not raw:
        return "full"
    for v in TASK_VERBS:
        if v in raw:
            return "full"
    for d in DEIXIS:
        if d in raw:
            return "full"
    nospace = "".join(ch for ch in raw if not ch.isspace())
    if nospace and all(_is_emoji(ch) for ch in nospace):
        return "light"
    norm = "".join(ch for ch in raw.lower()
                   if ch not in _STRIP_CHARS and not _is_emoji(ch))
    while norm and norm.endswith(TRAILING_PARTICLES):
        for p in TRAILING_PARTICLES:
            if norm.endswith(p):
                norm = norm[:-len(p)]
                break
    if not norm:
        return "full"
    return "light" if _segment_light(norm) else "full"


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def load_processed():
    """Read processed.json, failing closed on corruption.

    An empty or truncated processed.json used to be read as "nothing was
    ever answered", which re-queues the whole inbox and re-answers history.
    A missing file is a fresh install and is fine; an unreadable one is a
    state error the hook must see as a failed prepare, not as "reply to
    every message ever received".
    """
    if not os.path.exists(PROCESSED):
        return []
    with open(PROCESSED) as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError("processed.json is not a JSON array")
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


def main():
    lock_fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            processed = load_processed()
        except (OSError, ValueError) as e:
            # Do not touch any state file: replaying history is worse than
            # staying silent until a human fixes processed.json.
            print("prepare_reply: refusing to run: %s" % e, file=sys.stderr)
            return 2
        processed_set = set(str(x) for x in processed)
        processing = load_json(PROCESSING, {})
        if not isinstance(processing, dict):
            processing = {}
        processing = {str(k): v for k, v in processing.items()}
        now = int(time.time())
        fresh = {k for k, v in processing.items()
                 if isinstance(v, int) and v > now - STALE_SECS}

        inbox = []
        try:
            with open(INBOX) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        inbox.append(json.loads(line))
                    except ValueError:
                        continue
        except FileNotFoundError:
            pass
        by_id = {}
        for entry in inbox:
            if not isinstance(entry, dict):
                continue
            mid = str(entry.get("message_id") or "")
            if mid and mid not in by_id:
                by_id[mid] = entry

        # Existing pending tasks (preserve them; never wipe).
        existing = load_json(TO_REPLY, [])
        if not isinstance(existing, list):
            existing = []
        merged = []
        merged_ids = set()
        for e in existing:
            if not isinstance(e, dict):
                continue
            mid = str(e.get("message_id") or "")
            if not mid or mid in merged_ids:
                continue
            if mid in processed_set:
                continue  # already answered; drop from the task list
            merged_ids.add(mid)
            if e.get("tier") not in ("light", "full"):
                e["tier"] = classify_tier(e.get("text", ""),
                                          bool(e.get("image_paths")))
            merged.append(e)
            # A pending task that is not fresh in processing.json means the
            # worker that owned it died. Keep the task (never wipe) and
            # refresh its in-progress timestamp so the hook does not wake a
            # rescue worker on every tick after this one; the stale_secs
            # window then applies to the new worker.
            if mid not in fresh:
                processing[mid] = now

        # Add newly discovered unprocessed messages.
        added = []
        for mid, entry in by_id.items():
            mid = str(mid)
            if mid in processed_set or mid in fresh or mid in merged_ids:
                continue
            task = {
                "message_id": mid,
                "from_user_id": entry.get("from_user_id", ""),
                "context_token": entry.get("context_token", ""),
                "text": entry.get("text", ""),
                "tier": classify_tier(entry.get("text", ""),
                                      bool(entry.get("image_paths"))),
            }
            if entry.get("image_paths"):
                task["image_paths"] = list(entry["image_paths"])
            merged.append(task)
            merged_ids.add(mid)
            processing[mid] = now
            added.append(mid)

        # Self-heal: freshly in-progress but missing from to_reply
        # (task lost) -> re-create the task from inbox.
        for mid, ts in list(processing.items()):
            mid = str(mid)
            if mid in processed_set or mid in merged_ids:
                continue
            if not isinstance(ts, int) or ts <= now - STALE_SECS:
                continue
            entry = by_id.get(mid) or by_id.get(str(mid))
            if not entry:
                continue
            task = {
                "message_id": mid,
                "from_user_id": entry.get("from_user_id", ""),
                "context_token": entry.get("context_token", ""),
                "text": entry.get("text", ""),
                "tier": classify_tier(entry.get("text", ""),
                                      bool(entry.get("image_paths"))),
            }
            if entry.get("image_paths"):
                task["image_paths"] = list(entry["image_paths"])
            merged.append(task)
            merged_ids.add(mid)

        atomic_write(PROCESSING, processing)
        atomic_write(TO_REPLY, merged)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
    tiers = {"light": 0, "full": 0}
    for t in merged:
        tiers["light" if t.get("tier") == "light" else "full"] += 1
    print(json.dumps({"count": len(merged),
                      "message_ids": [t["message_id"] for t in merged],
                      "added": added, "tiers": tiers},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
