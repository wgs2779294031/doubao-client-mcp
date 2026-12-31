"""Offline routing checks against the menu shape used by list_models()."""
from contextlib import nullcontext
import json
import shutil
import sqlite3
import subprocess
import unittest
from unittest.mock import Mock, patch

if __package__:
    from .test_turns import Clock, Page, assistant, user
else:
    from test_turns import Clock, Page, assistant, user
from doubao_client_mcp import cdp_client as cc, jobs, runtime, server as srv

from doubao_client_mcp.routing import STRATEGIES, choose, for_send


MENU = ["Kimi K3.1 Pro 高速", "Kimi K3.1 Pro", "豆包 2.1 Lite", "自动"]


class RoutingTests(unittest.TestCase):
    def test_only_a_single_fast_chat_label_can_be_an_implicit_alternative(self):
        for strategy in ("reasoning", "code", "research"):
            decision = for_send(["快速"], strategy, "task", None, allow_fast_fallback=True)
            self.assertTrue(decision["ok"] and decision["fallback"])
            self.assertEqual(decision["strategy"], strategy)
            self.assertEqual((decision["model"], decision["resolved_strategy"]), ("快速", "fast"))
            self.assertFalse(for_send(["快速"], strategy, "task", None)["ok"])
            self.assertFalse(for_send(["快速"], strategy, "task", ["专家"], allow_fast_fallback=True)["ok"])
            for menu in ([], ["快速", "快速"], ["快速", "其它"], ["其它"]):
                self.assertFalse(for_send(menu, strategy, "task", None, allow_fast_fallback=True)["ok"])
        normal = for_send(["快速", "专家"], "reasoning", "task", None, allow_fast_fallback=True)
        self.assertEqual(normal["model"], "专家")
        self.assertFalse(normal.get("fallback"))

    def test_late_model_control_and_rows_receive_one_click(self):
        db = cc.DoubaoCDP()
        db.ws = object()
        # Two missing controls followed by a usable one, then delayed rows.
        db.ev = Mock(side_effect=["", "", "", "", '{"x":30,"y":40}', [], MENU])
        db._call = Mock()
        with patch.object(cc, "time", Clock()):
            self.assertEqual(db._open_model_menu(), MENU)
        self.assertEqual([c.args[0] for c in db.ev.call_args_list[:5]],
                         [db._MODEL_POINT, db._MODEL_OVERLAY] * 2 + [db._MODEL_POINT])
        self.assertEqual([c.args[1]["type"] for c in db._call.call_args_list],
                         ["mouseMoved", "mousePressed", "mouseReleased"])

    def test_unavailable_model_control_never_clicks_or_dismisses_a_dialog(self):
        db = cc.DoubaoCDP()
        db.ws = object()
        db.ev = Mock(return_value="")
        db._call = Mock()
        with patch.object(cc, "time", Clock()), self.assertRaisesRegex(cc.CDPError, "可操作的模型菜单"):
            db._open_model_menu(timeout=1)
        db._call.assert_not_called()

    def test_missing_menu_rows_do_not_toggle_again(self):
        db = cc.DoubaoCDP()
        db.ws = object()
        db._click_rect = Mock(return_value=True)
        db.ev = Mock(return_value=[])
        db._close_model_menu = Mock()
        with patch.object(cc, "time", Clock()), self.assertRaisesRegex(cc.CDPError, "没有读到"):
            db._open_model_menu(timeout=1)
        db._click_rect.assert_called_once_with(db._MODEL_POINT)
        db._close_model_menu.assert_called_once_with()

    def test_only_mode_switches_close_the_menu_and_fail(self):
        db = cc.DoubaoCDP()
        db.ws = object()
        db._click_rect = Mock(return_value=True)
        db.ev = Mock(return_value=[None])
        db._close_model_menu = Mock()
        with patch.object(cc, "time", Clock()), self.assertRaisesRegex(cc.CDPError, "工作模式"):
            db.list_models()
        db._click_rect.assert_called_once_with(db._MODEL_POINT)
        db._close_model_menu.assert_called_once_with()

    def test_auto_intent_is_local_and_does_not_echo_question(self):
        for query, target, expected in [
            ("你好", "balanced", "自动"),
            ("一句话概括", "fast", MENU[0]),
            ("调试 Python", "code", MENU[1]),
            ("检索研究报告", "research", MENU[1]),
            ("推导公式", "reasoning", MENU[1]),
        ]:
            with self.subTest(query=query):
                result = choose(MENU, question=query + " sensitive-fragment")
                self.assertTrue(result["ok"])
                self.assertEqual(result["strategy"], "auto")
                self.assertEqual(result["resolved_strategy"], target)
                self.assertEqual(result["model"], expected)
                self.assertNotIn("sensitive-fragment", str(result))

    def test_chat_only_menu(self):
        menu = ["快速", "专家"]
        self.assertEqual(choose(menu)["model"], "快速")
        for strategy in ("code", "reasoning", "research"):
            self.assertEqual(choose(menu, strategy)["model"], "专家")
        self.assertIsNone(choose(menu, preferred=["自动"])["model"])

    def test_explicit_strategy_overrides_question(self):
        for strategy, model in [("fast", "DeepSeek V4.1 Flash"), ("reasoning", "X Thinking"),
                                ("code", "X Coder"), ("research", "X Deep Research"),
                                ("balanced", "自动")]:
            with self.subTest(strategy=strategy):
                result = choose([MENU[1], "自动", model] if model != "自动" else MENU,
                                strategy, "调试 Python")
                self.assertEqual(result["model"], model)
                self.assertIn(strategy, STRATEGIES)

    def test_preferred_is_strict_and_ordered(self):
        names = MENU + ["自定义（临时）", "重名", "重名"]
        original = names[:]
        result = choose(names, "fast", preferred=["重名", "自定义（临时）", MENU[1]])
        self.assertEqual(result["model"], "自定义（临时）")
        self.assertEqual(names, original)
        for preferred in ([], ["Kimi"], ["重名"], ["自动 "], ["kimi k3.1 pro"], "自动", [None]):
            with self.subTest(preferred=preferred):
                result = choose(names, preferred=preferred)
                self.assertFalse(result["ok"])
                self.assertIsNone(result["model"])
                self.assertTrue(result["error"])

    def test_ambiguous_or_unknown_menu(self):
        for models in ([], ["自动", "自动"], ["未知名称"], ["X Pro 高"], ["X Pro 自动"], ["X Pro\n价格"],
                       [None, {}], "自动"):
            with self.subTest(models=models):
                self.assertFalse(choose(models)["ok"])
        self.assertEqual(choose(["自动", "自动", MENU[1]])["model"], MENU[1])
        self.assertFalse(choose(MENU, strategy="other")["ok"])

    def test_work_model_with_automatic_reasoning(self):
        db = cc.DoubaoCDP()
        db.current_model = Mock(side_effect=["自动", MENU[2] + " 自动", MENU[2] + " 自动"])
        db._open_model_menu = Mock(return_value=MENU)
        db._click_rect = Mock(return_value=True)
        with patch.object(cc, "time", Clock()):
            result = db.select_model(MENU[2], exact=True)
            self.assertEqual(result, dict(model=MENU[2], changed=True, before="自动"))
            self.assertFalse(db.select_model(MENU[2], exact=True)["changed"])
        db._click_rect.assert_called_once()

    def test_stable_version_then_menu_order_preserving_full_names(self):
        names = ["A Pro 限时", "B Pro", "C Pro"]
        self.assertEqual(choose(names, "reasoning")["model"], "B Pro")
        self.assertEqual(choose(names[:1], "reasoning")["model"], names[0])
        self.assertEqual(choose(names, preferred=names)["model"], names[0])


