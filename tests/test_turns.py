"""Offline turn correlation tests. No real client, network or chat directory."""
import json
import os
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from doubao_client_mcp import cdp_client as cc


class Clock:
    now = 1000

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, duration):
        self.now += duration


def user(mid, text="继续"):
    return dict(id=mid, role="user", t=text)


def assistant(mid, text="回复"):
    return dict(id=mid, role="assistant", t=text)


class Page(cc.DoubaoCDP):
    def __init__(self):
        super().__init__()
        self.ws = object()
        self.page = "convA"
        self.rows = []
        self.panel = {}
        self.sent = []
        self.state = {"working": False}
        self.files = []
        self.on_send = lambda: None
        self._snapshot_chats = Mock(return_value={"old": 999})
        self.collect_artifacts = Mock(side_effect=lambda **kw: self.files)
        self.stop_generation = Mock(return_value={"stopped": True})
        self._click_label = Mock(return_value=True)

    def connect(self):
        raise AssertionError("unexpected connection")

    def _call(self, *args, **kw):
        raise AssertionError("unexpected CDP request")

    def ev(self, expr, **kw):
        return True

    def current_conversation(self):
        return {"conversation_id": self.page, "title": "demo"}

    def open_conversation(self, cid):
        self.page = cid

    def _compose_and_send(self, question):
        self.sent.append(question)
        self.on_send()

    def _nodes(self):
        return list(self.rows)

    def choices(self):
        return self.panel

    def blocking_dialog(self):
        return {}

    def task_state(self):
        return self.state


