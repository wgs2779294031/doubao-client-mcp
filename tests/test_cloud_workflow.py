"""Exercise the real cloud workflow, queue, transfer and receipts with a fake desktop."""
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from doubao_client_mcp import cloud_fetch, collection, jobs, queue_store, runtime, server
from doubao_client_mcp.cdp_client import SendUnknown, cloud_workdir
if __package__:
    from .workflow_fixtures import disposable_db
else:
    from workflow_fixtures import disposable_db


class CloudWorkflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name) / "out"
        self.cid = "synthetic-cloud"
        self.paths = ["folder/manifest.json", "/tmp/报告.txt"]
        self.outputs = {cloud_workdir(self.cid) + "/" + self.paths[0]: b'{"synthetic":true}',
                        self.paths[1]: "模拟产物".encode("utf8")}
        self.db = Mock(port=43391, last_env={"env": "云电脑"}, last_artifacts=[],
                       artifact_candidates=[], last_permission=None, last_project=None,
                       last_attachments=None)
        self.db.current_conversation.return_value = {"conversation_id": self.cid}
        self.db.current_env.return_value = "云电脑"
        self.db.task_state.return_value = {}
        self.db.ask.side_effect = self.submit
        self.db.ask_until.side_effect = self.reply
        for guard in (
            disposable_db(tmp.name),
            patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=tmp.name, DOUBAO_MCP_LOCK_DIR=tmp.name,
                       DOUBAO_CDP_PORT="43391", DOUBAO_ISOLATED="0", DOUBAO_DESKTOP="interactive"),
            patch.object(server, "client"),
            patch.object(server.rich, "collect_rich", return_value={}),
            patch.object(server, "tool_doubao_launch", side_effect=AssertionError("unexpected launch")),
            patch.object(server.idle, "record_activity"),
            patch.object(server.queueing.win_listener, "identity", side_effect=AssertionError("unexpected probe")),
        ):
            guard.start()
            self.addCleanup(guard.stop)
        server.client.return_value.__enter__.return_value = self.db

    def submit(self, question, **options):
        self.db.turn_context.update(conversation_id=self.cid, confirmed=True, answer_id="answer-1")
        self.db.on_turn_update()
        return "Synthetic reply mentions /tmp/unrequested.txt"

    def reply(self, prompt, check, **options):
        for path, payload in self.outputs.items():
            if prompt == cloud_fetch.meta_prompt(path):
                text = "%d\n%s" % (len(payload), hashlib.sha256(payload).hexdigest())
            elif prompt == cloud_fetch.chunk_prompt(path, *cloud_fetch.plan_chunks(len(payload))[0]):
                text = "plaintext\n" + base64.b64encode(payload).decode("ascii") + "\n"
            else:
                continue
            return dict(ok=check(text), text=text)
        self.fail("unexpected retrieval prompt")

    def call(self, **options):
        args = dict(request_id="offline", question="Generate test files")
        args.update(options)
        server._validate_args("doubao_cloud_run", args)
        return server._invoke("doubao_cloud_run", args)

    def download(self, **options):
        return self.call(paths=self.paths, dest=str(self.dest), **options)

    def test_cloud_only_without_download(self):
        result = self.call(model="Synthetic model")
        self.assertEqual(result["status"], "done")
        kwargs = self.db.ask.call_args.kwargs
        self.assertEqual((kwargs["mode"], kwargs["env"], kwargs["conversation_id"]),
                         ("work", "cloud", None))
        self.assertEqual(kwargs["preferred"], ["Synthetic model"])
        self.db.ask_until.assert_not_called()
        self.assertFalse(self.dest.exists())

    def test_requested_paths_manifest_collision_and_verified_replay(self):
        result = self.download()
        self.assertEqual((result["status"], result["downloaded"]), ("done", 2))
        self.assertEqual(len(result["artifacts"]), 2)
        self.assertIn(json.dumps(self.paths, ensure_ascii=False), self.db.ask.call_args.args[0])
        self.assertEqual([c.args[0] for c in self.db.ask_until.call_args_list[::2]],
                         [cloud_fetch.meta_prompt(path) for path in self.outputs])
        self.assertEqual([c.args for c in self.db.open_conversation.call_args_list], [(self.cid,)] * 2)
        for index, (artifact, payload) in enumerate(zip(result["artifacts"], self.outputs.values()), 1):
            path = Path(artifact["path"])
            self.assertEqual(path.parent, self.dest / "cloud" / result["queue_id"] / ("%04d" % index))
            self.assertEqual(path.name, ("cloud-manifest.json", "报告.txt")[index - 1])
            self.assertEqual(path.read_bytes(), payload)
            self.assertEqual(artifact["sha256"], hashlib.sha256(payload).hexdigest())
            manifest = json.loads((path.parent / "manifest.json").read_text(encoding="utf8"))
            self.assertEqual(manifest["task_id"], result["results"][0]["task_id"])
            self.assertEqual(manifest["artifacts"][0]["sha256"], artifact["sha256"])
        server.client.reset_mock()
        replay = self.download()
        self.assertEqual(replay["artifacts"], result["artifacts"])
        self.assertTrue(all(d["reused"] for d in replay["downloads"]))
        path.write_bytes(b"x" * len(payload))
        corrupt = self.download()
        self.assertFalse(corrupt["ok"])
        self.assertEqual(corrupt["downloaded"], 1)
        server.client.assert_not_called()

    def test_interruption_requires_explicit_retry_and_skips_complete_slots(self):
        def interrupt(prompt, **kwargs):
            if prompt == cloud_fetch.meta_prompt(self.paths[1]):
                raise SendUnknown("synthetic interruption", self.cid)
            return self.reply(prompt, **kwargs)

        self.db.ask_until.side_effect = interrupt
        first = self.download()
        self.assertEqual((first["status"], first["downloaded"]), ("send_unknown", 1))
        self.db.ask_until.reset_mock()
        self.db.ask_until.side_effect = self.reply
        paused = self.download()
        self.assertEqual(paused["status"], "check_download")
        self.db.ask_until.assert_not_called()
        attempt = paused["retry_id"]
        self.db.ask_until.side_effect = interrupt
        self.assertEqual(self.download(retry_download=attempt)["status"], "send_unknown")
        self.db.ask_until.reset_mock()
        self.db.ask_until.side_effect = self.reply
        stale = self.download(retry_download=attempt)
        self.assertEqual(stale["status"], "check_download")
        self.assertNotEqual(stale["retry_id"], attempt)
        self.db.ask_until.assert_not_called()
        retried = self.download(retry_download=stale["retry_id"])
        self.assertEqual((retried["status"], retried["downloaded"]), ("done", 2))
        self.assertEqual([d["reused"] for d in retried["downloads"]], [True, False])
        self.assertEqual(self.db.ask_until.call_count, 2)
        self.assertEqual(self.db.ask_until.call_args_list[0].args[0], cloud_fetch.meta_prompt(self.paths[1]))
        self.db.ask.assert_called_once()

    def test_pending_turn_and_dialog_do_not_consume_retry(self):
        runtime.save_turn(dict(conversation_id=self.cid, managed_send=True))
        self.assertEqual(self.download()["status"], "blocked")
        runtime.save_turn(dict(conversation_id=self.cid), done=True)
        self.db.task_state.return_value = {"break_visible": True}
        self.assertEqual(self.download()["status"], "running")
        self.db.task_state.return_value = {}
        self.db.blocking_dialog.return_value = {"title": "synthetic"}
        self.assertEqual(self.download()["status"], "blocked")
        self.db.blocking_dialog.return_value = {}
        self.db.choices.return_value = {"choices": ["synthetic"]}
        self.assertEqual(self.download()["status"], "awaiting_choice")
        self.db.choices.return_value = {}
        self.db.ask_until.assert_not_called()
        self.assertEqual(self.download()["status"], "done")
        self.db.ask.assert_called_once()

    def test_forgotten_during_download_does_not_send(self):
        original = collection.collect
        def forget(result, *args):
            self.assertTrue(queue_store.forget(result["queue_request_id"])["forgotten"])
            return original(result, *args)
        with patch.object(collection, "collect", side_effect=forget):
            result = self.download()
        self.assertFalse(result["ok"])
        self.assertIn("不再关联", result["downloads"][0]["error"])
        self.db.ask_until.assert_not_called()
        with self.assertRaises(ValueError):
            self.download(retry_download="a"*32)
        self.db.ask.assert_called_once()

    def test_wrong_environment_blocks_followup(self):
        self.db.current_env.return_value = "我的云电脑备机"
        result = self.download()
        self.assertFalse(result["ok"])
        self.assertEqual(result["downloads"][0]["status"], "not_cloud")
        self.db.ask_until.assert_not_called()

    def test_environment_changes_during_metadata_request(self):
        def switch(prompt, **kwargs):
            self.db.current_env.return_value = "本地电脑"
            return self.reply(prompt, **kwargs)

        self.db.ask_until.side_effect = switch
        result = self.download()
        self.assertEqual(result["downloads"][0]["status"], "not_cloud")
        self.assertFalse(result["artifacts"])
        self.db.ask_until.assert_called_once()

    def test_size_cap_stops_before_chunk_request(self):
        result = self.download(max_bytes=1)
        self.assertEqual(result["downloads"][0]["status"], "too_big")
        self.assertEqual(result["artifacts"], [])
        self.db.ask_until.assert_called_once()

    def test_invalid_arguments_never_dispatch(self):
        dest = str(self.dest)
        for invalid in (dict(question=" "), dict(request_id=""), dict(env="local"), dict(mode="chat"),
                        dict(paths=["a"]), dict(dest=dest), dict(retry_download=True),
                        dict(paths=["a"], dest="relative"), dict(paths=["a", "a"], dest=dest),
                        dict(paths=["a", "./a"], dest=dest), dict(paths=["a", "b/../a"], dest=dest),
                        dict(paths=["."], dest=dest), dict(paths=["~"], dest=dest),
                        dict(paths=["file"], dest=dest, retry_download="wrong"),
                        dict(paths=["file"], dest=dest, retry_download="f"*32),
                        dict(paths=["a", "bad/"], dest=dest), dict(paths=["a\nb"], dest=dest),
                        dict(paths=self.paths, dest=dest, retry_download=1), dict(max_bytes=0)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.call(**invalid)
        server.client.assert_not_called()
        self.assertFalse(jobs.listing()["tasks"])


if __name__ == "__main__":
    unittest.main()