@unittest.skipUnless(shutil.which("node"), "optional JavaScript runtime")
class ModelMenuTests(unittest.TestCase):
    """Run the actual list and final click probes against synthetic menu rows."""

    def setUp(self):
        clock = patch.object(cc, "time", Clock())
        clock.start()
        self.addCleanup(clock.stop)
        self.db = cc.DoubaoCDP()
        self.db.ws = object()
        self.db._call = Mock()
        self.db.current_model = Mock(return_value="快速")
        self.db.ev = self.evaluate

    def evaluate(self, expr, **kwargs):
        if expr == self.db._MODEL_POINT:
            return '{"x":1,"y":2}'
        if expr == self.db._MODEL_OVERLAY:
            return ""
        fixture = r"""
        const rows = __LABELS__.map((innerText, index) => ({
          innerText, getClientRects: () => [1], getAttribute: () => null,
          scrollIntoView() {}, contains(node) { return node === this; },
          getBoundingClientRect: () => ({x:index * 40, y:0, width:40, height:20})
        }));
        const document = {
          querySelectorAll: () => rows,
          elementFromPoint: x => rows[Math.floor(x / 40)]
        };
        """
        program = fixture.replace("__LABELS__", json.dumps(next(self.menus)))
        program += "console.log(JSON.stringify(" + expr + "));"
        out = subprocess.run([shutil.which("node"), "-"], input=program, encoding="utf-8",
                             capture_output=True, timeout=10, check=True)
        return json.loads(out.stdout)

    def test_menu_preserves_model_names_prices_and_duplicates(self):
        self.menus = iter([["快速", "专家\n即将升级到工作模式", "入口\n切换至 工作模式",
                            "专家", "Kimi K3.1 Pro\n工作模式价格 2 元", "快速", "推理强度"]])
        self.assertEqual(self.db.list_models(), ["快速", "专家", "Kimi K3.1 Pro", "快速"])

    def test_changed_or_duplicated_target_never_gets_a_click(self):
        for changed in (["专家\n即将升级到工作模式"], ["专家\n转入工作模式"], ["专家", "专家"]):
            with self.subTest(changed=changed), self.assertRaisesRegex(cc.CDPError, "未点击"):
                self.menus = iter([["快速", "专家"], changed])
                self.db._call.reset_mock()
                self.db.select_model("专家", exact=True)
            self.assertEqual([c.args[1]["type"] for c in self.db._call.call_args_list],
                             ["mouseMoved", "mousePressed", "mouseReleased", "keyDown", "keyUp"])

    def test_legacy_expert_still_selectable(self):
        self.menus = iter([["快速", "专家"]] * 2)
        self.db.current_model.side_effect = ["快速", "专家"]
        self.assertTrue(self.db.select_model("专家", exact=True)["changed"])
        self.assertEqual([c.args[1]["x"] for c in self.db._call.call_args_list
                          if c.args[1]["type"] == "mousePressed"], [1, 60])

    def test_already_open_menu_is_reused_then_closed_only_if_escape_failed(self):
        for remains_open in (True, False):
            with self.subTest(remains_open=remains_open):
                self.db._call.reset_mock()
                point = '{"x":31,"y":42}'
                self.db.ev = Mock(side_effect=["", point, ["快速"], point if remains_open else ""])
                self.assertEqual(self.db.list_models(), ["快速"])
                events = [c.args[1] for c in self.db._call.call_args_list]
                self.assertEqual([e["type"] for e in events], ["keyDown", "keyUp"] +
                                 (["mouseMoved", "mousePressed", "mouseReleased"] if remains_open else []))
                self.assertEqual([(e["x"], e["y"]) for e in events[2:]], [(31, 42)] * len(events[2:]))

    def test_only_owned_modal_model_menu_can_be_dismissed(self):
        fixture = r"""
        const probe = () => __PROBE__;
        function run(state) {
          const trigger = {id:'button', getAttribute: () => state === 'wrong-controls' ? 'other' : 'menu'};
          const rect = {x:10, y:20, width:42, height:44};
          const node = {getBoundingClientRect: () => rect};
          const hidden = {getBoundingClientRect: () => ({...rect, width:0})};
          const chip = {...node, closest: () => state === 'collapsed' ? null : trigger};
          const menu = {...node, getAttribute: () => state === 'wrong-label' ? 'unrelated' : 'button'};
          const root = {};
          global.getComputedStyle = () => ({visibility:'visible', opacity:'1'});
          global.document = {
            documentElement: root, body: {style:{pointerEvents:state === 'ordinary' ? 'auto' : 'none'}},
            getElementById: id => id === 'menu' ? menu : null,
            querySelectorAll: s => {
              if (s.includes('dialog')) return state === 'dialog' ? [node] : [];
              if (s.includes('chat_input_action_model')) return state === 'no-chip' ? [] : [chip];
              if (s.includes('menu')) return state === 'no-menu' ? [] : [menu, state === 'multiple' ? node : hidden];
              throw Error('Unexpected selector');
            },
            elementFromPoint: () => state === 'other-hit' ? node : state === 'miss' ? null : root
          };
          return probe();
        }
        console.log(JSON.stringify(['owned','ordinary','dialog','wrong-controls','wrong-label',
                                    'collapsed','no-chip','no-menu','multiple','other-hit','miss'].map(run)));
        """
        out = subprocess.run([shutil.which("node"), "-"], input=fixture.replace("__PROBE__", self.db._MODEL_OVERLAY),
                             encoding="utf-8", capture_output=True, timeout=10, check=True)
        points = json.loads(out.stdout)
        self.assertEqual(json.loads(points[0]), {"x": 31, "y": 42})
        self.assertEqual(points[1:], [""] * 10)
        self.db.ev = Mock(side_effect=points[1:])
        for _ in points[1:]:
            self.assertFalse(self.db._dismiss_model_overlay())
        self.db._call.assert_not_called()