class Turns(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        clock = patch.object(cc, "time", self.clock)
        clock.start()
        self.addCleanup(clock.stop)
        self.db = Page()
        self.db.rows = [user("q1"), assistant("a1", "旧答")]
        self.panel = dict(question="样式", choices=[dict(index=1, title="精简")], step="1/2")

    def test_same_question_no_new_bubble(self):
        db = self.db
        db.files = [{"name": "other.csv"}]
        with self.assertRaises(cc.SendUnknown) as cm:
            db.ask("继续", timeout=30)
        self.assertEqual(cm.exception.conversation_id, "convA")
        self.assertEqual(db.sent, ["继续"])
        self.assertFalse(db.collect_artifacts.called)

    def test_repeated_question_uses_new_ids(self):
        db = self.db
        db.on_send = lambda: db.rows.extend([user("q2"), assistant("a2", "新答")])
        snapshots = []
        db.on_turn_update = lambda: snapshots.append(dict(db.turn_context))
        self.assertEqual(db.ask("继续", timeout=20), "新答")
        self.assertEqual(snapshots[0]["prior_ids"], ["q1", "a1"])
        self.assertEqual(snapshots[-1]["question_id"], "q2")
        self.assertEqual(snapshots[-1]["answer_id"], "a2")
        for text in ("继续", "新答", "旧答"):
            self.assertNotIn(text, json.dumps(snapshots, ensure_ascii=False))

    def test_delayed_send_does_not_retry(self):
        db = self.db
        start = self.clock.time()
        db._nodes = lambda: db.rows + ([user("q2"), assistant("a2", "新答")]
                                        if self.clock.time() - start >= 11 else [])
        self.assertEqual(db.ask("继续", timeout=20), "新答")
        self.assertEqual(db.sent, ["继续"])

    def test_legacy_no_ids_requires_append_and_role(self):
        db = self.db
        db.rows = [user(""), assistant("", "旧答")]
        db.on_send = lambda: db.rows.extend([user(""), assistant("", "新答")])
        self.assertEqual(db.ask("继续", timeout=20), "新答")
        db.on_send = lambda: db.rows.extend([assistant("", "继续"), assistant("", "错答")])
        with self.assertRaises(cc.SendUnknown):
            db.ask("继续", timeout=5)

    def test_recycling_and_reordered_nodes_do_not_confirm(self):
        for rows in ([user("q1"), assistant("a1", "旧答")],
                     [assistant("a1", "旧答"), user("q1"), assistant("a2")],
                     [user("q2"), assistant("a2")]):
            db = Page()
            db.rows = [user("q1"), assistant("a1", "旧答")]
            db.on_send = lambda: setattr(db, "rows", rows)
            with self.assertRaises(cc.SendUnknown):
                db.ask("继续", timeout=3)
            self.assertEqual(len(db.sent), 1)

    def test_cloud_only_checks_current_assistant_once(self):
        db = self.db
        check = Mock(return_value=True)
        with self.assertRaises(cc.SendUnknown):
            db.ask_until("继续", check, timeout=25)
        check.assert_not_called()
        self.assertEqual(db.sent, ["继续"])
        db.on_send = lambda: db.rows.extend([user("q2"), assistant("a2", "新答")])
        self.assertTrue(db.ask_until("继续", check, timeout=10)["ok"])
        check.assert_called_once_with("新答")

    def test_generated_skill_prefix_needs_verified_selection(self):
        nodes = [user("q", "生成图片：蓝色风车"), assistant("a", "已生成")]
        context = dict(question_hash=cc.turn.fingerprint("蓝色风车"))
        self.assertEqual(cc.turn.observe(context, nodes), (False, ""))
        context["capabilities"] = {"skill": "图片生成"}
        self.assertEqual(cc.turn.observe(context, nodes), (True, "已生成"))
        self.assertEqual(cc.turn.observe(context, nodes), (True, "已生成"))
        self.assertEqual(context["question_id"], "q")

    def test_video_settings_are_not_free_form_suffixes(self):
        ctx = dict(question_hash=cc.turn.fingerprint("滚动的小球"), capabilities={"skill":"视频生成"})
        for suffix in ("，加文字", "，4s，720p 多出的指令", "，4s"):
            self.assertFalse(cc.turn.observe(ctx, [user("q", "生成视频：滚动的小球" + suffix)])[0])
        self.assertTrue(cc.turn.observe(ctx, [user("q", "生成视频：滚动的小球，4s，720p")])[0])

    def test_user_question_is_not_an_answer(self):
        db = self.db
        db.rows.append(user("q2", "新的问题"))
        result = db.wait_for_answer("convA", timeout=10)
        self.assertEqual((result["status"], result["answer"]), ("running", ""))
        db.rows.append(assistant("a2", "新答"))
        self.assertEqual(db.wait_for_answer("convA", timeout=8)["answer"], "新答")

    def test_no_roles_does_not_infer_from_parity(self):
        db = self.db
        db.rows = [dict(t=t) for t in ("旧问", "旧答", "新问")]
        self.assertEqual(db.wait_for_answer(timeout=8)["status"], "running")

    def test_media_queue_is_not_a_finished_answer(self):
        db = self.db
        db.rows[-1].update(media_pending=True)
        result = db.wait_for_answer("convA", timeout=8)
        self.assertEqual(result["status"], "running")
        self.assertTrue(result["progress"]["media_pending"])
        db.rows.append(assistant("final", "原图已就绪"))
        result = db.wait_for_answer("convA", timeout=8)
        self.assertEqual(result["answer"], "原图已就绪")

    def test_standalone_generation_receipt_and_late_delivery(self):
        note = "本次使用 示例 生成，大约需要 1-3 分钟。视频生成好后，我会主动发送给你。"
        rows = [user("q"), assistant("a", note)]
        db = cc.DoubaoCDP()
        db.ev = Mock(side_effect=lambda *a, **k: json.dumps(rows))
        self.assertTrue(db._nodes()[-1]["media_pending"])
        self.assertEqual(cc.turn.generated_answer(rows, "q", "a"), "")
        rows[-1]["media_card"] = True
        self.assertFalse(db._nodes()[-1]["media_pending"])
        self.assertEqual(cc.turn.generated_answer(rows, "q", "a"), "a")
        rows[-1].update(media_card=False, t="正在生成\n" + note)
        self.assertTrue(db._nodes()[-1]["media_pending"])
        rows.append(dict(assistant("final", ""), media=True))
        self.assertEqual(cc.turn.generated_answer(rows, "q", "a"), "final")
        self.assertEqual(cc.turn.generated_answer(rows, "other", "a"), "")
        self.assertEqual(cc.turn.generated_answer(rows, "q", "other"), "")
        rows.insert(-1, user("q2"))
        self.assertEqual(cc.turn.generated_answer(rows, "q", "a"), "")
        rows[-1] = assistant("a3", "请确认后我再开始生成视频。")
        self.assertFalse(db._nodes()[-1]["media_pending"])

    def test_cloud_waits_for_unlock_after_full_payload(self):
        db = self.db
        db.on_send = lambda: db.rows.extend([user("q2"), assistant("a2", "payload")])
        db.task_state = lambda: dict(break_visible=self.clock.time() < 1004)
        result = db.ask_until("继续", lambda text: text == "payload", timeout=15)
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(result["seconds"], 4)
        self.assertEqual(db.sent, ["继续"])

    def test_saved_question_cannot_be_replaced(self):
        db = self.db
        db.turn_context = {"conversation_id": db.page, "question_id": "q1"}
        db.rows.extend([user("q2"), assistant("a2", "别的任务")])
        r = db.wait_for_answer(timeout=10)
        self.assertEqual((r["status"], r["answer"]), ("running", ""))

    def test_new_page_waits_for_assigned_conversation(self):
        db = self.db
        db.page = ""
        db.rows = []
        def sent():
            db.page = "newA"
            db.rows.extend([user("q1"), assistant("a1")])
        db.on_send = sent
        self.assertEqual(db.ask("继续", timeout=10), "回复")
        self.assertEqual(db.turn_context["conversation_id"], "newA")

    def test_local_id_before_server_confirmation_is_not_persisted(self):
        db = self.db
        db.rows, db.page = [], ""
        snapshots = []
        db.on_turn_update = lambda: snapshots.append(db.turn_context.get("conversation_id"))
        def frame():
            provisional = self.clock.now < 1001
            db.page = "local_pending" if provisional else "realA"
            db.rows = [user("" if provisional else "remote"), assistant("answer")]
            return {"conversation_id": db.page}
        db.on_send = lambda: setattr(db, "current_conversation", frame)
        with self.assertRaises(cc.StillRunning):
            db.ask("继续", timeout=0)
        self.assertEqual(db.turn_context["conversation_id"], "realA")
        self.assertEqual(db.turn_context["question_id"], "remote")
        self.assertNotIn("local_pending", snapshots)
        self.assertEqual(db.sent, ["继续"])

    def test_unconfirmed_local_id_does_not_leak_as_a_task(self):
        db = self.db
        db.page, db.rows = "", []
        def sent():
            db.page = "local_unconfirmed"
            db.rows.append(user(""))
        db.on_send = sent
        with self.assertRaises(cc.SendUnknown):
            db.ask("继续", timeout=0)
        self.assertEqual(db.sent, ["继续"])
        self.assertFalse(db.turn_context.get("confirmed"))

    def test_history_checkpoint_interrupts_before_scrolling(self):
        db = self.db
        db.ev = Mock()
        with self.assertRaises(cc.CancelledError):
            db.history(limit=0, checkpoint=Mock(side_effect=cc.CancelledError("stop")))
        db.ev.assert_not_called()

    def test_page_switch_during_poll_is_rejected(self):
        db = self.db
        def switched():
            db.page = "convB"
            return {"working": False}
        db.task_state = switched
        with self.assertRaisesRegex(cc.CDPError, "切换"):
            db.wait_for_answer("convA", timeout=10)

    def test_resume_with_baseline_after_early_return(self):
        db = self.db
        db.on_send = lambda: db.rows.append(user("q2"))
        with self.assertRaises(cc.StillRunning):
            db.ask("继续", timeout=0)
        self.assertEqual(db.turn_context["question_id"], "q2")
        self.assertEqual(self.clock.now, 1000)
        restored = Page()
        restored.turn_context = json.loads(json.dumps(db.turn_context))
        restored.rows = [user("q2")]
        restored.files = [{"name": "result.md"}]
        self.clock.sleep(100)
        r = restored.wait_for_answer("convA", timeout=10)
        self.assertEqual((r["status"], r["artifacts"]), ("done", restored.files))
        restored._snapshot_chats.assert_not_called()
        restored.collect_artifacts.assert_called_with(since_ts=1000, baseline={"old": 999})

    def test_choice_timeout_does_not_reuse_previous_answer(self):
        db = self.db
        db.panel = self.panel
        db._click_label.side_effect = lambda index: setattr(db, "panel", {}) or True
        db.pick_choice("1")
        with self.assertRaises(cc.StillRunning) as cm:
            db._wait_reply(timeout=8)
        self.assertEqual(cm.exception.answer, "")
        db.rows.append(assistant("a2", "新答"))
        self.assertEqual(db._wait_reply(timeout=10)["answer"], "新答")

    def test_choice_with_delayed_ack_does_not_click_twice(self):
        db = self.db
        db.panel = self.panel
        with self.assertRaises(cc.StillRunning):
            db.pick_choice("1", expected_panel=self.panel)
        db._click_label.assert_called_once_with(1)

    def test_still_working_and_choice_changed(self):
        db = self.db
        db.state = {"working": True}
        with self.assertRaises(cc.StillRunning):
            db._wait_reply(timeout=8)
        db.panel = dict(self.panel, step="2/2")
        with self.assertRaises(cc.NeedsChoice) as cm:
            db.answer_choices(["1"], expected_panel=self.panel)
        self.assertEqual(cm.exception.step, "2/2")
        db._click_label.assert_not_called()

    def test_cancel_wait_and_choice(self):
        db = self.db
        for call in (db.wait_for_answer, db._wait_reply,
                     lambda **kw: db.answer_choices(["1"], **kw),
                     lambda **kw: db.pick_choice("1", **kw)):
            with self.assertRaises(cc.CancelledError):
                call(cancel_check=lambda: True)
        db.panel = self.panel
        with self.assertRaises(cc.CancelledError):
            db.answer_choices(["1"], cancel_check=Mock(side_effect=[False, False, True]))
        db._click_label.assert_not_called()

    def test_body_keeps_indentation(self):
        code = "    def foo():\n        return 1\n\n    print(foo())"
        self.assertEqual(self.db._extract_reply(code + "\n免费\n今天 03:00", ""), code)
        self.assertEqual(cc.shape_history([dict(text=code)])["messages"][0]["text"], code)

    def test_attachment_counts_are_exact_and_simultaneous(self):
        db = self.db
        db._call = Mock(return_value={"result": {"root": {"nodeId": 1}, "nodeId": 2}})
        with patch.object(cc.os.path, "exists", return_value=True):
            for shown in ("数据.csv", "旧数据.csv\n数据.csv"):
                db.ev = Mock(side_effect=[""] + [shown] * 20)
                with self.assertRaises(cc.CDPError):
                    db.attach_files(["a/数据.csv", "b/数据.csv"], wait=5)
            db.ev = Mock(side_effect=["", "数据.csv\n数据.csv"])
            self.assertEqual(db.attach_files(["a/数据.csv", "b/数据.csv"])["count"], 2)

    def test_history_complete_only_after_full_scan(self):
        db = self.db
        db.ev = Mock(return_value="")
        self.assertFalse(db.history(limit=0)["complete"])
        sample = dict(sh=100, ch=100, st=0, items=[dict(id="m", text="正文")])
        db.ev = Mock(return_value=json.dumps(sample))
        self.assertTrue(db.history(limit=0)["complete"])
        self.assertFalse(db.history(limit=0, max_chars=1)["complete"])
        db.ev.return_value = json.dumps(dict(sample, sh=200))
        self.assertFalse(db.history(limit=0)["complete"])
        sample["items"].append(dict(id="photo", text="", kind="image", top=1))
        db.ev.return_value = json.dumps(sample)
        history = db.history(limit=0)
        self.assertTrue(history["complete"])
        self.assertEqual((history["with_text"], history["media_only"], history["skipped"]), (1, 1, 0))
        self.assertEqual(history["messages"][-1]["message_id"], "photo")
        sample["items"][-1]["kind"] = "other"
        db.ev.return_value = json.dumps(sample)
        self.assertFalse(db.history(limit=0)["complete"])

    def _mock_composer(self, draft="继续", fail_enter=False):
        db = self.db
        db._compose_and_send = cc.DoubaoCDP._compose_and_send.__get__(db)
        db._focus_input = Mock(return_value="ok")
        db._clear_input = Mock()
        def evaluate(expr, **kwargs):
            if "chat_input_send_button" in expr:
                self.assertIn("contains(document.activeElement)", expr)
                self.assertIn("location.pathname", expr)
                return "absent" if draft == "继续" else "draft_changed"
            if "InputEvent" in expr:
                return "ok:2"
            return True
        def dispatch(method, params, **kw):
            if method == "Input.dispatchKeyEvent" and params.get("type") == "keyDown":
                if fail_enter:
                    raise cc.CDPError("lost reply")
                db.rows.extend([user("q2"), assistant("a2", "新答")])
        db.ev = evaluate
        db._call = Mock(side_effect=dispatch)
        return db

    def test_composer_only_uses_one_send_gesture(self):
        db = self._mock_composer()
        self.assertEqual(db.ask("继续", timeout=10), "新答")
        self.assertEqual([c.args[0] for c in db._call.call_args_list],
                         ["Input.insertText"] + ["Input.dispatchKeyEvent"] * 2)

    def test_existing_draft_blocks_input(self):
        db = self._mock_composer()
        db.ev = Mock(return_value=False)
        with self.assertRaisesRegex(cc.CDPError, "草稿"):
            db.ask("继续", timeout=10)
        db._call.assert_not_called()
        db._clear_input.assert_not_called()

    def test_send_button_never_falls_through_to_enter(self):
        db = self._mock_composer()
        evaluate = db.ev
        def button(expr, **kw):
            if "chat_input_send_button" in expr:
                db.rows.extend([user("q2"), assistant("a2", "按钮发送")])
                return "clicked"
            return evaluate(expr, **kw)
        db.ev = button
        self.assertEqual(db.ask("继续", timeout=10), "按钮发送")
        self.assertEqual(db._call.call_count, 1)

    def test_enter_ack_lost_is_send_unknown(self):
        db = self._mock_composer(fail_enter=True)
        with self.assertRaises(cc.SendUnknown):
            db.ask("继续", timeout=10)
        self.assertEqual(db._call.call_count, 2)

    def test_draft_change_blocks_enter(self):
        db = self._mock_composer(draft="继续继续")
        with self.assertRaisesRegex(cc.CDPError, "输入框内容"):
            db.ask("继续", timeout=10)
        self.assertEqual(db._call.call_count, 1)

    def test_after_choice_disappearing_baseline_blocks_wrong_files(self):
        db = self.db
        db.panel = self.panel
        db._click_label.side_effect = lambda index: setattr(db, "panel", {}) or True
        db.pick_choice("1")
        db.rows = [user("q3"), assistant("a3", "新的任务")]
        db.files = [{"name": "other-task.txt"}]
        with self.assertRaises(cc.StillRunning):
            db._wait_reply(timeout=8)
        db.collect_artifacts.assert_not_called()

    def test_question_switch_during_collection_does_not_return_old_answer(self):
        db = self.db
        def switched(**kwargs):
            db.rows.append(user("q2"))
            return []
        db.collect_artifacts.side_effect = switched
        result = db.wait_for_answer(timeout=8)
        self.assertEqual(result["status"], "running")
        self.assertEqual(result["answer"], "")

    def test_new_page_cannot_silently_become_an_existing_chat(self):
        db = self.db
        db.ev = lambda expr, **kw: "" if "current-workbench-chip" in expr else True
        db.ensure_new_page = lambda mode: setattr(db, "page", "other")
        with self.assertRaisesRegex(cc.CDPError, "切换"):
            db.ask("继续", mode="work")
        self.assertFalse(db.sent)

    def test_no_input_when_login_prompt_is_visible(self):
        db = self._mock_composer()
        db.ev = lambda expr, **kw: "login_required" if "扫码登录" in expr else True
        with self.assertRaisesRegex(cc.CDPError, "登录"):
            db.ask("继续", conversation_id="convA")
        db._call.assert_not_called()

    def test_failed_in_page_checks_do_not_fall_back_to_enter(self):
        for reason in ("conversation_changed", "login_required", "attachments_changed",
                       "settings_changed", "disabled"):
            db = self._mock_composer()
            before = db.ev
            def evaluate(expr, **kwargs):
                if "button.click()" in expr:
                    self.assertIn("location.pathname", expr)
                    self.assertIn("contains(document.activeElement)", expr)
                    self.assertIn("attachment_file_item", expr)
                    self.assertIn("扫码登录", expr)
                    return reason
                return before(expr, **kwargs)
            db.ev = evaluate
            with self.assertRaises(cc.CDPError) as exc:
                db.ask("继续", conversation_id="convA")
            self.assertNotIsInstance(exc.exception, cc.SendUnknown)
            self.assertFalse(db._enter_attempted)
            db._call.assert_called_once_with("Input.insertText", {"text": "继续"})

    def test_existing_conversation_requires_explicit_environment_match(self):
        db = self.db
        for active in ("", "云电脑", "其他设备"):
            db.current_env = Mock(return_value=active)
            with self.assertRaisesRegex(cc.CDPError, "执行环境"):
                db.ask("继续", conversation_id="convA", env="local")
            self.assertFalse(db.sent)
        db.current_env = Mock(return_value="本地电脑")
        db.on_send = lambda: db.rows.extend([user("q2"), assistant("a2")])
        self.assertEqual(db.ask("继续", conversation_id="convA", env="local"), "回复")
        self.assertEqual(db.last_env["env"], "本地电脑")

    def test_choices_use_unique_titles_and_bind_to_original_question(self):
        db = self.db
        db.panel = dict(question="样式", choices=[
            dict(index=1, title="不发送"), dict(index=2, title="发送"),
            dict(index=3, title="发送完整内容")])
        self.assertEqual(db._match_choice(db.panel, "发送")["index"], 2)
        with self.assertRaisesRegex(cc.CDPError, "多个"):
            db.pick_choice("发")
        with self.assertRaisesRegex(cc.CDPError, "序号"):
            db.pick_choice("4")
        db.turn_context.update(question_id="q1", confirmed=True)
        db.rows.append(user("q2", "其他任务"))
        with self.assertRaisesRegex(cc.CDPError, "不属于原任务"):
            db.pick_choice("2", expected_panel=db.panel)
        db._click_label.assert_not_called()

    def test_cancel_only_stops_verified_active_generation(self):
        db = self.db
        db.turn_context.update(question_id="q1", confirmed=True)
        for running in (False, True):
            db.state = dict(working=running, break_visible=running)
            with self.assertRaises(cc.CancelledError):
                db.wait_for_answer("convA", cancel_check=Mock(side_effect=[False, True]))
            self.assertEqual(db.stop_generation.call_count, int(running))
        db._composer_right_button = Mock(return_value=dict(kind="pos", x=1, y=2))
        db._click_at = Mock()
        self.assertFalse(cc.DoubaoCDP.stop_generation(db)["stopped"])
        db._click_at.assert_not_called()

    def test_upload_bubbles_match_the_exact_multiset_of_file_names(self):
        paths = ["a/样例 文本.txt", "b/样例 文本.txt"]
        for names, expected in [(["样例 文本.txt", "样例 文本.txt"], True),
                                (["样例 文本.txt"], False),
                                (["样例 文本.txt", "样例文本.txt"], False),
                                (["", ""], False), ([], False)]:
            db = Page()
            db.attach_files = Mock(return_value={"attached": paths, "count": len(paths)})
            first = dict(user("files", ""), attachment_count=len(names), attachment_names=names)
            db.on_send = lambda: db.rows.extend([first, user("q1"), assistant("a1")])
            if expected:
                self.assertEqual(db.ask("继续", files=paths, timeout=8), "回复")
                self.assertEqual(db.turn_context["question_id"], "q1")
                self.assertNotIn("样例", json.dumps(db.turn_context, ensure_ascii=False))
            else:
                with self.assertRaises(cc.SendUnknown):
                    db.ask("继续", files=paths, timeout=8)
            self.assertEqual(db.sent, ["继续"])

    def test_empty_user_placeholder_is_never_ignored_without_uploads(self):
        db = self.db
        db.on_send = lambda: db.rows.extend([user("empty", ""), user("q2"), assistant("a2")])
        with self.assertRaises(cc.SendUnknown):
            db.ask("继续", timeout=5)

    def test_environment_waits_for_work_toolbar_without_double_click(self):
        db = self.db
        db.current_env = Mock(side_effect=["", "本地电脑", "本地电脑", "云电脑"])
        db._click_rect = Mock(return_value=True)
        db._dismiss_model_overlay = Mock(return_value=False)
        self.assertEqual(db.set_env("cloud"), {"env": "云电脑", "changed": True, "before": "本地电脑"})
        self.assertEqual(db._click_rect.call_count, 2)
        db._click_rect.reset_mock()
        db.current_env = Mock(return_value="")
        with self.assertRaisesRegex(cc.CDPError, "环境控件"):
            db.set_env("local", timeout=1)
        db._click_rect.assert_not_called()

    def test_model_selection_prefers_exact_name_and_rejects_ambiguity(self):
        db = self.db
        db.current_model = Mock(return_value="Kimi K3.1 Pro 高速 最高")
        db._open_model_menu = Mock(return_value=["Kimi K3.1 Pro 高速", "Kimi K3.1 Pro", "豆包 2.1 Lite"])
        db._close_model_menu = Mock()
        db._click_rect = Mock(return_value=True)
        with self.assertRaisesRegex(cc.CDPError, "不唯一"):
            db.select_model("Kimi")
        db._click_rect.assert_not_called()
        db.current_model = Mock(side_effect=["Kimi K3.1 Pro 高速 最高", "Kimi K3.1 Pro 极高"])
        picked = db.select_model("Kimi K3.1 Pro")
        self.assertEqual(picked["model"], "Kimi K3.1 Pro")
        self.assertTrue(picked["changed"])
        db.current_model = Mock(side_effect=["Kimi K3.1 Pro 极高", "豆包 2.1 Lite 高"])
        self.assertEqual(db.select_model("豆包")["model"], "豆包 2.1 Lite")
        db.current_model = Mock(side_effect=["其他", "Kimi K3.1 Pro 高速"])
        with self.assertRaisesRegex(cc.CDPError, "没生效"):
            db.select_model("Kimi K3.1 Pro")

    def test_turn_records_actual_model(self):
        db = self.db
        db.select_model = Mock(return_value={"model": "豆包 2.1 Lite", "changed": True})
        db.on_send = lambda: db.rows.extend([user("q2"), assistant("a2")])
        db.ask("继续", model="豆包", timeout=10)
        self.assertEqual(db.turn_context["model"], "豆包 2.1 Lite")

    def test_lost_reply_never_replays_a_mutation(self):
        for name, params in (("Runtime.evaluate", {"expression": "el.click()"}),
                             ("Page.navigate", {"url": "about:blank"})):
            db = cc.DoubaoCDP()
            db.ws = Mock()
            db.ws.recv.side_effect = cc.WebSocketConnectionClosedException("lost reply")
            db._reconnect = Mock()
            with self.assertRaises(cc.CDPError):
                if name == "Runtime.evaluate":
                    db.ev(params["expression"])
                else:
                    db._call(name, params)
            db._reconnect.assert_not_called()
            self.assertEqual(db.ws.send.call_count, 1)


if __name__ == "__main__":
    unittest.main()
