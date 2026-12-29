"""Offline queue contention and interrupted delivery across independent interpreters."""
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
from doubao_client_mcp import jobs, queue_store, server


def worker(action):
    root = Path(os.environ["DOUBAO_MCP_LOCK_DIR"])
    window = server._window

    def synchronized_window(*args, **kwargs):
        # Make both runners observe slot zero as empty before either can lock it.
        if action == "race":
            (root / ("ready-%s" % os.getpid())).touch()
            deadline = time.monotonic() + 12
            while len(list(root.glob("ready-*"))) < 2:
                if time.monotonic() >= deadline:
                    raise AssertionError("other runner did not reach the lock")
                time.sleep(0.02)
        return window(*args, **kwargs)

    class Desktop:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def ask(self, question, **kwargs):
            with (root / "sends").open("a", encoding="utf8") as log:
                log.write(question + "\n")
            if action == "crash":
                # Simulated click, but no confirmation or application callback yet.
                os._exit(42)
            self.turn_context.update(conversation_id="cid-" + question, confirmed=True)
            self.on_turn_update()
            return "answer-" + question

        def current_conversation(self):
            return dict(conversation_id=self.turn_context["conversation_id"])

    args = dict(action="run", request_id="same", continue_on_error=True,
                tasks=[dict(question="first"), dict(question="second")])
    with patch.object(server, "_window", synchronized_window), patch.object(server, "client", Desktop), \
            patch.object(server, "tool_doubao_launch", side_effect=AssertionError("unexpected launch")):
        return server._invoke("doubao_queue", args)


class QueueProcesses(unittest.TestCase):
    def setUp(self):
        (ROOT / "build").mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=str(ROOT / "build"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=temp.name,
                         DOUBAO_MCP_LOCK_DIR=temp.name, DOUBAO_CDP_PORT="43123",
                         DOUBAO_DESKTOP="interactive", DOUBAO_ISOLATED="0",
                         DOUBAO_MCP_USAGE="0", PYTHONIOENCODING="utf-8")
        env.start()
        self.addCleanup(env.stop)
        self.deadline = time.monotonic() + 35

    def start(self, action):
        proc = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), action],
                                cwd=str(ROOT), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()
            proc.stderr.close()

        self.addCleanup(cleanup)
        return proc

    def finish(self, proc, code=0):
        output, error = proc.communicate(timeout=max(0, self.deadline - time.monotonic()))
        self.assertEqual(proc.returncode, code, error)
        return json.loads(output) if output else None

    def test_two_runners(self):
        children = [self.start("race") for _ in range(2)]
        first, second = [self.finish(proc) for proc in children]
        self.assertEqual(first, second)
        self.assertEqual((first["status"], first["done"]), ("done", 2))
        self.assertEqual([r["answer"] for r in first["results"]], ["answer-first", "answer-second"])
        self.assertEqual(len(jobs.listing()["tasks"]), 2)
        self.assertEqual((self.root / "sends").read_text().splitlines(), ["first", "second"])

    def test_crash_after_reservation(self):
        self.finish(self.start("crash"), code=42)
        q = queue_store.open_queue("same")
        original = q.lookup(0)
        self.assertEqual(original.result["status"], "dispatching")
        self.assertIsNone(q.lookup(1))
        result = self.finish(self.start("retry"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "send_unknown")
        self.assertEqual([r["status"] for r in result["results"]], ["send_unknown", "queued"])
        self.assertEqual(result["results"][0]["task_id"], original.id)
        self.assertEqual(q.lookup(0).result["status"], "send_unknown")
        self.assertIsNone(q.lookup(1))
        self.assertEqual((self.root / "sends").read_text().splitlines(), ["first"])


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] in {"race", "crash", "retry"}:
        print(json.dumps(worker(sys.argv[1])))
    else:
        unittest.main()