class RoutingIntegrationTests(unittest.TestCase):
    """Use the real MCP dispatcher, job replay, menu selection and turn tracking."""

    def setUp(self):
        store = sqlite3.connect(":memory:")
        self.addCleanup(store.close)
        store.row_factory = sqlite3.Row
        store.execute("CREATE TABLE turns (port INTEGER, cid TEXT, updated REAL, context TEXT, "
                      "PRIMARY KEY(port,cid))")
        db = self.db = Page()
        db._open_model_menu = Mock(return_value=MENU)
        db._close_model_menu = Mock()
        db._click_rect = Mock(return_value=True)
        db.current_model = Mock(side_effect=["自动", MENU[1] + " 极高"])
        db.on_send = lambda: db.rows.extend([user("q", "调试 Python"), assistant("a", "完成")])
        self.args = dict(question="调试 Python", conversation_id=db.page,
                         request_id="routing-test", strategy="auto")
        for guard in (
            patch.object(cc, "time", Clock()),
            patch.object(srv, "client", return_value=nullcontext(db)),
            patch.object(srv, "_window", return_value=nullcontext()),
            patch.object(srv.rich, "collect_rich", return_value={}),
            patch.object(runtime, "database", return_value=store),
            patch.object(jobs, "database", return_value=store),
        ):
            guard.start()
            self.addCleanup(guard.stop)

    def test_preview_does_not_select_or_send(self):
        result = srv._invoke("doubao_route", {"question": self.args["question"]})
        self.assertEqual(result["model"], MENU[1])
        self.db.current_model.assert_not_called()
        self.db._click_rect.assert_not_called()
        self.assertFalse(self.db.sent)

    def test_changed_menu_cannot_fall_back_to_prefix(self):
        self.db._open_model_menu.side_effect = [MENU, [MENU[0]]]
        result = srv._invoke("doubao_ask", self.args)
        self.assertEqual(result["status"], "failed")
        self.assertIn("不存在或不唯一", result["error"])
        self.assertEqual(self.db._open_model_menu.call_count, 2)
        self.db._click_rect.assert_not_called()
        self.assertEqual(srv._invoke("doubao_ask", self.args), result)
        self.assertFalse(self.db.sent)

    def test_missing_second_reviewer_stops_before_selecting_the_first(self):
        for menu in (["快速"], ["快速", "专家", "专家"]):
            self.db._open_model_menu.return_value = menu
            with self.assertRaisesRegex(cc.CDPError, "无法唯一匹配模型「专家」"):
                self.db.ask("测试", conversation_id=self.db.page, preferred=["快速"],
                            verify_models=["快速", "专家"])
        self.db.current_model.assert_not_called()
        self.db._click_rect.assert_not_called()
        self.assertFalse(self.db.sent)

    def test_switch_not_confirmed_never_sends(self):
        self.db.current_model.side_effect = ["自动", MENU[0]]
        result = srv._invoke("doubao_ask", self.args)
        self.assertEqual(result["status"], "failed")
        self.assertIn("没生效", result["error"])
        self.db._click_rect.assert_called_once()
        self.assertFalse(self.db.sent)

    def test_subscription_prompt_is_not_a_model_switch(self):
        self.db.current_model.side_effect = ["自动", "自动"]
        default = self.db.ev
        self.db.ev = lambda js, **kw: ("subscription" if "/member/subscription" in js else default(js, **kw))
        result = srv._invoke("doubao_ask", self.args)
        self.assertEqual(result["status"], "failed")
        self.assertIn("订阅", result["error"])
        self.assertFalse(self.db.sent)

    def test_explicit_model_conflicts_before_menu(self):
        for options in (dict(strategy="auto"), dict(preferred=[MENU[1]])):
            args = dict(question="测试", model=MENU[1], **options)
            with self.assertRaisesRegex(ValueError, "不能同时指定"):
                srv._validate_args("doubao_ask", args)
            with self.assertRaisesRegex(cc.CDPError, "不能同时指定"):
                self.db.ask(**args)
        self.db._open_model_menu.assert_not_called()
        self.assertFalse(self.db.sent)

    def test_receipt_and_replay_preserve_original_decision(self):
        srv._validate_args("doubao_ask", self.args)
        result = srv._invoke("doubao_ask", self.args)
        self.assertEqual(result["status"], "done", result)
        self.assertEqual(result["model"], MENU[1])
        self.assertEqual(result["routing"], choose(MENU, question=self.args["question"]))
        self.assertNotIn(self.args["question"], str(result))
        self.db._open_model_menu.reset_mock()
        self.db._open_model_menu.return_value = ["自动"]
        self.assertEqual(srv._invoke("doubao_ask", self.args), result)
        with self.assertRaisesRegex(ValueError, "request_id"):
            srv._invoke("doubao_ask", dict(self.args, strategy="fast"))
        self.db._open_model_menu.assert_not_called()
        self.db._click_rect.assert_called_once()
        self.assertEqual(self.db.sent, [self.args["question"]])

    def test_preferred_only_cannot_fall_back_to_auto(self):
        args = dict(self.args, preferred=["Kimi"])
        del args["strategy"]
        srv._validate_args("doubao_ask", args)
        result = srv._invoke("doubao_ask", args)
        self.assertEqual(result["status"], "failed")
        self.assertIn("偏好名单", result["error"])
        self.db._click_rect.assert_not_called()
        self.assertFalse(self.db.sent)

    def test_no_route_requested_uses_client_default(self):
        args = self.args.copy()
        del args["strategy"]
        result = srv._invoke("doubao_ask", args)
        self.assertEqual(result["status"], "done", result)
        self.assertNotIn("routing", result)
        self.db._open_model_menu.assert_not_called()
        self.db._click_rect.assert_not_called()
        self.assertEqual(self.db.sent, [args["question"]])


if __name__ == "__main__":
    unittest.main()
