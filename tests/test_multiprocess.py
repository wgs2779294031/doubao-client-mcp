"""Offline process contention and crash recovery with a synthetic desktop."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from doubao_client_mcp import jobs, runtime, server, usage

ASK = dict(question="synthetic", request_id="one", background=True)


class Desktop:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def ask(self, question, **kwargs):
        self.turn_context.update(question_hash="synthetic-hash", conversation_id="synthetic-id")
        self.on_turn_update()
        with (Path(os.environ["DOUBAO_MCP_LOCK_DIR"]) / "sends").open("a") as log:
            log.write("send\n")
        # Die before acknowledging the click, with the window lock held.
        os._exit(42)


def worker(action):
    root = Path(os.environ["DOUBAO_MCP_LOCK_DIR"])
    if action == "crash":
        with patch.object(server, "client", return_value=Desktop()):
            server._invoke("doubao_ask", ASK)
        raise AssertionError("expected simulated crash")
    if action == "retry":
        with patch.object(server, "client", side_effect=AssertionError("duplicate send")):
            return server._invoke("doubao_ask", ASK)

    # Race the database without any desktop lock, then contend for the window.
    (root / str(os.getpid())).touch()
    if sys.stdin.readline().strip() != "go":
        raise AssertionError("missing start signal")
    job, fresh = jobs.reserve({"question": "sample"}, "common")
    for _ in range(2):
        if not usage.record("doubao_ask", "running", 0.25):
            raise AssertionError("lost counter")
    os.environ["DOUBAO_MCP_STATE_DIR"] = str(root / ("state-%d" % os.getpid()))
    checks = 0

    def waiting():
        nonlocal checks
        checks += 1
        if checks == 2:
            (root / ("waiting-%d" % os.getpid())).touch()
        return False

    with runtime.window_lock(runtime.port_number(), waiting):
        marker = root / "writer"
        marker.touch(exist_ok=False)
        time.sleep(0.04)
        marker.unlink()
    return [job.id, fresh]


class Processes(unittest.TestCase):
    def setUp(self):
        build = ROOT / "build"
        build.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=str(build))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=temp.name,
                         DOUBAO_MCP_LOCK_DIR=temp.name, DOUBAO_CDP_PORT="43123",
                         DOUBAO_DESKTOP="interactive", DOUBAO_ISOLATED="0",
                         DOUBAO_MCP_USAGE="1", PYTHONIOENCODING="utf-8")
        env.start()
        self.addCleanup(env.stop)

    def start(self, action):
        proc = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), action],
                                cwd=str(ROOT), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()
        self.addCleanup(cleanup)
        return proc

    def finish(self, proc, code=0):
        output, error = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, code, error)
        return json.loads(output) if output else None

    def wait_for_children(self, children, prefix=""):
        deadline = time.monotonic() + 20
        while not all((self.root / (prefix + str(p.pid))).exists() for p in children):
            for child in children:
                if child.poll() is not None:
                    self.fail(child.stderr.read())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def test_contention(self):
        children = [self.start("race") for _ in range(4)]
        self.wait_for_children(children)
        with runtime.window_lock(runtime.port_number()):
            for child in children:
                child.stdin.write(b"go\n")
                child.stdin.flush()
            # Each worker must encounter the same lock despite separate state paths.
            self.wait_for_children(children, "waiting-")
        results = [self.finish(child) for child in children]
        self.assertEqual(len({item[0] for item in results}), 1)
        self.assertEqual(sum(item[1] for item in results), 1)
        self.assertEqual(usage.report()["totals"]["requests"], 2 * len(children))
        with self.assertRaises(ValueError):
            jobs.reserve({"question": "changed"}, "common")

    def test_crash_and_retry(self):
        self.finish(self.start("crash"), code=42)
        task, = jobs.listing()["tasks"]
        self.assertEqual(task["status"], "dispatching")
        receipt = self.finish(self.start("retry"))
        self.assertEqual(receipt["task_id"], task["task_id"])
        self.assertEqual(receipt["status"], "send_unknown")
        self.assertFalse(receipt["ok"])
        self.assertEqual(jobs.get(task["task_id"]).view(), receipt)
        self.assertEqual(jobs.active("synthetic-id").context["question_hash"], "synthetic-hash")
        self.assertEqual((self.root / "sends").read_text(), "send\n")

    def test_stale_callback(self):
        with patch.object(jobs.time, "time", return_value=1000.0):
            first, _ = jobs.reserve({}, "key")
            stale = jobs.get(first.id)
            first.update(dict(confirmed=True, conversation_id="cid"))
            with self.assertRaises(RuntimeError):
                stale.update({}, dict(status="failed"))
            first.update(first.context, dict(status="done", answer="saved"))
            with self.assertRaises(RuntimeError):
                jobs.get(first.id).update({}, dict(status="running"))
            self.assertEqual(jobs.get(first.id).result["answer"], "saved")
            self.assertTrue(jobs.forget(first.id)["forgotten"])
            with self.assertRaises(RuntimeError):
                first.update({}, dict(status="running"))


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] in {"race", "crash", "retry"}:
        print(json.dumps(worker(sys.argv[1])))
    else:
        unittest.main()
