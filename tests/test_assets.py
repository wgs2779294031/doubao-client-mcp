"""Offline MCP fixtures. Only the simulated desktop sees the synthetic prompts."""
import base64
from contextlib import nullcontext
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import jobs, queueing, rich, server as api
if __package__:
    from .workflow_fixtures import disposable_db
else:
    from workflow_fixtures import disposable_db


IMAGE = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==")
VIDEO = b"".join(b"\0\0\0\x0c" + tag + b"data" for tag in (b"ftyp", b"moov", b"mdat"))
MEDIA = [dict(index=1, kind="image", source="blob", downloadable=True),
         dict(index=2, kind="video", source="blob", downloadable=True)]


def payload(index):
    raw = (IMAGE, VIDEO)[index - 1]
    return dict(info=MEDIA[index - 1], size=len(raw), encoded=base64.b64encode(raw).decode())


class Assets(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dest = Path(temp.name) / "输出"
        self.items = [dict(kind="image", prompt="synthetic-A"), dict(kind="video", prompt="synthetic-B")]
        self.video_answer = ""
        self.send = Mock(side_effect=self.dispatch)
        self.page = Mock()
        self.page.open_conversation.side_effect = lambda cid: setattr(self.page, "cid", cid)
        self.page.current_conversation.side_effect = lambda: dict(conversation_id=self.page.cid)
        self.launch = Mock(return_value=dict(ok=True, usable=True, desktop_verified=True))
        for guard in (
            disposable_db(temp.name),
            patch.dict(os.environ, DOUBAO_MCP_STATE_DIR=temp.name, DOUBAO_MCP_LOCK_DIR=temp.name,
                       DOUBAO_CDP_PORT="47778", DOUBAO_DESKTOP="background", DOUBAO_ISOLATED="1"),
            patch.object(api, "client", return_value=nullcontext(self.page)),
            patch.object(api.idle, "record_activity"), patch.object(api.usage, "record"),
            patch.object(api, "_log"), patch.object(api, "tool_doubao_launch", self.launch),
            patch.object(queueing.win_listener, "identity", return_value=(11, 111)),
            patch.object(queueing.instances, "verified_identity", return_value=(11, 111)),
            patch.dict(api.DISPATCH, doubao_ask=self.send),
            patch.object(api, "tool_doubao_task", side_effect=AssertionError("unexpected poll")),
        ):
            guard.start()
            self.addCleanup(guard.stop)

    def dispatch(self, args, cancel):
        job, fresh = jobs.reserve(args, args["request_id"])
        self.assertTrue(fresh)
        aid = "answer-" + job.id
        return job.update(dict(conversation_id="conv-" + job.id, answer_id=aid),
                          dict(ok=True, status="done", answer_id=aid,
                               answer=self.video_answer if args["skill"] == "视频生成" else ""))

    def call(self, **changes):
        args = dict(request_id="assets-offline", items=self.items, dest=str(self.dest))
        args.update(changes)
        req = dict(jsonrpc="2.0", id=17, method="tools/call",
                   params=dict(name="doubao_assets", arguments=args))
        pool = Mock()
        pool.submit.side_effect = lambda fn, *args: fn(*args)
        with patch.object(api, "_reply") as reply:
            api._dispatch_request(req, pool)
        reply.assert_called_once()
        result = reply.call_args.args[1]
        out = json.loads(result["content"][0]["text"])
        self.assertEqual(result["isError"], not out["ok"])
        return out

    def test_mixed_media_replay_and_edit(self):
        both = dict(sources=[], media=MEDIA)
        self.page.ev.side_effect = [both, payload(1), both, payload(2)]
        out = self.call()
        self.assertEqual(out.get("status"), "done", out)
        self.assertEqual([c.args[0]["skill"] for c in self.send.call_args_list], ["图片生成", "视频生成"])
        self.assertEqual([c.args[0]["question"] for c in self.send.call_args_list], ["synthetic-A", "synthetic-B"])
        self.assertEqual([c.args[0] for c in self.page.open_conversation.call_args_list],
                         [r["conversation_id"] for r in out["results"]])
        self.assertEqual([a["kind"] for a in out["artifacts"]], ["image", "video"])
        image, video = [Path(a["path"]) for a in out["artifacts"]]
        self.assertEqual((image.read_bytes(), video.read_bytes()), (IMAGE, VIDEO))
        for idx, file in enumerate((image, video), 1):
            self.assertEqual(file.parent, self.dest / self.items[idx-1]["kind"] / out["queue_id"] / f"{idx:04d}")
            record = json.loads((file.parent / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(record["task_id"], out["results"][idx-1]["task_id"])
        self.launch.reset_mock()
        replay = self.call()
        self.assertEqual(replay["artifacts"], out["artifacts"])
        self.assertEqual([d["reused"] for d in replay["downloads"]], [True, True])
        image.write_bytes(b"x" * len(IMAGE))
        changed = self.call(continue_on_error=True)
        self.assertEqual(changed["status"], "partial")
        self.assertEqual(changed["downloaded"], 1)
        self.assertEqual(changed["artifacts"], [out["artifacts"][1]])
        self.assertEqual(image.read_bytes(), b"x" * len(IMAGE))
        self.assertEqual(self.page.open_conversation.call_count, 2)
        self.assertEqual(self.send.call_count, 2)
        self.launch.assert_not_called()

    def test_preflight(self):
        self.dest.write_bytes(b"keep")
        for args in (dict(dest="relative"), dict(dest=str(self.dest)),
                     dict(dest=str(self.dest.parent / "unused"), items=[dict(kind="audio", prompt="fake")])):
            self.assertFalse(self.call(**args)["ok"])
        self.assertEqual(self.dest.read_bytes(), b"keep")
        self.launch.assert_not_called()
        self.send.assert_not_called()
        self.assertFalse(jobs.listing()["tasks"])

    def test_wrong_kind_then_retry_only_missing(self):
        both = dict(media=MEDIA, sources=[])
        self.page.ev.side_effect = [both, payload(1), dict(media=MEDIA[:1], sources=[])]
        first = self.call()
        self.assertEqual(first.get("status"), "partial", first)
        self.assertEqual(first["downloads"][1]["failures"][0]["reason"], "media_not_visible")
        self.assertEqual(first["downloaded"], 1)
        self.assertEqual(self.page.ev.call_count, 3)
        self.page.ev.side_effect = [both, payload(2)]
        again = self.call()
        self.assertEqual(again["status"], "done")
        self.assertEqual([d["reused"] for d in again["downloads"]], [True, False])
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.page.ev.call_count, 5)
        self.assertFalse(self.call(items=self.items[::-1])["ok"])
        self.assertEqual(self.send.call_count, 2)

    def test_partial_download_reuses_the_verified_file(self):
        pair = [MEDIA[0], dict(MEDIA[0], index=2)]
        view = dict(sources=[], media=pair)
        self.page.ev.side_effect = [view, payload(1), dict(error="unavailable")]
        failed = self.call(items=self.items[:1])
        self.assertEqual(failed["status"], "partial")
        original = Path(failed["artifacts"][0]["path"])
        self.page.ev.side_effect = [dict(sources=[], media=pair[:1])]
        shrunk = self.call(items=self.items[:1])
        self.assertEqual(shrunk["downloads"][0]["failures"][0]["reason"], "incomplete_media")
        self.assertFalse((original.parent / "manifest.json").exists())
        self.page.ev.side_effect = [view, payload(1), dict(payload(1), info=pair[1])]
        complete = self.call(items=self.items[:1])
        self.assertEqual(complete["status"], "done", complete)
        self.assertEqual(len(complete["artifacts"]), 2)
        self.assertEqual(Path(complete["artifacts"][0]["path"]), original)
        self.assertEqual(len(list(original.parent.iterdir())), 3)  # two images and the manifest
        self.assertEqual(self.send.call_count, 1)

    def clarification(self):
        self.video_answer = "请确认视频时长。"
        self.page.ev.side_effect = [dict(media=MEDIA, sources=[]), payload(1), dict(media=[], sources=[])]
        first = self.call()
        self.assertEqual(first.get("status"), "needs_review", first)
        self.assertEqual(first["downloads"][1]["status"], "needs_review")
        self.assertEqual(first["downloaded"], 1)
        self.assertEqual(first["results"][1]["answer"], self.video_answer)
        self.assertEqual(self.send.call_count, 2)
        self.page.reset_mock()
        self.launch.reset_mock()
        return first

    def follow_up(self, cid, status="done"):
        job, fresh = jobs.reserve(dict(conversation_id=cid, question="synthetic-follow-up"))
        self.assertTrue(fresh)
        aid = "later-" + job.id
        return job.update(dict(conversation_id=cid, confirmed=True, answer_id=aid),
                          dict(ok=True, status=status, answer_id=aid, answer="synthetic"))

    def test_review_and_explicit_follow_up(self):
        first = self.clarification()
        cid = first["results"][1]["conversation_id"]
        later = self.follow_up(cid)
        refs = [dict(index=2, task_id=later["task_id"])]
        self.page.ev.side_effect = [dict(media=MEDIA, sources=[]), payload(2)]
        with patch.object(rich, "save_media", wraps=rich.save_media) as save:
            done = self.call(follow_ups=refs)
            self.assertEqual(done.get("status"), "done", done)
            self.assertEqual(done["queue_id"], first["queue_id"])
            self.assertEqual(done["artifacts"][0], first["artifacts"][0])
            self.assertEqual([d["reused"] for d in done["downloads"]], [True, False])
            video = Path(done["artifacts"][1]["path"])
            self.assertEqual(video.read_bytes(), VIDEO)
            record = json.loads((video.parent / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(record["task_id"], later["task_id"])
            replay = self.call(follow_ups=refs)
            self.assertEqual(replay["artifacts"], done["artifacts"])
            self.assertEqual([d["reused"] for d in replay["downloads"]], [True, True])
            save.assert_called_once()
            self.assertEqual(save.call_args.args[1:3], (cid, later["answer_id"]))
        self.page.open_conversation.assert_called_once_with(cid)
        self.assertEqual(self.send.call_count, 2)

    def test_reject_invalid_follow_ups_before_download(self):
        first = self.clarification()
        original = first["results"][1]
        cid = original["conversation_id"]
        with patch.object(jobs.time, "time", return_value=1000):
            old = self.follow_up(cid)
        forgotten = self.follow_up(cid)
        jobs.forget(forgotten["task_id"])
        wrong = self.follow_up("different-conversation")
        pending = self.follow_up(cid, "running")
        valid = dict(index=2, task_id=self.follow_up(cid)["task_id"])
        cases = [[dict(index=2, task_id=row["task_id"])] for row in (original, old, forgotten, wrong, pending)]
        cases.extend([[valid, valid], [dict(valid, index=0)], [dict(valid, index=3)]])
        for number, refs in enumerate(cases):
            with self.subTest(case=number):
                self.assertFalse(self.call(follow_ups=refs)["ok"])
        self.assertFalse(self.call(request_id="unknown-batch", follow_ups=[valid])["ok"])
        self.assertEqual(self.send.call_count, 2)
        self.page.open_conversation.assert_not_called()
        self.page.ev.assert_not_called()
        self.assertEqual(len(list(self.dest.rglob("manifest.json"))), 1)

    def test_index_and_kind_must_both_match(self):
        self.page.cid = "fixture"
        self.page.ev.return_value = dict(media=MEDIA, sources=[])
        result = rich.save_media(self.page, "fixture", "answer", str(self.dest), index=1, kind_filter="video")
        self.assertFalse(result["ok"])
        self.assertEqual(result["artifacts"], [])
        self.page.ev.assert_called_once()
        self.assertFalse(self.dest.exists())


if __name__ == "__main__":
    unittest.main()
