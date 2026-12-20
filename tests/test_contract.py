#!/usr/bin/env python3
"""Offline contract tests for the WeChat ClawBot bridge.

No network. Copies the scripts under test into a temp directory and
stubs bridge.py send with controllable exit codes.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = [
    "prepare_reply.py",
    "send_replies.py",
    "linger_watch.py",
    "touch_processing.py",
    "mark_worker_started.py",
    "reply_and_linger.py",
    "send_state.py",
    "send_claim.py",
    "send_deliver.py",
    "send_settle.py",
    "bridge_config.json",
]


def write(path, data):
    path = Path(path)
    if isinstance(data, (dict, list)):
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    else:
        path.write_text(data, encoding="utf-8")


def load(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return default


def append_jsonl(path, obj):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


STUB_BRIDGE = r'''
#!/usr/bin/env python3
import json, os, sys
# Exit code is taken from $BRIDGE_SEND_RC (default 0).
# Records each invocation in send_calls.jsonl in this directory.
rc = int(os.environ.get("BRIDGE_SEND_RC", "0"))
rec = {"argv": sys.argv[1:], "rc": rc}
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "send_calls.jsonl"), "a") as f:
    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
sys.exit(rc)
'''


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bridge-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for name in SCRIPTS:
            shutil.copy(REPO / name, self.tmp / name)
        (self.tmp / "bridge.py").write_text(STUB_BRIDGE, encoding="utf-8")
        os.chmod(self.tmp / "bridge.py", 0o755)

    def run_py(self, script, *args, env=None, timeout=10):
        cmd = [sys.executable, str(self.tmp / script), *args]
        run_env = os.environ.copy()
        if env:
            run_env.update(env)
        proc = subprocess.run(
            cmd, cwd=self.tmp, capture_output=True, text=True,
            timeout=timeout, env=run_env)
        return proc

    def out_json(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        line = proc.stdout.strip().splitlines()[-1]
        return json.loads(line)

    def seed_message(self, mid="m1", text="hello",
                     user="u1", token="tok1"):
        append_jsonl(self.tmp / "inbox.jsonl", {
            "message_id": mid,
            "from_user_id": user,
            "context_token": token,
            "text": text,
            "ts": int(time.time()),
        })

    # ----- non-object rows ----------------------------------------------
    def test_non_object_rows_do_not_block_the_pipeline(self):
        """A JSONL row that parses but is not an object (e.g. `[1]`) used
        to raise AttributeError in load_lookup, recover_journal,
        prepare_reply and linger_watch: one bad row blocked every send."""
        (self.tmp / "inbox.jsonl").write_text("[1]\n", encoding="utf-8")
        self.seed_message("m1")
        (self.tmp / "sending_lines.jsonl").write_text('"x"\n',
                                                      encoding="utf-8")
        self.assertEqual(self.run_py("prepare_reply.py").returncode, 0)
        watch = self.run_py("linger_watch.py", "0.2", "0.05")
        self.assertEqual(self.out_json(watch)["found_new_unprocessed"], ["m1"])
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "m1", "text": "hi"})
        data = self.out_json(self.run_py("send_replies.py"))
        self.assertEqual(data["sent"], ["m1"])

    # ----- linger_watch -------------------------------------------------
    def test_linger_reports_existing_unprocessed_immediately(self):
        """The 08:56 miss: a follow-up already in inbox at start must be
        found at once, not hidden as 'already known'."""
        self.seed_message("old")
        write(self.tmp / "processed.json", ["old"])
        self.seed_message("arrived-during-compose")
        t0 = time.time()
        proc = self.run_py("linger_watch.py", "5", "0.05")
        elapsed = time.time() - t0
        data = self.out_json(proc)
        self.assertEqual(data["found_new_unprocessed"],
                         ["arrived-during-compose"])
        self.assertLess(elapsed, 1.0)
        self.assertLess(data["elapsed_s"], 1.0)

    def test_linger_ignores_already_processed(self):
        self.seed_message("done")
        write(self.tmp / "processed.json", ["done"])
        proc = self.run_py("linger_watch.py", "0.3", "0.05")
        data = self.out_json(proc)
        self.assertEqual(data["found_new_unprocessed"], [])
        self.assertGreaterEqual(data["elapsed_s"], 0.3)

    def test_linger_detects_message_arriving_mid_wait(self):
        write(self.tmp / "processed.json", [])
        # Start the watcher, then drop a message in after a short delay.
        proc = subprocess.Popen(
            [sys.executable, str(self.tmp / "linger_watch.py"), "4", "0.05"],
            cwd=self.tmp, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True)
        time.sleep(0.2)
        self.seed_message("late")
        stdout, stderr = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, stderr)
        data = json.loads(stdout.strip().splitlines()[-1])
        self.assertEqual(data["found_new_unprocessed"], ["late"])
        self.assertLess(data["elapsed_s"], 3.0)

    def test_linger_stringifies_numeric_processed_ids(self):
        append_jsonl(self.tmp / "inbox.jsonl", {
            "message_id": "7", "from_user_id": "u",
            "context_token": "t", "text": "x", "ts": 1,
        })
        write(self.tmp / "processed.json", [7])  # number, not str
        proc = self.run_py("linger_watch.py", "0.2", "0.05")
        data = self.out_json(proc)
        self.assertEqual(data["found_new_unprocessed"], [])

    # ----- prepare_reply ------------------------------------------------
    def test_prepare_added_first_run_and_empty_rerun(self):
        self.seed_message("n1")
        first = self.out_json(self.run_py("prepare_reply.py"))
        self.assertEqual(first["added"], ["n1"])
        self.assertEqual(first["message_ids"], ["n1"])
        self.assertEqual(first["count"], 1)
        second = self.out_json(self.run_py("prepare_reply.py"))
        self.assertEqual(second["added"], [])
        self.assertEqual(second["message_ids"], ["n1"])

    def test_prepare_drops_processed_and_refreshes_stale(self):
        self.seed_message("keep")
        self.seed_message("done")
        write(self.tmp / "to_reply.json", [
            {"message_id": "keep", "from_user_id": "u1",
             "context_token": "tok1", "text": "hello"},
            {"message_id": "done", "from_user_id": "u1",
             "context_token": "tok1", "text": "hello"},
        ])
        write(self.tmp / "processed.json", ["done"])
        write(self.tmp / "processing.json",
              {"keep": int(time.time()) - 1000, "done": int(time.time())})
        before = int(time.time())
        data = self.out_json(self.run_py("prepare_reply.py"))
        self.assertEqual(data["message_ids"], ["keep"])
        self.assertEqual(data["added"], [])
        processing = load(self.tmp / "processing.json")
        self.assertGreaterEqual(processing["keep"], before)
        self.assertNotIn("done", data["message_ids"])

    def test_prepare_reads_stale_secs_from_config(self):
        # A 30 s old mark is stale if stale_secs=10, fresh if 240.
        self.seed_message("s1")
        write(self.tmp / "to_reply.json", [
            {"message_id": "s1", "from_user_id": "u1",
             "context_token": "tok1", "text": "hello"},
        ])
        write(self.tmp / "processing.json", {"s1": int(time.time()) - 30})
        write(self.tmp / "bridge_config.json",
              {"stale_secs": 10, "worker_touch_secs": 60,
               "serve_heartbeat_secs": 60})
        before = int(time.time())
        self.out_json(self.run_py("prepare_reply.py"))
        processing = load(self.tmp / "processing.json")
        self.assertGreaterEqual(processing["s1"], before)

    # ----- touch_processing --------------------------------------------
    def test_touch_refreshes_existing_only(self):
        write(self.tmp / "processing.json", {"m1": 1})
        data = self.out_json(self.run_py("touch_processing.py", "m1", "ghost"))
        self.assertEqual(data["touched"], ["m1"])
        self.assertEqual(data["unknown"], ["ghost"])
        processing = load(self.tmp / "processing.json")
        self.assertEqual(set(processing), {"m1"})
        self.assertGreater(processing["m1"], 1)
        self.assertNotIn("ghost", processing)

    def test_touch_missing_file_is_unknown_exit_0(self):
        data = self.out_json(self.run_py("touch_processing.py", "m1"))
        self.assertEqual(data["touched"], [])
        self.assertEqual(data["unknown"], ["m1"])
        self.assertFalse((self.tmp / "processing.json").exists())

    def test_touch_no_args(self):
        data = self.out_json(self.run_py("touch_processing.py"))
        self.assertEqual(data["touched"], [])
        self.assertEqual(data["unknown"], [])

    # ----- mark_worker_started -----------------------------------------
    def test_mark_worker_started_appends(self):
        data = self.out_json(self.run_py("mark_worker_started.py", "m1", "m1"))
        self.assertEqual(data["event"], "started")
        self.assertEqual(data["message_ids"], ["m1"])
        lines = (self.tmp / "worker_times.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["message_ids"], ["m1"])

    # ----- send_replies -------------------------------------------------
    def _prep_final(self, mid="m1", kind=None, text="hi"):
        self.seed_message(mid)
        self.out_json(self.run_py("prepare_reply.py"))
        rec = {"message_id": mid, "text": text}
        if kind:
            rec["kind"] = kind
        append_jsonl(self.tmp / "replies.jsonl", rec)

    def test_ack_does_not_mark_processed(self):
        self._prep_final("a1", kind="ack", text="已收到指令，正在唤醒 Muse。")
        data = self.out_json(self.run_py("send_replies.py"))
        self.assertEqual(data["ack_sent"], ["a1"])
        self.assertEqual(data["sent"], [])
        self.assertNotIn("a1", load(self.tmp / "processed.json", []))
        # to_reply and processing stay
        self.assertTrue(any(e["message_id"] == "a1"
                            for e in load(self.tmp / "to_reply.json")))
        self.assertIn("a1", load(self.tmp / "processing.json"))
        self.assertIn("a1", load(self.tmp / "acked.json"))

    def test_status_does_not_mark_processed(self):
        self._prep_final("s1", kind="status", text="Muse 已启动，正在执行。")
        data = self.out_json(self.run_py("send_replies.py"))
        self.assertEqual(data["ack_sent"], ["s1"])
        self.assertNotIn("s1", load(self.tmp / "processed.json", []))
        self.assertIn("s1", load(self.tmp / "processing.json"))

    def test_final_marks_processed_and_clears_task(self):
        self._prep_final("f1", text="结果在这里")
        data = self.out_json(self.run_py("send_replies.py"))
        self.assertEqual(data["sent"], ["f1"])
        self.assertIn("f1", load(self.tmp / "processed.json"))
        self.assertNotIn("f1", load(self.tmp / "processing.json", {}))
        self.assertEqual(load(self.tmp / "to_reply.json"), [])

    def test_brief_then_result_is_dropped_as_duplicate(self):
        """Reproduces the swallowed long-task result: a kind-less
        interim line marks processed, the real result is skipped."""
        self._prep_final("L1", text="收到，我开始做了，稍后给结果。")
        data = self.out_json(self.run_py("send_replies.py"))
        self.assertEqual(data["sent"], ["L1"])
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "L1", "text": "真正的完整结果"})
        data2 = self.out_json(self.run_py("send_replies.py"))
        self.assertEqual(data2["sent"], [])
        self.assertEqual(data2["skipped"], ["L1"])

    def test_status_then_final_delivers_result(self):
        self._prep_final("L2", kind="status", text="正在写报告")
        self.out_json(self.run_py("send_replies.py"))
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "L2", "text": "报告正文"})
        data = self.out_json(self.run_py("send_replies.py"))
        self.assertEqual(data["sent"], ["L2"])
        self.assertIn("L2", load(self.tmp / "processed.json"))

    def test_failed_ack_is_requeued(self):
        self._prep_final("a2", kind="ack", text="已收到指令，正在唤醒 Muse。")
        data = self.out_json(self.run_py("send_replies.py",
                                         env={"BRIDGE_SEND_RC": "2"}))
        self.assertEqual(data["ack_failed"], ["a2"])
        lines = (self.tmp / "replies.jsonl").read_text().strip().splitlines()
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        self.assertEqual(rec["kind"], "ack")
        self.assertEqual(rec["message_id"], "a2")
        self.assertNotIn("a2", load(self.tmp / "acked.json", []))

    def test_unknown_delivery_ack_recorded_not_requeued(self):
        self._prep_final("a3", kind="ack", text="已收到指令，正在唤醒 Muse。")
        data = self.out_json(self.run_py("send_replies.py",
                                         env={"BRIDGE_SEND_RC": "3"}))
        self.assertEqual(data["ack_sent"], ["a3"])
        self.assertFalse((self.tmp / "replies.jsonl").read_text().strip()
                         if (self.tmp / "replies.jsonl").exists() else False)
        self.assertIn("a3", load(self.tmp / "acked.json"))
        self.assertNotIn("a3", load(self.tmp / "processed.json", []))

    def test_late_ack_skipped_when_already_processed(self):
        self.seed_message("p1")
        write(self.tmp / "processed.json", ["p1"])
        append_jsonl(self.tmp / "replies.jsonl", {
            "message_id": "p1", "kind": "ack",
            "text": "已收到指令，正在唤醒 Muse。",
        })
        data = self.out_json(self.run_py("send_replies.py"))
        self.assertEqual(data["skipped"], ["p1"])
        self.assertEqual(data["ack_sent"], [])

    def test_duplicate_ack_only_sends_once(self):
        self._prep_final("a4", kind="ack", text="已收到指令，正在唤醒 Muse。")
        self.out_json(self.run_py("send_replies.py"))
        append_jsonl(self.tmp / "replies.jsonl", {
            "message_id": "a4", "kind": "ack",
            "text": "已收到指令，正在唤醒 Muse。",
        })
        data = self.out_json(self.run_py("send_replies.py"))
        self.assertEqual(data["ack_sent"], [])
        self.assertEqual(data["skipped"], ["a4"])

    def test_send_refuses_corrupt_processed(self):
        """A corrupt processed.json must abort the send run untouched."""
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "x1", "text": "hi"})
        (self.tmp / "processed.json").write_text("{broken")
        before = (self.tmp / "processed.json").read_bytes()
        proc = self.run_py("send_replies.py")
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual((self.tmp / "processed.json").read_bytes(), before)
        self.assertEqual(len((self.tmp / "replies.jsonl")
                             .read_text().splitlines()), 1)
        self.assertFalse((self.tmp / "send_calls.jsonl").exists())

    def test_no_contact_final_is_parked_then_reported(self):
        """No contact must not silently vanish: park, count, then report."""
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "ghost", "text": "hi"})
        for _ in range(4):
            self.out_json(self.run_py("send_replies.py"))
        self.assertFalse((self.tmp / "send_calls.jsonl").exists())
        self.assertEqual(load(self.tmp / "media_retry.jsonl", []), [])
        last = (self.tmp / "unconfirmed_sends.jsonl").read_text().splitlines()[-1]
        rec = json.loads(last)
        self.assertEqual(rec["message_id"], "ghost")
        self.assertEqual(rec["state"], "dropped-no-contact")
        self.assertEqual(rec["attempts"], 3)

    def test_hook_stays_silent_when_prepare_refuses_corrupt_state(self):
        home = self.tmp / "home"
        bdir = home / "workspace" / "wechat-clawbot-bridge"
        bdir.mkdir(parents=True)
        shutil.copy(REPO / "prepare_reply.py", bdir)
        shutil.copy(REPO / "bridge_config.json", bdir)
        (bdir / "inbox.jsonl").write_text(json.dumps({
            "message_id": "h1", "from_user_id": "u",
            "context_token": "t", "text": "hi", "ts": 1}))
        (bdir / "processed.json").write_text("{broken")
        runtime = self.tmp / "hook_runtime.sh"
        runtime.write_text(
            "log() { :; }\n"
            "silent() { printf 'SILENT:%s\\n' \"$1\"; exit 0; }\n"
            "hook_state_get() { echo '{}'; }\n"
            "hook_state_set() { :; }\n"
            "wake() { printf 'WAKE:%s\\n' \"$1\"; }\n")
        env = os.environ.copy()
        env["HOME"] = str(home)
        env["HATCH_HOOK_RUNTIME"] = str(runtime)
        proc = subprocess.run(
            ["bash", str(REPO / "hooks" / "wechat-clawbot-inbox.sh")],
            capture_output=True, text=True, timeout=15, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SILENT:", proc.stdout)
        self.assertNotIn("WAKE:", proc.stdout)

    def test_concurrent_final_sends_once(self):
        self.seed_message("c1")
        self.out_json(self.run_py("prepare_reply.py"))
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "c1", "text": "one"})
        # Two claims of the same file snapshot: copy replies, run twice
        # almost together. The claim lock should let only one send.
        # Easier and still valid: first run claims and empties replies;
        # a second run started after claim should see an empty file.
        p1 = subprocess.Popen(
            [sys.executable, str(self.tmp / "send_replies.py")],
            cwd=self.tmp, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True)
        p2 = subprocess.Popen(
            [sys.executable, str(self.tmp / "send_replies.py")],
            cwd=self.tmp, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True)
        out1, err1 = p1.communicate(timeout=10)
        out2, err2 = p2.communicate(timeout=10)
        self.assertEqual(p1.returncode, 0, err1)
        self.assertEqual(p2.returncode, 0, err2)
        d1 = json.loads(out1.strip().splitlines()[-1])
        d2 = json.loads(out2.strip().splitlines()[-1])
        sent = d1.get("sent", []) + d2.get("sent", [])
        self.assertEqual(sent.count("c1"), 1)
        calls = Path(self.tmp / "send_calls.jsonl").read_text().splitlines()
        self.assertEqual(len(calls), 1)


PER_CMD_STUB = r'''#!/usr/bin/env python3
import os, sys
mode = sys.argv[1] if len(sys.argv) > 1 else "send"
key = "RC_" + mode.replace("-", "_").upper()
rc = int(os.environ.get(key, "0"))
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "calls.jsonl"), "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
sys.exit(rc)
'''


class ConfirmedDefectRegressionTests(unittest.TestCase):
    """Regressions for defects confirmed during the read-only review."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bridge-defect-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for name in SCRIPTS:
            shutil.copy(REPO / name, self.tmp / name)
        (self.tmp / "bridge.py").write_text(PER_CMD_STUB, encoding="utf-8")
        os.chmod(self.tmp / "bridge.py", 0o755)

    def run_py(self, script, *args, env=None, timeout=20):
        run_env = os.environ.copy()
        if env:
            run_env.update(env)
        return subprocess.run(
            [sys.executable, str(self.tmp / script), *args],
            cwd=self.tmp, capture_output=True, text=True,
            timeout=timeout, env=run_env)

    def out_json(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def seed_message(self, mid="m1"):
        append_jsonl(self.tmp / "inbox.jsonl", {
            "message_id": mid, "from_user_id": "u1",
            "context_token": "t" + mid, "text": "hi", "ts": int(time.time())})

    def test_mixed_media_failure_closes_message_and_parks_media(self):
        """Text delivered + image failed: close the message and park the
        line in media_retry.jsonl.

        The previous policy kept the message open so the image stayed
        retryable, but the hook only treats a processing mark as fresh for
        stale_secs (120 s); after that a rescue worker recomposed the reply
        and the text the user already had went out again, while the
        re-queued image line had nothing to trigger it. A closed message
        never comes back to the conversation, and the retry queue re-sends
        that one line only.
        """
        self.seed_message("m1")
        self.out_json(self.run_py("prepare_reply.py"))
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "m1", "text": "hello"})
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "m1", "image": "/tmp/x.png"})
        data = self.out_json(self.run_py(
            "send_replies.py",
            env={"RC_SEND": "0", "RC_SEND_IMAGE": "2",
                 "SEND_RETRY_SCHEDULED": "1"}))
        self.assertEqual(data["sent"], ["m1"])
        self.assertEqual(data["failed"], ["m1"])
        self.assertEqual(data["media_requeued"], ["m1"])
        self.assertIn("m1", load(self.tmp / "processed.json", []))
        self.assertEqual(load(self.tmp / "to_reply.json", []), [])
        self.assertEqual((self.tmp / "replies.jsonl").read_text().strip(), "")
        parked = load(self.tmp / "media_retry.jsonl", [])
        self.assertEqual([e["media_cmd"] for e in parked], ["send-image"])
        self.assertEqual(parked[0]["attempts"], 0)

        # A later run retries exactly that line, not the whole reply.
        data2 = self.out_json(self.run_py(
            "send_replies.py", env={"RC_SEND_IMAGE": "0"}))
        self.assertEqual(data2["media_retried"], ["m1"])
        self.assertEqual(load(self.tmp / "media_retry.jsonl", []), [])
        calls = (self.tmp / "calls.jsonl").read_text().splitlines()
        self.assertTrue(any("send-image" in c for c in calls))
        self.assertEqual(load(self.tmp / "to_reply.json"), [])

    def test_two_images_same_message_are_both_delivered(self):
        """A second image for one message was silently dropped.

        line_key/claim_key used (message_id, kind, media type) only, so the
        second image collapsed into the first and the whole file was then
        truncated. Both files must be sent.
        """
        self.seed_message("m1")
        self.out_json(self.run_py("prepare_reply.py"))
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "m1", "kind": "final",
                      "image": "/tmp/a.png"})
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "m1", "kind": "final",
                      "image": "/tmp/b.png"})
        data = self.out_json(self.run_py(
            "send_replies.py", env={"RC_SEND_IMAGE": "0"}))
        self.assertEqual(data["sent"].count("m1"), 2)
        calls = (self.tmp / "calls.jsonl").read_text().splitlines()
        image_calls = [c for c in calls if c.startswith("send-image")]
        self.assertEqual(len(image_calls), 2)
        self.assertTrue(any("/tmp/a.png" in c for c in image_calls))
        self.assertTrue(any("/tmp/b.png" in c for c in image_calls))
        self.assertEqual(
            (self.tmp / "replies.jsonl").read_text().strip(), "")
        self.assertEqual(load(self.tmp / "sending.json", {}), {})

    def test_identical_media_line_is_still_deduped(self):
        """Path in the key must not turn one repeated line into two sends."""
        self.seed_message("m1")
        self.out_json(self.run_py("prepare_reply.py"))
        for _ in range(2):
            append_jsonl(self.tmp / "replies.jsonl",
                         {"message_id": "m1", "kind": "final",
                          "image": "/tmp/same.png"})
        data = self.out_json(self.run_py(
            "send_replies.py", env={"RC_SEND_IMAGE": "0"}))
        self.assertEqual(data["sent"].count("m1"), 1)
        calls = (self.tmp / "calls.jsonl").read_text().splitlines()
        self.assertEqual(len([c for c in calls if c.startswith("send-image")]),
                         1)

    def test_http_classification_408_unknown_502_503_retryable(self):
        """408 is unknown (a gateway may have forwarded it); 502/503 are
        retryable (a refusing gateway/origin almost never processed the
        send, and closing them as unknown silently drops the reply on the
        most common transient failure). 500/504 stay unknown: the origin
        may already have run the handler when it failed."""
        sys.path.insert(0, str(REPO))
        import bridge  # noqa: E402
        for code in (500, 504):
            self.assertEqual(
                bridge._classify_send_error(
                    bridge.HTTPStatusError(code, "/ilink/bot/sendmessage", "")),
                bridge.SEND_UNKNOWN)
        for code in (400, 401, 403, 404, 429):
            self.assertEqual(
                bridge._classify_send_error(
                    bridge.HTTPStatusError(code, "/ilink/bot/sendmessage", "")),
                bridge.SEND_NOT_SENT)
        self.assertEqual(
            bridge._classify_send_error(
                bridge.HTTPStatusError(408, "/ilink/bot/sendmessage", "")),
            bridge.SEND_UNKNOWN)
        for code in (502, 503):
            self.assertEqual(
                bridge._classify_send_error(
                    bridge.HTTPStatusError(code, "/ilink/bot/sendmessage", "")),
                bridge.SEND_NOT_SENT)
        self.assertEqual(
            bridge._classify_send_error(RuntimeError("unexpected")),
            bridge.SEND_UNKNOWN)

    def test_corrupt_processed_refuses_instead_of_replaying(self):
        """An empty/truncated processed.json must fail the prepare, not
        re-queue every message in inbox.jsonl."""
        self.seed_message("old")
        (self.tmp / "processed.json").write_text("")
        proc = self.run_py("prepare_reply.py")
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse((self.tmp / "to_reply.json").exists())

    def test_owner_filter_fails_closed(self):
        sys.path.insert(0, str(REPO))
        import bridge  # noqa: E402
        self.assertTrue(bridge._from_owner({"from_user_id": "u1"}, "u1"))
        self.assertFalse(bridge._from_owner({"from_user_id": "u2"}, "u1"))
        self.assertFalse(bridge._from_owner({}, "u1"))
        self.assertFalse(bridge._from_owner({"from_user_id": "u1"}, ""))

    def test_image_filename_is_sanitized(self):
        sys.path.insert(0, str(REPO))
        import bridge  # noqa: E402
        old_images = bridge.IMAGES_DIR
        old_download = bridge._download_media
        try:
            bridge.IMAGES_DIR = str(self.tmp / "images")
            bridge._download_media = (
                lambda media, label: b"\xff\xd8\xff" + b"0" * 16)
            path = bridge._receive_image_item(
                {"image_item": {"media": {}}}, "../../escape", 0)
        finally:
            bridge.IMAGES_DIR = old_images
            bridge._download_media = old_download
        base = os.path.abspath(str(self.tmp / "images")) + os.sep
        self.assertTrue(os.path.abspath(path).startswith(base), path)
        self.assertFalse((self.tmp / "escape_0.jpg").exists())

    def test_claim_ttl_covers_media_timeout(self):
        sys.path.insert(0, str(REPO))
        import send_replies  # noqa: E402
        self.assertGreater(send_replies.SEND_TIMEOUT_MEDIA,
                           send_replies.SEND_TIMEOUT_TEXT)
        self.assertGreater(send_replies.CLAIM_TTL_SECS,
                           send_replies.SEND_TIMEOUT_MEDIA)

    def test_linger_alive_tmp_is_per_process(self):
        for name in ("reply_and_linger.py", "linger_watch.py"):
            src = (REPO / name).read_text()
            self.assertIn("os.getpid()", src, name)
            self.assertIn(".tmp\" % (ALIVE", src, name)


class CompileTest(unittest.TestCase):
    def test_all_scripts_compile(self):
        files = [
            "bridge.py", "prepare_reply.py", "send_replies.py",
            "linger_watch.py", "touch_processing.py",
            "mark_worker_started.py", "make_qr.py",
        ]
        for name in files:
            proc = subprocess.run(
                [sys.executable, "-m", "py_compile", str(REPO / name)],
                capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, "%s: %s" % (name, proc.stderr))


class ServeWritePathTests(unittest.TestCase):
    """Coverage for what this branch adds to bridge.py itself.

    The 22 contract tests below are byte-identical to main and exercise
    zero of the new code, which is how the cursor regression got through.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        sys.path.insert(0, str(REPO))
        import bridge  # noqa: E402  (path set above)
        self.bridge = bridge
        self._saved = {n: getattr(bridge, n) for n in
                       ("CURSOR_FILE", "REPLIES_FILE", "STATE_LOCK",
                        "SERVE_LOCK", "CONFIG_FILE", "INBOX_FILE",
                        "PROCESSED_FILE", "ACKED_FILE", "LOG_FILE",
                        "SENDING_FILE", "SEND_LOG", "SEND_REPLIES",
                        "MEDIA_RETRY_FILE", "TO_REPLY_FILE")}
        # Every test here can log (_with_retry, acquire_serve_lock, slow
        # ack): never let that land in the repo's own bridge.log.
        bridge.LOG_FILE = str(self.tmp / "bridge.log")
        bridge._slow_acked.clear()

    def tearDown(self):
        # trigger_sender() Popens children and leaves them for serve's
        # loop to reap; a test has no loop, so wait for them here (they
        # were the "subprocess is still running" ResourceWarnings).
        while self.bridge._sender_children:
            proc = self.bridge._sender_children.pop()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for name, value in self._saved.items():
            setattr(self.bridge, name, value)
        self.bridge._slow_acked.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_append_after_torn_write_keeps_the_new_line(self):
        """A half-written line (ENOSPC) must not swallow the next append.

        Before: the retried line was glued onto the fragment, json.loads
        failed on the merged line and the message vanished, while serve
        counted the append as a success and moved the cursor on."""
        self.bridge.STATE_LOCK = str(self.tmp / ".state.lock")
        inbox = self.tmp / "inbox.jsonl"
        inbox.write_text('{"message_id": "m1", "from_user_id": "u", "con',
                         encoding="utf-8")
        entry = {"message_id": "m1", "from_user_id": "u",
                 "context_token": "t", "text": "hi", "ts": 1}
        self.bridge._append_locked(str(inbox), json.dumps(entry))
        rows = []
        for line in inbox.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        self.assertEqual(rows, [entry])

    def test_slow_ack_and_compaction_skip_non_object_rows(self):
        for n in ("INBOX_FILE", "PROCESSED_FILE", "ACKED_FILE",
                  "REPLIES_FILE", "SENDING_FILE", "STATE_LOCK",
                  "MEDIA_RETRY_FILE", "TO_REPLY_FILE", "INBOX_OLD"):
            if n not in self._saved:
                self._saved[n] = getattr(self.bridge, n)
            setattr(self.bridge, n,
                    str(self.tmp / getattr(self.bridge, n).split("/")[-1]))
        old = int(time.time()) - 600
        Path(self.bridge.INBOX_FILE).write_text(
            '[1]\n' + json.dumps({"message_id": "m1", "ts": old}) + "\n",
            encoding="utf-8")
        write(self.bridge.PROCESSED_FILE, [])
        self.assertEqual(self.bridge.slow_ack_candidates(), ["m1"])
        saved = self.bridge.INBOX_COMPACT_MIN_LINES
        self.bridge.INBOX_COMPACT_MIN_LINES = 1
        self.addCleanup(setattr, self.bridge, "INBOX_COMPACT_MIN_LINES", saved)
        write(self.bridge.PROCESSED_FILE, ["m1"])
        self.assertEqual(self.bridge.compact_inbox(), 1)
        self.assertEqual(Path(self.bridge.INBOX_FILE).read_text(), "[1]\n")

    def test_append_to_clean_file_adds_no_blank_line(self):
        self.bridge.STATE_LOCK = str(self.tmp / ".state.lock")
        path = self.tmp / "replies.jsonl"
        self.bridge._append_locked(str(path), '{"a": 1}')
        self.bridge._append_locked(str(path), '{"a": 2}')
        self.assertEqual(path.read_text(), '{"a": 1}\n{"a": 2}\n')

    def test_with_retry_survives_oserror(self):
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise OSError("disk full")
        self.assertTrue(self.bridge._with_retry("t", flaky, attempts=4,
                                               base_delay=0))
        self.assertEqual(calls["n"], 3)

    def test_with_retry_gives_up_without_raising(self):
        def always():
            raise OSError("read-only file system")
        self.assertFalse(self.bridge._with_retry("t", always, attempts=2,
                                                 base_delay=0))

    def test_commit_batch_advances_cursor(self):
        self.bridge.CURSOR_FILE = str(self.tmp / "cursor.json")
        cursor = self.bridge.commit_batch("old-buf", "new-buf", {"m1"})
        self.assertEqual(cursor, "new-buf")
        saved = json.loads(Path(self.bridge.CURSOR_FILE).read_text())
        self.assertEqual(saved["get_updates_buf"], "new-buf")
        self.assertEqual(saved["seen_ids"], ["m1"])

    def test_commit_batch_keeps_cursor_when_server_sends_none(self):
        self.bridge.CURSOR_FILE = str(self.tmp / "cursor.json")
        cursor = self.bridge.commit_batch("old-buf", "", set())
        self.assertEqual(cursor, "old-buf")
        saved = json.loads(Path(self.bridge.CURSOR_FILE).read_text())
        self.assertEqual(saved["get_updates_buf"], "old-buf")

    def test_remember_seen_prunes_oldest_not_random(self):
        seen = {}
        for i in range(self.bridge.SEEN_MAX + 1):
            seen = self.bridge.remember_seen(seen, "id%05d" % i)
        ids = list(seen)
        self.assertEqual(len(ids), self.bridge.SEEN_KEEP)
        # The newest ids survive, in arrival order; the oldest are gone.
        newest = ["id%05d" % i for i in range(self.bridge.SEEN_MAX + 1)]
        self.assertEqual(ids, newest[-self.bridge.SEEN_KEEP:])
        self.assertNotIn("id00000", seen)

    def test_commit_batch_saves_newest_seen_ids_not_largest(self):
        self.bridge.CURSOR_FILE = str(self.tmp / "cursor.json")
        # Arrival order deliberately not sorted: "9" sorts after "10".
        seen = dict.fromkeys(["9"] + [str(10 + i) for i in range(1000)])
        self.bridge.commit_batch("c", "c2", seen)
        saved = json.loads(Path(self.bridge.CURSOR_FILE).read_text())
        self.assertEqual(len(saved["seen_ids"]), 1000)
        self.assertNotIn("9", saved["seen_ids"])        # oldest dropped
        self.assertEqual(saved["seen_ids"][-1], "1009")  # newest kept last

    def test_live_claims_shared_and_tolerate_malformed_rows(self):
        self.bridge.SENDING_FILE = str(self.tmp / "sending.json")
        self.bridge.REPLIES_FILE = str(self.tmp / "replies.jsonl")
        now = int(time.time())
        write(self.tmp / "sending.json", {
            "live|final|text": {"at": now, "expires_ts": now + 60},
            "legacy|final|text": {"at": now - 10},          # at + ttl
            "old|final|text": {"at": now - 900},            # past ttl
            "gone|final|text": {"at": now, "expires_ts": now - 1},
            "bad|final|text": {"at": now, "expires_ts": "soon"},
            "nopipe": {"at": now, "expires_ts": now + 60},
            "notdict|final|text": 5})
        # A malformed row used to raise TypeError out of the scan.
        self.assertEqual(self.bridge._live_claim_mids(now), {"live", "legacy"})
        self.assertEqual(self.bridge._pending_mids(now), {"live", "legacy"})

    def test_compaction_protects_live_claims_via_shared_helper(self):
        self.bridge.SENDING_FILE = str(self.tmp / "sending.json")
        self.bridge.MEDIA_RETRY_FILE = str(self.tmp / "media_retry.jsonl")
        self.bridge.TO_REPLY_FILE = str(self.tmp / "to_reply.json")
        now = int(time.time())
        write(self.tmp / "sending.json", {
            "m5|final|text": {"at": now, "expires_ts": now + 60},
            "m6|final|text": {"at": now, "expires_ts": "x"}})
        write(self.tmp / "to_reply.json", [{"message_id": "m7"}])
        self.assertEqual(self.bridge._referenced_message_ids(), {"m5", "m7"})

    def test_enqueue_ack_batches_one_line_with_count(self):
        self.bridge.REPLIES_FILE = str(self.tmp / "replies.jsonl")
        self.bridge.STATE_LOCK = str(self.tmp / ".state.lock")
        self.assertTrue(self.bridge.enqueue_ack("m1", 3))
        lines = Path(self.bridge.REPLIES_FILE).read_text().strip().splitlines()
        self.assertEqual(len(lines), 1)
        entry = json.loads(lines[0])
        self.assertEqual(entry["kind"], "ack")
        self.assertEqual(entry["message_id"], "m1")
        self.assertIn("3", entry["text"])

    def test_serve_lock_is_exclusive(self):
        self.bridge.SERVE_LOCK = str(self.tmp / ".serve.lock")
        first = self.bridge.acquire_serve_lock()
        self.assertIsNotNone(first)
        self.assertGreaterEqual(first, 0)
        # A second process must not join: flock conflicts across opens.
        self.assertIsNone(self.bridge.acquire_serve_lock(wait_secs=0))
        os.close(first)
        third = self.bridge.acquire_serve_lock()
        self.assertIsNotNone(third)
        os.close(third)

    def test_serve_lock_waits_for_draining_serve(self):
        # SIGTERM only sets a flag: the old serve keeps the lock until its
        # 70 s long poll returns (docs/STATE.md: a restart briefly runs two
        # serves). The replacement must wait for that, not exit and leave
        # nothing running until the next watchdog tick.
        self.bridge.SERVE_LOCK = str(self.tmp / ".serve.lock")
        first = self.bridge.acquire_serve_lock()
        self.assertIsNotNone(first)
        started = time.time()
        self.assertIsNone(self.bridge.acquire_serve_lock(wait_secs=0.1))
        self.assertGreaterEqual(time.time() - started, 0.1)
        os.close(first)

    def test_stale_secs_fallbacks_match_config(self):
        expected = json.loads((REPO / "bridge_config.json").read_text())["stale_secs"]
        sys.path.insert(0, str(REPO))
        import prepare_reply  # noqa: E402
        self.assertEqual(prepare_reply.DEFAULT_STALE_SECS, expected)
        hook = (REPO / "hooks" / "wechat-clawbot-inbox.sh").read_text()
        self.assertIn("STALE_SECS=%d" % expected, hook)
        self.assertIn(".stale_secs // %d" % expected, hook)

    def test_heartbeat_runs_inside_message_loop(self):
        src = (REPO / "bridge.py").read_text()
        loop = src.split('for msg in resp.get("msgs") or []:', 1)[1]
        self.assertIn("_beat_if_due(last_heartbeat, hb_secs)", loop[:2000])

    def test_trigger_sender_fires_for_every_enqueue(self):
        # Regression: the old 1 s throttle swallowed the trigger for a
        # second ack batch arriving within a second, leaving that ack in
        # replies.jsonl until some later sender run. enqueue_ack is per
        # batch, so every enqueue must get a sender.
        self.bridge.SEND_LOG = str(self.tmp / "send.log")
        self.bridge.SEND_REPLIES = str(self.tmp / "noop.py")
        Path(self.bridge.SEND_REPLIES).write_text("import time; time.sleep(0.2)")
        self.assertTrue(self.bridge.trigger_sender())
        self.assertTrue(self.bridge.trigger_sender())

    # ----- slow ack (2026-12-10: over 60 s unanswered -> one "正在处理，请稍等一会") -----
    def _seed_slow(self, entries, config=None):
        # Point the bridge module at tmp files; the sender is a noop so
        # trigger_sender never touches the live send_replies.py.
        self.bridge.CONFIG_FILE = str(self.tmp / "bridge_config.json")
        self.bridge.INBOX_FILE = str(self.tmp / "inbox.jsonl")
        self.bridge.PROCESSED_FILE = str(self.tmp / "processed.json")
        self.bridge.ACKED_FILE = str(self.tmp / "acked.json")
        self.bridge.REPLIES_FILE = str(self.tmp / "replies.jsonl")
        self.bridge.STATE_LOCK = str(self.tmp / ".state.lock")
        self.bridge.LOG_FILE = str(self.tmp / "bridge.log")
        self.bridge.SEND_LOG = str(self.tmp / "send.log")
        self.bridge.SEND_REPLIES = str(self.tmp / "noop.py")
        Path(self.bridge.SEND_REPLIES).write_text(
            "import time; time.sleep(0.2)")
        write(self.tmp / "bridge_config.json",
              config if config is not None else {
                  "ack_slow_secs": 60,
                  "ack_slow_text": "正在处理，请稍等一会"})
        now = int(time.time())
        for mid, age in entries:
            append_jsonl(self.tmp / "inbox.jsonl", {
                "message_id": mid, "from_user_id": "u1",
                "context_token": "t" + mid, "text": "hi", "ts": now - age})

    def _replies(self):
        path = self.tmp / "replies.jsonl"
        if not path.exists():
            return []
        return [json.loads(l) for l in path.read_text().splitlines()
                if l.strip()]

    def test_slow_ack_fires_once_for_61s_unprocessed(self):
        self._seed_slow([("m1", 61)])
        self.assertTrue(self.bridge.maybe_send_slow_ack())
        lines = self._replies()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["kind"], "ack")
        self.assertEqual(lines[0]["message_id"], "m1")
        self.assertEqual(lines[0]["text"], "正在处理，请稍等一会")
        # Second tick: already covered in this process, no repeat.
        self.assertFalse(self.bridge.maybe_send_slow_ack())
        self.assertEqual(len(self._replies()), 1)

    def test_slow_ack_skips_30s_message(self):
        self._seed_slow([("m1", 30)])
        self.assertFalse(self.bridge.maybe_send_slow_ack())
        self.assertEqual(self._replies(), [])

    def test_slow_ack_skips_processed_message(self):
        self._seed_slow([("m1", 61)])
        write(self.tmp / "processed.json", ["m1"])
        self.assertFalse(self.bridge.maybe_send_slow_ack())
        self.assertEqual(self._replies(), [])

    def test_slow_ack_skips_already_acked_message(self):
        self._seed_slow([("m1", 61)])
        write(self.tmp / "acked.json", ["m1"])
        self.assertFalse(self.bridge.maybe_send_slow_ack())
        self.assertEqual(self._replies(), [])

    def test_slow_ack_reads_secs_and_text_from_config(self):
        self._seed_slow([("m1", 61)],
                        config={"ack_slow_secs": 120, "ack_slow_text": "请稍等"})
        self.assertFalse(self.bridge.maybe_send_slow_ack())
        self.assertEqual(self._replies(), [])
        self._seed_slow([("m2", 121)],
                        config={"ack_slow_secs": 120, "ack_slow_text": "请稍等"})
        self.assertTrue(self.bridge.maybe_send_slow_ack())
        self.assertEqual(self._replies()[0]["text"], "请稍等")

    def test_slow_ack_defaults_when_config_keys_missing(self):
        self._seed_slow([("m1", 61)], config={})
        self.assertTrue(self.bridge.maybe_send_slow_ack())
        self.assertEqual(self._replies()[0]["text"],
                         "正在处理，请稍等一会")

    def test_slow_ack_one_ack_covers_batch(self):
        self._seed_slow([("m1", 61), ("m2", 70)])
        self.assertTrue(self.bridge.maybe_send_slow_ack())
        lines = self._replies()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["message_id"], "m2")  # oldest first
        self.assertFalse(self.bridge.maybe_send_slow_ack())
        self.assertEqual(len(self._replies()), 1)

    def test_slow_ack_skips_queued_ack_line(self):
        # A second process (or a slow sender) must not enqueue a second
        # ack while the first one is still sitting in replies.jsonl.
        self._seed_slow([("m1", 61)])
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "m1", "kind": "ack",
                      "text": "正在处理，请稍等一会"})
        self.assertFalse(self.bridge.maybe_send_slow_ack())
        self.assertEqual(len(self._replies()), 1)

    def test_slow_ack_skips_live_claim(self):
        # The ack was claimed by a sender run and is in flight: the line
        # is gone from replies.jsonl, but sending.json still holds it.
        self._seed_slow([("m1", 61)])
        write(self.tmp / "sending.json",
              {"m1|ack|text": {"at": int(time.time()), "by": 1,
                               "expires_ts": int(time.time()) + 400}})
        self.bridge.SENDING_FILE = str(self.tmp / "sending.json")
        self.assertFalse(self.bridge.maybe_send_slow_ack())
        self.assertEqual(self._replies(), [])


SLOW_STUB = r'''#!/usr/bin/env python3
import sys, time
# Slow send: lets the heartbeat thread prove it keeps linger_alive.json
# fresh while send_replies.py is still inside a bridge.py call.
time.sleep(3)
sys.exit(0)
'''


class RescueLeaseTests(unittest.TestCase):
    """2026-12-06 fixes: rescue lease, send timeout, durability."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bridge-fix-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for name in SCRIPTS:
            shutil.copy(REPO / name, self.tmp / name)
        (self.tmp / "bridge.py").write_text(STUB_BRIDGE, encoding="utf-8")
        os.chmod(self.tmp / "bridge.py", 0o755)

    def run_py(self, script, *args, timeout=15):
        return subprocess.run(
            [sys.executable, str(self.tmp / script), *args],
            cwd=self.tmp, capture_output=True, text=True, timeout=timeout)

    def out_json(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def seed_message(self, mid="m1"):
        append_jsonl(self.tmp / "inbox.jsonl", {
            "message_id": mid, "from_user_id": "u1",
            "context_token": "t" + mid, "text": "hi", "ts": int(time.time())})

    # ----- touch_processing --for lease --------------------------------
    def test_touch_lease_writes_future_mark(self):
        """A worker blocked in a 5-minute build must look alive for 5 min."""
        now = int(time.time())
        write(self.tmp / "processing.json", {"m1": now})
        out = self.out_json(self.run_py("touch_processing.py", "--for", "600", "m1"))
        self.assertEqual(out["touched"], ["m1"])
        mark = load(self.tmp / "processing.json")["m1"]
        self.assertGreaterEqual(mark, now + 590)
        self.assertLessEqual(mark, now + 660)
        self.assertEqual(out["lease_until"], mark)

    def test_touch_lease_equals_form_and_cap(self):
        write(self.tmp / "processing.json", {"m1": int(time.time())})
        self.out_json(self.run_py("touch_processing.py", "--for=999999", "m1"))
        mark = load(self.tmp / "processing.json")["m1"]
        self.assertLessEqual(mark, int(time.time()) + 1801)

    def test_touch_plain_still_means_now(self):
        write(self.tmp / "processing.json", {"m1": int(time.time()) - 900})
        self.out_json(self.run_py("touch_processing.py", "m1"))
        mark = load(self.tmp / "processing.json")["m1"]
        self.assertLessEqual(mark, int(time.time()) + 1)

    def test_touch_lease_never_creates_unknown_id(self):
        write(self.tmp / "processing.json", {"m1": int(time.time())})
        out = self.out_json(self.run_py("touch_processing.py", "--for", "60", "ghost"))
        self.assertEqual(out["unknown"], ["ghost"])
        self.assertNotIn("ghost", load(self.tmp / "processing.json"))

    def test_lease_is_visible_to_the_hook_window(self):
        """The hook's jq test is value > now - stale; a leased mark passes it."""
        stale = json.loads((REPO / "bridge_config.json").read_text())["stale_secs"]
        now = int(time.time())
        write(self.tmp / "processing.json", {"m1": now})
        self.out_json(self.run_py("touch_processing.py", "--for", str(stale * 4), "m1"))
        mark = load(self.tmp / "processing.json")["m1"]
        self.assertGreater(mark, now + stale)  # still "fresh" well past the window

    # ----- reply_and_linger -------------------------------------------
    def test_send_timeout_scales_with_batch(self):
        code = ("import reply_and_linger as r;"
                "print(r.send_timeout_secs(1), r.send_timeout_secs(5),"
                " r.send_timeout_secs(50))")
        proc = subprocess.run([sys.executable, "-c", code], cwd=self.tmp,
                              capture_output=True, text=True, timeout=20)
        one, five, fifty = (int(x) for x in proc.stdout.split())
        self.assertGreaterEqual(one, 300)      # one media send still fits
        self.assertGreater(five, one)          # batches get more room
        self.assertEqual(fifty, 1800)          # capped

    def test_alive_stays_fresh_while_send_blocks(self):
        """Slow send must not look like a dead lingerer to the hook."""
        self.seed_message("m1")
        write(self.tmp / "bridge_config.json", {
            "stale_secs": 120, "worker_touch_secs": 60,
            "serve_heartbeat_secs": 60, "linger_heartbeat_secs": 1,
            "ack_immediate": False})
        append_jsonl(self.tmp / "replies.jsonl", {"message_id": "m1", "text": "hi"})
        (self.tmp / "bridge.py").write_text(SLOW_STUB, encoding="utf-8")
        start = int(time.time())
        proc = subprocess.Popen([sys.executable, str(self.tmp / "reply_and_linger.py"), "5"],
                                cwd=self.tmp, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(3.0)
            alive = load(self.tmp / "linger_alive.json", {})
            self.assertGreaterEqual(alive.get("last_touch_ts", 0), start + 1,
                                    "heartbeat thread did not refresh during send")
        finally:
            proc.communicate(timeout=40)

    def test_done_removes_alive_file(self):
        write(self.tmp / "linger_alive.json", {"last_touch_ts": int(time.time())})
        out = self.out_json(self.run_py("reply_and_linger.py", "--done"))
        self.assertTrue(out["done"])
        self.assertFalse((self.tmp / "linger_alive.json").exists())

    # ----- durability / serve loop ------------------------------------
    def test_atomic_writes_are_fsynced(self):
        # send_replies.py is a thin CLI now: the atomic write lives in
        # send_state.py, which every layer shares.
        for name in ("send_state.py", "prepare_reply.py", "touch_processing.py"):
            src = (REPO / name).read_text()
            self.assertIn("os.fsync", src, name)

    def test_serve_backs_off_when_inbox_write_fails(self):
        src = (REPO / "bridge.py").read_text()
        self.assertIn("write_retry_delay", src)
        block = src.split("if not advance_cursor:", 1)[1][:400]
        self.assertIn("time.sleep(write_retry_delay)", block)


class SendDurabilityTests(unittest.TestCase):
    """Claim lifetime and crash visibility in send_replies.py."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        sys.path.insert(0, str(REPO))
        import send_replies  # noqa: E402
        import send_state  # noqa: E402
        self.sr = send_replies
        self.st = send_state
        self._saved = {n: getattr(send_state, n)
                       for n in ("JOURNAL", "UNCONFIRMED", "MEDIA_RETRY",
                                 "LOCK", "SENDING", "JOURNAL_MAX_AGE_SECS",
                                 "JOURNAL_COMPACT_MIN_LINES", "REPLIES",
                                 "PROCESSED", "PROCESSING", "TO_REPLY",
                                 "ACKED")}
        send_state.JOURNAL = str(self.tmp / "sending_lines.jsonl")
        send_state.UNCONFIRMED = str(self.tmp / "unconfirmed_sends.jsonl")
        send_state.MEDIA_RETRY = str(self.tmp / "media_retry.jsonl")
        send_state.LOCK = str(self.tmp / ".state.lock")
        send_state.SENDING = str(self.tmp / "sending.json")
        send_state.REPLIES = str(self.tmp / "replies.jsonl")
        send_state.PROCESSED = str(self.tmp / "processed.json")
        send_state.PROCESSING = str(self.tmp / "processing.json")
        send_state.TO_REPLY = str(self.tmp / "to_reply.json")
        send_state.ACKED = str(self.tmp / "acked.json")

    def tearDown(self):
        # The paths were saved from send_state, so restore them there.
        # (This used to setattr on send_replies, which left send_state
        # pointing at this test's deleted temp dir for every later test.)
        for name, value in self._saved.items():
            setattr(self.st, name, value)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_claim_ttl_covers_whole_batch(self):
        # reply_and_linger.py allows 120 + 180 x n for a batch; a claim
        # that expires mid-batch lets a later run resend it.
        for n in (1, 2, 5, 9):
            self.assertGreaterEqual(self.sr.claim_ttl_secs(n), 120 + 180 * n)
        self.assertGreaterEqual(self.sr.claim_ttl_secs(1),
                                self.st.CLAIM_TTL_SECS)
        self.assertGreater(self.sr.claim_ttl_secs(3),
                           self.sr.claim_ttl_secs(2))
        self.assertLessEqual(self.sr.claim_ttl_secs(50),
                             self.st.MAX_CLAIM_TTL_SECS)
        # Media is slower than text (420 s vs 180 s per line), so a batch's
        # claim must price the two separately: two media lines can run 840 s,
        # which the old flat TTL did not cover.
        self.assertGreaterEqual(self.sr.claim_ttl_secs(2, 2),
                                2 * self.st.SEND_TIMEOUT_MEDIA)
        self.assertGreater(self.sr.claim_ttl_secs(2, 2),
                           self.sr.claim_ttl_secs(2, 0))
        self.assertLessEqual(self.sr.claim_ttl_secs(20, 20),
                             self.st.MAX_CLAIM_TTL_SECS)

    def test_recover_journal_reports_dead_claim_once(self):
        now = int(time.time())
        self.sr.journal_append([
            {"ckey": "m1|final|text", "state": "claimed", "at": now - 1000,
             "expires_ts": now - 500, "pid": 999999,
             "message_id": "m1", "kind": "final", "text": "hi"},
            {"ckey": "m2|final|text", "state": "claimed", "at": now - 1000,
             "expires_ts": now - 500, "pid": 999999,
             "message_id": "m2", "kind": "final", "text": "yo"},
            {"ckey": "m2|final|text", "state": "sent", "at": now - 900},
        ])
        lost = self.sr.recover_journal(now)
        self.assertEqual([r["message_id"] for r in lost], ["m1"])
        lines = (self.tmp / "unconfirmed_sends.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["message_id"], "m1")
        # Reported once, not on every later run.
        self.assertEqual(self.sr.recover_journal(now + 60), [])

    def _parked(self, mid="m8"):
        return [{"message_id": mid, "kind": "final",
                 "media_cmd": "send-image", "media_path": "/tmp/%s.png" % mid,
                 "text": ""}]

    def _two_failed_images(self):
        rows = []
        for path in ("/tmp/a.png", "/tmp/b.png"):
            rows.append({"message_id": "m1", "kind": "final", "text": "",
                         "media_cmd": "send-image", "media_path": path,
                         "ckey": "m1|final|send-image|%s" % path})
        return rows

    def test_mixed_failure_parks_every_failed_image(self):
        """Text went out, two images failed: both must be parked.

        The queue key had no media path, so the second image merged into
        the first one's row; the message was closed and b.png was never
        retried or reported (reproduced against main 750aa57)."""
        import send_settle
        write(self.tmp / "processed.json", [])
        text = {"message_id": "m1", "kind": "final", "text": "hi",
                "media_cmd": None, "media_path": "", "ckey": "m1|final|text"}
        images = self._two_failed_images()
        send_settle.settle([text] + images, ["m1"], [], ["m1", "m1"], [],
                           images, lookup={"m1": ("u1", "tok1")})
        parked = sorted(e["media_path"] for e in self.sr.load_media_retry())
        self.assertEqual(parked, ["/tmp/a.png", "/tmp/b.png"])
        self.assertEqual(load(self.tmp / "processed.json"), ["m1"])

    def test_drain_sends_each_parked_image_of_one_message(self):
        import send_deliver
        self.sr.queue_media_retry(self._two_failed_images(), rc=2,
                                  lookup={"m1": ("u1", "tok1")})
        sent = []

        def fake_send(entry, contact):
            sent.append(entry["media_path"])
            return 0
        ids, kept, dropped = send_deliver.drain_media_retry(
            {}, send=fake_send, claim=True)
        self.assertEqual(sorted(sent), ["/tmp/a.png", "/tmp/b.png"])
        self.assertEqual((kept, dropped), ([], []))
        self.assertEqual(self.sr.load_media_retry(), [])
        self.assertEqual(load(self.tmp / "sending.json"), {})

    def test_legacy_retry_claim_still_blocks(self):
        """A claim written by the old code (no path in the key) must still
        mark the line busy, so a mixed-version deploy cannot double-send."""
        import send_deliver
        entry = self._two_failed_images()[0]
        now = int(time.time())
        write(self.tmp / "sending.json",
              {"m1|retry|send-image": {"at": now, "by": 1,
                                       "expires_ts": now + 600}})
        claimed, busy = send_deliver.claim_media_retry_entries([entry])
        self.assertEqual((claimed, len(busy)), ([], 1))

    def test_journal_append_after_torn_write_keeps_records(self):
        Path(self.st.JOURNAL).write_text('{"ckey": "m0|final|text", "sta')
        self.assertTrue(self.sr.journal_append(
            [{"ckey": "m1|final|text", "state": "claimed", "at": 1}]))
        self.assertEqual([r["ckey"] for r in self.st.read_lines(self.st.JOURNAL)],
                         ["m1|final|text"])
        Path(self.st.UNCONFIRMED).write_text('{"message_id": "m0", "te')
        self.assertTrue(self.st.append_unconfirmed([{"message_id": "m1"}]))
        self.assertEqual(self.st.read_lines(self.st.UNCONFIRMED),
                         [{"message_id": "m1"}])

    def test_concurrent_recovery_reports_a_lost_claim_once(self):
        """Two senders starting together must not both report one loss."""
        import threading
        now = int(time.time())
        self.sr.journal_append([
            {"ckey": "m1|final|text", "state": "claimed", "at": now - 1000,
             "expires_ts": now - 500, "pid": 999999,
             "message_id": "m1", "kind": "final", "text": "hi"}])
        real = self.st._pid_alive

        def slow_pid_alive(pid):
            time.sleep(0.3)   # widen the read-then-mark window
            return real(pid)
        self.st._pid_alive = slow_pid_alive
        self.addCleanup(setattr, self.st, "_pid_alive", real)
        results = []
        threads = [threading.Thread(
            target=lambda: results.append(self.sr.recover_journal(now)))
            for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(sorted(len(r) for r in results), [0, 1])
        lines = Path(self.st.UNCONFIRMED).read_text().splitlines()
        self.assertEqual(len(lines), 1)

    def test_media_retry_queue_merges_duplicates(self):
        self.sr.queue_media_retry(self._parked("m9"), rc=2)
        self.sr.queue_media_retry(self._parked("m9"), rc=-1)
        entries = self.sr.load_media_retry()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["attempts"], 0)
        self.assertEqual(entries[0]["last_rc"], -1)

    def test_media_retry_success_clears_queue(self):
        self.sr.queue_media_retry(self._parked("m7"), rc=2)
        sent, kept, dropped = self.sr.drain_media_retry(
            {"m7": ("u1", "t7")}, send=lambda r, c: 0)
        self.assertEqual(sent, ["m7"])
        self.assertEqual(kept, [])
        self.assertEqual(dropped, [])
        self.assertEqual(self.sr.load_media_retry(), [])

    def test_media_retry_gives_up_visibly(self):
        self.sr.queue_media_retry(self._parked("m8"), rc=2)
        lookup = {"m8": ("u1", "t8")}
        for _ in range(self.st.MEDIA_RETRY_MAX_ATTEMPTS - 1):
            sent, kept, dropped = self.sr.drain_media_retry(
                lookup, send=lambda r, c: 2)
            self.assertEqual(sent, [])
            self.assertEqual(len(kept), 1)
        sent, kept, dropped = self.sr.drain_media_retry(
            lookup, send=lambda r, c: 2)
        self.assertEqual([e["message_id"] for e in dropped], ["m8"])
        self.assertEqual(kept, [])
        self.assertEqual(self.sr.load_media_retry(), [])
        lines = (self.tmp / "unconfirmed_sends.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["state"], "media-dropped")

    def test_media_retry_claim_blocks_second_sender(self):
        """Two senders must not both retry the same parked image."""
        self.sr.queue_media_retry(self._parked("m10"), rc=2)
        entry = self.sr.load_media_retry()[0]
        claimed, skipped = self.sr.claim_media_retry_entries([entry])
        self.assertEqual(len(claimed), 1)
        self.assertEqual(skipped, [])
        calls = []
        sent, kept, dropped = self.sr.drain_media_retry(
            {"m10": ("u1", "t10")},
            send=lambda r, c: calls.append(1) or 0, claim=True)
        self.assertEqual(calls, [])          # the live claim blocked it
        self.assertEqual(sent, [])
        self.assertEqual(kept, ["m10"])   # still queued, not counted as an attempt
        self.assertEqual(self.sr.load_media_retry()[0]["attempts"], 0)

    def test_busy_retry_entry_is_not_resurrected(self):
        """A line another sender completed must not come back as a duplicate."""
        self.sr.queue_media_retry(self._parked("m13"), rc=2)
        self.sr.queue_media_retry(self._parked("m14"), rc=2)
        self.sr.claim_media_retry_entries(
            [e for e in self.sr.load_media_retry() if e["message_id"] == "m13"])

        def send(row, contact):
            if row["message_id"] == "m14":
                # meanwhile the owner of m13 finished and removed it
                write(self.tmp / "media_retry.jsonl",
                      [e for e in self.sr.load_media_retry()
                       if e["message_id"] != "m13"])
            return 2

        sent, kept, dropped = self.sr.drain_media_retry(
            {"m13": ("u", "t"), "m14": ("u", "t")}, send=send, claim=True)
        ids = [e["message_id"] for e in self.sr.load_media_retry()]
        self.assertNotIn("m13", ids)      # settled elsewhere: not resurrected
        self.assertIn("m14", ids)         # our own failure stays queued
        self.assertIn("m13", kept)        # still reported as pending/in flight

    def test_media_timeout_covers_encrypt_upload_and_send(self):
        """360 s was shorter than the real media worst case (372 s).

        bridge.py can spend 60 s encrypting + two (20 s getuploadurl +
        120 s upload) attempts + 2 s backoff + 30 s sendmessage. Killing
        the child inside sendmessage used to look like "definitely not
        sent" and resending duplicated the image.
        """
        import reply_and_linger  # noqa: E402
        self.assertGreaterEqual(self.st.SEND_TIMEOUT_MEDIA, 372)
        self.assertGreater(self.st.CLAIM_TTL_SECS,
                           self.st.SEND_TIMEOUT_MEDIA)
        self.assertGreaterEqual(reply_and_linger.SEND_TIMEOUT_PER_REPLY,
                                372)
        self.assertGreaterEqual(reply_and_linger.send_timeout_secs(1),
                                self.st.SEND_TIMEOUT_MEDIA + 120)

    def test_retry_claim_ttl_covers_whole_batch(self):
        """All retry claims must outlive the drain that sends them."""
        entries = [self._parked("m%d" % i)[0] for i in (1, 2, 3)]
        claimed, skipped = self.sr.claim_media_retry_entries(entries)
        self.assertEqual([e["message_id"] for e in claimed],
                         ["m1", "m2", "m3"])
        self.assertEqual(skipped, [])
        sending = load(self.tmp / "sending.json", {})
        ttl = self.sr.claim_ttl_secs(3, 3)
        for claim in sending.values():
            self.assertEqual(claim["expires_ts"] - claim["at"], ttl)
        self.assertGreaterEqual(ttl, 3 * self.st.SEND_TIMEOUT_MEDIA)

    def test_retry_entry_is_settled_immediately(self):
        """A sent row leaves the queue before the next row is attempted."""
        self.sr.queue_media_retry(self._parked("m1"), rc=2)
        self.sr.queue_media_retry(self._parked("m2"), rc=2)
        seen = {}

        def send(row, contact):
            seen[row["message_id"]] = [
                e["message_id"] for e in self.sr.load_media_retry()]
            return 0 if row["message_id"] == "m1" else 2

        sent, kept, dropped = self.sr.drain_media_retry(
            {"m1": ("u", "t1"), "m2": ("u", "t2")}, send=send, claim=True)
        self.assertEqual(sent, ["m1"])
        self.assertEqual(kept, ["m2"])
        self.assertNotIn("m1", seen["m2"])
        remaining = self.sr.load_media_retry()
        self.assertEqual([e["message_id"] for e in remaining], ["m2"])
        self.assertEqual(remaining[0]["attempts"], 1)

    def test_retry_claim_is_refreshed_before_each_send(self):
        """A short batch TTL must not let later rows become claimable."""
        import send_deliver
        saved = send_deliver.claim_ttl_secs
        send_deliver.claim_ttl_secs = lambda n, m=0: 10
        try:
            observed = []

            def send(row, contact):
                claim = self.st.load_sending(int(time.time()))[
                    self.sr.media_retry_key(row)]
                observed.append(claim["expires_ts"] - int(time.time()))
                return 0

            self.sr.queue_media_retry(self._parked("m1"), rc=2)
            self.sr.queue_media_retry(self._parked("m2"), rc=2)
            self.sr.drain_media_retry(
                {"m1": ("u", "t1"), "m2": ("u", "t2")},
                send=send, claim=True)
            self.assertEqual(len(observed), 2)
            for left in observed:
                self.assertGreater(left, 100)   # refreshed, not the 10 s TTL
        finally:
            send_deliver.claim_ttl_secs = saved

    def test_lost_retry_claim_is_not_sent(self):
        """If another run took the entry over, sending would duplicate it."""
        entry = self._parked("m9")[0]
        with open(self.tmp / "media_retry.jsonl", "w") as f:
            json.dump([entry], f)
        with open(self.tmp / "sending.json", "w") as f:
            json.dump({self.sr.media_retry_key(entry): {
                "at": int(time.time()), "by": 999999,
                "expires_ts": int(time.time()) + 300}}, f)
        import send_deliver
        saved = send_deliver.claim_media_retry_entries
        send_deliver.claim_media_retry_entries = (
            lambda entries: (list(entries), []))
        calls = []
        try:
            sent, kept, dropped = self.sr.drain_media_retry(
                {"m9": ("u", "t9")},
                send=lambda row, contact: calls.append(1) or 0, claim=True)
        finally:
            send_deliver.claim_media_retry_entries = saved
        self.assertEqual(calls, [])
        self.assertEqual(sent, [])
        self.assertEqual([e["message_id"]
                          for e in self.sr.load_media_retry()], ["m9"])

    def test_media_retry_no_contact_gives_up_after_max(self):
        self.sr.queue_media_retry(self._parked("m11"), rc=2)
        for _ in range(self.st.MEDIA_RETRY_MAX_ATTEMPTS - 1):
            sent, kept, dropped = self.sr.drain_media_retry(
                {}, send=lambda r, c: 0)
            self.assertEqual(dropped, [])
            self.assertEqual(len(kept), 1)
        sent, kept, dropped = self.sr.drain_media_retry({}, send=lambda r, c: 0)
        self.assertEqual([e["message_id"] for e in dropped], ["m11"])
        self.assertEqual(self.sr.load_media_retry(), [])
        line = (self.tmp / "unconfirmed_sends.jsonl").read_text().splitlines()[-1]
        rec = json.loads(line)
        self.assertEqual(rec["state"], "dropped-no-contact")
        self.assertEqual(rec["attempts"], self.st.MEDIA_RETRY_MAX_ATTEMPTS)

    def test_only_terminal_lines_are_parked(self):
        """A late "已收到" must never follow the answer."""
        mixed = {"m12"}
        self.assertTrue(self.sr.retry_parkable(
            {"message_id": "m12", "kind": "final", "text": ""}, mixed))
        self.assertFalse(self.sr.retry_parkable(
            {"message_id": "m12", "kind": "ack", "text": "已收到"}, mixed))
        self.assertFalse(self.sr.retry_parkable(
            {"message_id": "m12", "kind": "status", "text": "..."}, mixed))
        self.assertFalse(self.sr.retry_parkable(
            {"message_id": "other", "kind": "final", "text": ""}, mixed))

    def test_journal_compaction_keeps_unresolved_claims(self):
        now = int(time.time())
        rows = []
        for i in range(10):
            rows.append({"ckey": "old%d" % i, "state": "sent",
                         "at": now - self.st.JOURNAL_MAX_AGE_SECS - 60})
        rows.append({"ckey": "recent", "state": "sent", "at": now - 60})
        rows.append({"ckey": "lost", "state": "claimed",
                     "at": now - self.st.JOURNAL_MAX_AGE_SECS - 999,
                     "expires_ts": now - 900, "pid": 999999})
        rows.append({"ckey": "lost", "state": "claimed",
                     "at": now - self.st.JOURNAL_MAX_AGE_SECS - 900,
                     "expires_ts": now - 800, "pid": 999999})
        self.sr.journal_append(rows)
        self.st.JOURNAL_COMPACT_MIN_LINES, saved = 1, self.st.JOURNAL_COMPACT_MIN_LINES
        try:
            self.assertTrue(self.sr.compact_journal(now))
        finally:
            self.st.JOURNAL_COMPACT_MIN_LINES = saved
        keys = [json.loads(l)["ckey"]
                for l in (self.tmp / "sending_lines.jsonl").read_text().splitlines()]
        self.assertNotIn("old0", keys)
        self.assertIn("recent", keys)
        self.assertEqual(keys.count("lost"), 1)

    def test_journal_append_waits_out_compaction_and_lands_in_new_file(self):
        """An append racing a compaction must end up in the replaced file.

        Before the journal lock, an append that landed between the
        compactor's read and its os.replace went into the old, unlinked
        inode: the "claimed" record (the only crash evidence) vanished.
        """
        import threading
        self.st.journal_append([{"ckey": "seed", "state": "sent",
                                 "at": int(time.time())}])
        done = threading.Event()

        def append():
            self.st.journal_append([{"ckey": "late", "state": "claimed",
                                     "at": int(time.time())}])
            done.set()
        with self.st.journal_file("r") as f:      # play the compactor
            f.read()
            t = threading.Thread(target=append)
            t.start()
            self.assertFalse(done.wait(0.3),
                             "append must wait while the journal is locked")
            self.st.atomic_write_lines(self.st.JOURNAL,
                                       [{"ckey": "seed", "state": "sent",
                                         "at": int(time.time())}])
        t.join(5)
        self.assertTrue(done.is_set())
        keys = [json.loads(l)["ckey"] for l in
                (self.tmp / "sending_lines.jsonl").read_text().splitlines()]
        self.assertEqual(keys, ["seed", "late"])

    def test_concurrent_appends_survive_repeated_compaction(self):
        import threading
        self.st.JOURNAL_COMPACT_MIN_LINES, saved = 1, self.st.JOURNAL_COMPACT_MIN_LINES
        self.addCleanup(setattr, self.st, "JOURNAL_COMPACT_MIN_LINES", saved)
        stop = threading.Event()

        def compactor():
            while not stop.is_set():
                self.st.compact_journal()

        def appender(n):
            for i in range(60):
                self.assertTrue(self.st.journal_append([{
                    "ckey": "w%d-%d" % (n, i), "state": "claimed",
                    "at": int(time.time())}]))
        c = threading.Thread(target=compactor)
        c.start()
        workers = [threading.Thread(target=appender, args=(n,))
                   for n in range(4)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(30)
        stop.set()
        c.join(30)
        keys = {json.loads(l)["ckey"] for l in
                (self.tmp / "sending_lines.jsonl").read_text().splitlines()}
        expected = {"w%d-%d" % (n, i) for n in range(4) for i in range(60)}
        self.assertEqual(expected - keys, set())

    def test_media_queue_keeps_rows_queued_during_drain(self):
        # The drain sends without the state lock (a media send can take
        # 420 s), so the bookkeeping path can queue a new line meanwhile.
        # Rewriting the file from the drain's own snapshot used to drop it.
        self.sr.queue_media_retry(self._parked("m5"), rc=2)

        def send(r, c):
            self.sr.queue_media_retry(self._parked("m4"), rc=2)
            return 0

        sent, kept, dropped = self.sr.drain_media_retry(
            {"m5": ("u1", "t5")}, send=send)
        self.assertEqual(sent, ["m5"])
        remaining = {e["message_id"] for e in self.sr.load_media_retry()}
        self.assertEqual(remaining, {"m4"})

    def test_split_retry_rows_keeps_non_terminal_in_replies(self):
        rows = [{"message_id": "m1", "kind": "ack", "text": "got it"},
                {"message_id": "m1", "kind": "final", "image": "/x.png"}]
        park, keep = self.sr.split_retry_rows(rows, {"m1"})
        self.assertEqual([r["kind"] for r in park], ["final"])
        self.assertEqual([r["kind"] for r in keep], ["ack"])

    def test_schedule_media_retry_has_one_hop_guard(self):
        self.sr.queue_media_retry(self._parked("m6"), rc=2)
        saved = os.environ.get("SEND_RETRY_SCHEDULED")
        os.environ["SEND_RETRY_SCHEDULED"] = "1"
        try:
            self.assertFalse(self.sr.schedule_media_retry(delay=0))
        finally:
            if saved is None:
                os.environ.pop("SEND_RETRY_SCHEDULED", None)
            else:
                os.environ["SEND_RETRY_SCHEDULED"] = saved

    def test_recover_journal_ignores_live_claim(self):
        now = int(time.time())
        self.sr.journal_append([
            {"ckey": "m3|final|text", "state": "claimed", "at": now - 1000,
             "expires_ts": now - 500, "pid": os.getpid(),
             "message_id": "m3", "kind": "final", "text": "still sending"},
        ])
        self.assertEqual(self.sr.recover_journal(now), [])

    # ----- loss hardening (2026-12-07) ----------------------------------
    def test_journal_failure_leaves_replies_and_sending_untouched(self):
        """No durable claim record means no claim, no truncation, no rollback."""
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "j1", "text": "hi"})
        now = int(time.time())
        write(self.tmp / "sending.json",
              {"old|final|text": {"at": now, "by": 1,
                                  "expires_ts": now + 600}})
        before = (self.tmp / "sending.json").read_bytes()
        orig = self.st.journal_append
        self.st.journal_append = lambda rows: False
        self.addCleanup(setattr, self.st, "journal_append", orig)
        claimed, skipped = self.sr.claim_replies()
        self.assertEqual(claimed, [])
        lines = (self.tmp / "replies.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["message_id"], "j1")
        self.assertEqual((self.tmp / "sending.json").read_bytes(), before)

    def test_line_claimed_elsewhere_stays_in_replies(self):
        """A claim held by another live run must survive this pass.

        Clearing the whole file here was the crash window: if this run died
        after claiming but before sending, the next run swept the still
        unsent line away.
        """
        now = int(time.time())
        held = self.sr.claim_key("held", "final", None)
        write(self.tmp / "sending.json",
              {held: {"at": now, "by": 999999, "expires_ts": now + 600}})
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "held", "text": "old"})
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "free", "text": "new"})
        claimed, skipped = self.sr.claim_replies()
        self.assertEqual([c["message_id"] for c in claimed], ["free"])
        self.assertIn("held", skipped)
        rows = [json.loads(line) for line in
                (self.tmp / "replies.jsonl").read_text().splitlines()]
        self.assertEqual([r["message_id"] for r in rows], ["held"])
        sending = load(self.tmp / "sending.json", {})
        self.assertIn("free|final|text", sending)
        self.assertIn(held, sending)

    def test_corrupt_processed_claim_refuses_without_touching_state(self):
        append_jsonl(self.tmp / "replies.jsonl",
                     {"message_id": "c1", "text": "hi"})
        (self.tmp / "processed.json").write_text("{broken")
        claimed, skipped = self.sr.claim_replies()
        self.assertEqual(claimed, [])
        self.assertEqual(len((self.tmp / "replies.jsonl")
                             .read_text().splitlines()), 1)
        self.assertFalse((self.tmp / "sending.json").exists())
        with self.assertRaises(self.st.StateCorrupt):
            self.st.load_processed()

    def test_corrupt_processed_settle_does_not_overwrite(self):
        (self.tmp / "processed.json").write_text("{broken")
        before = (self.tmp / "processed.json").read_bytes()
        with self.assertRaises(self.st.StateCorrupt):
            self.sr.settle([], [], [], [], [], [])
        self.assertEqual((self.tmp / "processed.json").read_bytes(), before)

    def test_settle_lands_durable_queues_before_processed(self):
        calls = []
        orig_write = self.st.atomic_write
        orig_lines = self.st.atomic_write_lines

        def record_write(path, data):
            calls.append(path)
            return orig_write(path, data)

        def record_lines(path, rows):
            calls.append(path)
            return orig_lines(path, rows)

        self.st.atomic_write = record_write
        self.st.atomic_write_lines = record_lines
        self.addCleanup(setattr, self.st, "atomic_write", orig_write)
        self.addCleanup(setattr, self.st, "atomic_write_lines", orig_lines)
        mixed = {"message_id": "mix", "kind": "final",
                 "media_cmd": "send-image", "media_path": "/x.png",
                 "text": "", "ckey": "mix|final|send-image"}
        pure = {"message_id": "pure", "kind": "final", "media_cmd": None,
                "media_path": None, "text": "hi",
                "ckey": "pure|final|text"}
        retry, requeued = self.sr.settle(
            [mixed, pure], ["mix"], [], ["mix", "pure"], [],
            [mixed, pure])
        self.assertEqual([r["message_id"] for r in retry], ["mix"])
        self.assertEqual([r["message_id"] for r in requeued], ["pure"])
        processed_at = calls.index(self.st.PROCESSED)
        self.assertLess(calls.index(self.st.MEDIA_RETRY), processed_at)
        self.assertLess(calls.index(self.st.REPLIES), processed_at)

    def test_atomic_write_lines_is_fsynced(self):
        calls = []
        orig = os.fsync
        os.fsync = lambda fd: calls.append(fd)
        self.addCleanup(setattr, os, "fsync", orig)
        path = self.tmp / "lines.jsonl"
        self.st.atomic_write_lines(str(path), [{"a": 1}])
        self.assertTrue(calls)
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual(rows, [{"a": 1}])

    def test_no_contact_final_line_is_parked_not_dropped(self):
        claimed = [{"message_id": "nc", "kind": "final", "text": "hi",
                    "media_cmd": None, "media_path": None,
                    "ckey": "nc|final|text"}]
        result = self.sr.deliver(claimed, {})
        self.assertEqual([r["message_id"] for r in result["no_contact"]],
                         ["nc"])
        self.sr.settle(claimed, [], [], result["failed"], [],
                       result["requeue"],
                       no_contact=result["no_contact"])
        entries = self.sr.load_media_retry()
        self.assertEqual([e["message_id"] for e in entries], ["nc"])
        self.assertEqual(entries[0]["attempts"], 0)
        self.assertFalse((self.tmp / "replies.jsonl").exists())


class IdentityAndProbeTests(unittest.TestCase):
    """2026-12-07: pid reuse, unconfirmed rotation, media type probe."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        sys.path.insert(0, str(REPO))
        import bridge  # noqa: E402
        import send_state  # noqa: E402
        self.bridge = bridge
        self.st = send_state
        self._saved = {n: getattr(send_state, n)
                       for n in ("UNCONFIRMED", "JOURNAL", "LOCK")}
        self._saved["MEDIA_PROBE"] = bridge.MEDIA_PROBE
        self._saved["LOG_FILE"] = bridge.LOG_FILE
        send_state.UNCONFIRMED = str(self.tmp / "unconfirmed.jsonl")
        # recover_journal appends to the journal: the live one is the
        # crash-forensics log and must never get a test's fake m20 row.
        send_state.JOURNAL = str(self.tmp / "sending_lines.jsonl")
        # recover_journal now marks losses under .state.lock.
        send_state.LOCK = str(self.tmp / ".state.lock")
        bridge.MEDIA_PROBE = str(self.tmp / "probe.jsonl")
        bridge.LOG_FILE = str(self.tmp / "bridge.log")

    def tearDown(self):
        for name, value in self._saved.items():
            if name in ("MEDIA_PROBE", "LOG_FILE"):
                setattr(self.bridge, name, value)
            else:
                setattr(self.st, name, value)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_identity_accepts_the_live_process(self):
        ident = self.st.run_identity()
        self.assertTrue(self.st.identity_alive(ident))
        self.assertNotIn(ident["pid"], (0, None))

    def test_identity_rejects_reused_pid(self):
        """A live pid with a different start time is not the same run."""
        ident = self.st.run_identity()
        ident["start"] = (ident["start"] or 0) + 12345
        self.assertFalse(self.st.identity_alive(ident))

    def test_identity_rejects_dead_and_foreign(self):
        ident = self.st.run_identity()
        ident["pid"] = 999999
        self.assertFalse(self.st.identity_alive(ident))
        other = dict(self.st.run_identity(), host="some-other-host")
        self.assertFalse(self.st.identity_alive(other))
        self.assertFalse(self.st.identity_alive(None))

    def test_recover_journal_uses_identity_not_bare_pid(self):
        """The crash record survived a pid that is now alive but is not us."""
        now = int(time.time())
        bogus = dict(self.st.run_identity())          # our own live pid
        bogus["start"] = (bogus["start"] or 0) + 999  # but a different run
        self.st.journal_append([{
            "ckey": "m20|final|text", "state": "claimed",
            "at": now - 1000, "expires_ts": now - 500,
            "pid": bogus["pid"], "ident": bogus,
            "message_id": "m20", "kind": "final", "text": "x"}])
        lost = self.st.recover_journal(now)
        self.assertEqual([r["message_id"] for r in lost], ["m20"])

    def test_unconfirmed_rotates_past_the_cap(self):
        path = self.tmp / "unconfirmed.jsonl"
        path.write_text("x" * (self.st.UNCONFIRMED_MAX_BYTES + 10), encoding="utf-8")
        self.assertTrue(self.st.append_unconfirmed([{"message_id": "m21"}]))
        self.assertTrue(Path(str(path) + ".1").exists())
        fresh = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
        self.assertEqual([r["message_id"] for r in fresh], ["m21"])

    def test_media_probe_records_each_type_once(self):
        msg = {"message_type": 3, "message_id": "m22",
               "item_list": [{"type": 3, "voice_item": {"media": {}},
                              "text_item": {"text": "secret"}}],
               "from_user_id": "u1", "context_token": "tok"}
        self.assertTrue(self.bridge.probe_media_shape(msg, "m22"))
        self.assertFalse(self.bridge.probe_media_shape(msg, "m22"))
        lines = [json.loads(l) for l in
                 (self.tmp / "probe.jsonl").read_text().splitlines() if l.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["message_type"], 3)
        self.assertEqual(lines[0]["items"][0]["type"], 3)
        self.assertIn("voice_item", lines[0]["items"][0]["keys"])
        raw = (self.tmp / "probe.jsonl").read_text()
        self.assertNotIn("secret", raw)     # key names only, never content
        self.assertNotIn("u1", raw)


class RetryQueueSelfContainedTests(unittest.TestCase):
    """2026-12-07: a parked media line must survive inbox compaction."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        sys.path.insert(0, str(REPO))
        import bridge  # noqa: E402
        import send_state  # noqa: E402
        import send_claim  # noqa: E402
        import send_deliver  # noqa: E402
        self.bridge, self.st = bridge, send_state
        self.sc, self.sd = send_claim, send_deliver
        self._saved = {}
        for mod, names in (
            (bridge, ["INBOX_FILE", "PROCESSED_FILE", "INBOX_OLD", "LOG_FILE",
                      "STATE_LOCK", "MEDIA_RETRY_FILE", "TO_REPLY_FILE",
                      "SENDING_FILE", "IMAGES_DIR"]),
            (send_state, ["INBOX", "PROCESSED", "PROCESSING", "REPLIES",
                          "TO_REPLY", "LOCK", "SENDING", "ACKED", "JOURNAL",
                          "UNCONFIRMED", "MEDIA_RETRY"]),
        ):
            for n in names:
                self._saved[(mod.__name__, n)] = getattr(mod, n)
                setattr(mod, n, str(self.tmp / getattr(mod, n).split("/")[-1]))
        for n in ("INBOX_COMPACT_MIN_LINES", "IMAGES_TTL_DAYS"):
            self._saved[("bridge", n)] = getattr(bridge, n)
        bridge.INBOX_COMPACT_MIN_LINES = 1   # archive from the very first row
        bridge.IMAGES_TTL_DAYS = 7

    def tearDown(self):
        for (mod_name, n), value in self._saved.items():
            mod = sys.modules[mod_name]
            setattr(mod, n, value)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed_closed_message_with_parked_media(self):
        now = int(time.time())
        append_jsonl(self.tmp / "inbox.jsonl", {
            "message_id": "m9", "from_user_id": "u1",
            "context_token": "tok9", "text": "发张图", "ts": now})
        write(self.tmp / "processed.json", ["m9"])

        write(self.tmp / "sending.json", [])
        self.sd.queue_media_retry(
            [{"message_id": "m9", "kind": "final", "media_cmd": "send-image",
              "media_path": "/tmp/m9.png", "text": ""}],
            rc=2, lookup={"m9": ("u1", "tok9")})

    def test_parked_entry_carries_the_recipient(self):
        self._seed_closed_message_with_parked_media()
        entry = self.sd.load_media_retry()[0]
        self.assertEqual(entry["to_user_id"], "u1")
        self.assertEqual(entry["context_token"], "tok9")

    def test_retry_still_works_after_inbox_is_archived(self):
        """The bug: compaction removed the only place the retry read the
        recipient from, so the parked image died after 3 attempts."""
        self._seed_closed_message_with_parked_media()
        self.assertEqual(self.bridge.compact_inbox(), 0)   # protected row stays
        calls = []
        sent, kept, dropped = self.sd.drain_media_retry(
            self.sc.load_lookup(),
            send=lambda r, c: calls.append(c) or 0)
        self.assertEqual(sent, ["m9"])
        self.assertEqual(calls, [("u1", "tok9")])
        self.assertEqual(self.sd.load_media_retry(), [])

    def test_fallback_to_stored_contact_when_row_is_gone(self):
        self._seed_closed_message_with_parked_media()
        (self.tmp / "inbox.jsonl").write_text("", encoding="utf-8")  # archived anyway
        calls = []
        sent, kept, dropped = self.sd.drain_media_retry(
            {}, send=lambda r, c: calls.append(c) or 0)
        self.assertEqual(sent, ["m9"])
        self.assertEqual(calls, [("u1", "tok9")])

    def test_clean_images_keeps_referenced_file(self):
        imgs = str(self.tmp / "images")
        self.bridge.IMAGES_DIR = imgs
        os.makedirs(imgs, exist_ok=True)
        old_img = os.path.join(self.bridge.IMAGES_DIR, "m9_0.jpg")
        old_other = os.path.join(self.bridge.IMAGES_DIR, "gone_0.jpg")
        for f in (old_img, old_other):
            Path(f).write_bytes(b"x")
            os.utime(f, (time.time() - 30 * 86400,) * 2)
        write(self.tmp / "to_reply.json",
              [{"message_id": "m9", "image_paths": [old_img]}])
        removed = self.bridge.clean_images()
        self.assertEqual(removed, 1)
        self.assertTrue(os.path.exists(old_img))     # still referenced
        self.assertFalse(os.path.exists(old_other))  # genuinely old

    def test_unrelated_processed_rows_are_still_archived(self):
        self._seed_closed_message_with_parked_media()
        append_jsonl(self.tmp / "inbox.jsonl", {
            "message_id": "other", "from_user_id": "u1",
            "context_token": "tokO", "text": "旧消息", "ts": 1})
        write(self.tmp / "processed.json", ["m9", "other"])
        self.assertEqual(self.bridge.compact_inbox(), 1)
        left = [json.loads(l)["message_id"]
                for l in (self.tmp / "inbox.jsonl").read_text().splitlines() if l.strip()]
        self.assertEqual(left, ["m9"])
class ServeClockTests(unittest.TestCase):
    """2026-12-07: serve.log must be UTC no matter how serve was started."""

    def setUp(self):
        sys.path.insert(0, str(REPO))
        import bridge  # noqa: E402
        self.bridge = bridge
        self._tz = os.environ.get("TZ")
        self._tm = time.tzname

    def tearDown(self):
        if self._tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._tz
        time.tzset()
        self.assertEqual(time.tzname, self._tm)

    def test_force_utc_logging_switches_the_process(self):
        self.bridge.force_utc_logging()
        self.assertEqual(time.strftime("%z"), "+0000")
        self.assertIn(time.tzname[0], ("UTC", "GMT"))

    def test_cmd_serve_sets_utc_before_any_log(self):
        src = (REPO / "bridge.py").read_text()
        body = src.split("def cmd_serve(args):", 1)[1]
        head = body.split("log(", 1)[0]      # everything up to the first log call
        self.assertIn("force_utc_logging()", head,
                      "cmd_serve must force UTC before its first log line")

    def test_watchdog_fails_closed_on_future_timestamp(self):
        src = (REPO / "hooks" / "wechat-clawbot-serve.sh").read_text()
        self.assertIn("hb_epoch > now + 120", src)
        self.assertIn("treating as stale", src)


# --- Repo isolation guard ---------------------------------------------------
# The bridge runs from its own checkout, so the repo directory IS the live
# state directory (bridge.log, sending_lines.jsonl, replies.jsonl ...).
# Running the tests on the live box must never touch it. Snapshot the
# top-level entries before any test and fail the run if one appeared.
_REPO_SNAPSHOT = None


def _repo_entries():
    return {p.name for p in REPO.iterdir()
            if p.name not in ("__pycache__", ".git")}


def setUpModule():
    global _REPO_SNAPSHOT
    _REPO_SNAPSHOT = _repo_entries()


def tearDownModule():
    leaked = sorted(_repo_entries() - (_REPO_SNAPSHOT or set()))
    if leaked:
        raise AssertionError(
            "tests wrote into the repo (live state dir): %s" % ", ".join(leaked))


if __name__ == "__main__":
    unittest.main(verbosity=2)
