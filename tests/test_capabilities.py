"""Composer-only capability selection on synthetic controls. No real client."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import capabilities as caps
from doubao_client_mcp.cdp_client import CDPError, CancelledError, DoubaoCDP


def item(name, x, checked=None, disabled=False):
    return dict(name=name, text=name, x=x, y=10, checked=checked, disabled=disabled, clickable=True)


class Fake:
    def __init__(self):
        self.url = "https://fixture.invalid/chat"
        self.rows = []
        self.controls = dict(skill=[item("技能", 1)], workbench=[], model=[item("模型", 2)],
                             web_search=[item("联网搜索", 3, False)], reasoning=[])
        self.selected = dict(skill=[], workbench=[])
        self.clicks = []
        self.confirm = True
        self.dialog = False
        self.level = "高"
        self.entries = [item("写作", 10), item("写作增强", 11), item("安装", 12),
                        item("不可用", 13, disabled=True)]

    def ev(self, expr, **kwargs):
        if not kwargs["read_only"]:
            raise AssertionError("unexpected script action")
        return dict(url=self.url, controls=self.controls, selected=self.selected, blank=False,
                    rows=self.rows, options={"skill": [], "workbench": []}, dialog=self.dialog)

    def _call(self, name, params, **kwargs):
        if name == "Input.dispatchKeyEvent" and params["key"] == "Escape":
            self.rows = []
        elif name == "Input.dispatchMouseEvent" and params["type"] == "mouseMoved":
            self.rows.extend([item("高", 21), item("最高", 22)])
        else:
            raise AssertionError("unexpected input event")

    def _click_at(self, x, y):
        self.clicks.append(x)
        if x == 1:
            self.rows = list(self.entries)
        elif x == 2:
            self.rows = [item("模型", 19), item("推理强度 " + self.level, 20)]
        elif x == 3:
            switch = self.controls["web_search"][0]
            if self.confirm:
                switch["checked"] = not switch["checked"]
        elif x in (10, 11):
            if self.confirm:
                self.selected["skill"] = ["写作" if x == 10 else "写作增强"]
            self.rows = []
        elif x in (21, 22):
            if self.confirm:
                self.level = "高" if x == 21 else "最高"
            self.rows = []
        else:
            raise AssertionError("unexpected action")


class Offline(unittest.TestCase):
    def setUp(self):
        pause = patch.object(caps.time, "sleep", lambda t: None)
        pause.start()
        self.addCleanup(pause.stop)
        self.db = Fake()

    def test_list_only_actionable_items(self):
        result = caps.list_capabilities(self.db)
        self.assertEqual(result["skill"]["available"], ["写作", "写作增强"])
        self.assertFalse(result["workbench"]["supported"])
        self.assertEqual(result["reasoning"]["available"], ["高", "最高"])
        self.assertEqual(result["reasoning"]["selected"], "高")
        self.assertFalse(result["web_search"]["selected"])
        self.assertFalse(self.db.rows)
        self.assertEqual(self.db.clicks, [1, 2])

    def test_exact_choice_and_verify(self):
        settings = caps.select_capabilities(self.db, skill="写作增强", reasoning="max", web_search=True)
        self.assertEqual(settings, dict(skill="写作增强", reasoning="最高", web_search=True))
        self.assertNotIn(10, self.db.clicks)
        self.assertEqual(self.db.clicks.count(11), 1)
        self.assertEqual(self.db.clicks.count(3), 1)
        caps.verify_capabilities(self.db, **settings)
        self.assertEqual(self.db.clicks.count(11), 1)
        self.assertEqual(self.db.clicks.count(3), 1)

    def test_rejected_options(self):
        for skill in ("写", "安装", "不可用"):
            with self.assertRaisesRegex(CDPError, "可选项"):
                caps.select_capabilities(self.db, skill=skill)
        self.assertEqual(set(self.db.clicks), {1})
        self.db.entries.append(item("写作", 99))
        with self.assertRaises(CDPError):
            caps.select_capabilities(self.db, skill="写作")

    def test_unknown_switch_not_toggled(self):
        self.db.controls["web_search"][0]["checked"] = None
        for value in ("false", False, True):
            with self.assertRaises(CDPError):
                caps.select_capabilities(self.db, web_search=value)
        self.assertEqual(self.db.clicks, [])

    def test_change_requires_readback(self):
        self.db.confirm = False
        for request in [dict(reasoning="最高"), dict(skill="写作增强"), dict(web_search=True)]:
            with self.assertRaises(CDPError):
                caps.select_capabilities(self.db, **request)
        self.assertEqual(self.db.clicks.count(11), 1)
        self.assertEqual(self.db.clicks.count(3), 1)

    def test_cancel_and_dialog(self):
        with self.assertRaises(CancelledError):
            caps.select_capabilities(self.db, skill="写作", cancel_check=lambda: True)
        self.db.dialog = True
        with self.assertRaises(CDPError):
            caps.select_capabilities(self.db, web_search=True)
        self.assertEqual(self.db.clicks, [])

    def test_workbench_requires_new_blank_page(self):
        self.db.controls["library"] = [item("工作台", 50)]
        for url in ("https://fixture.invalid/chat/convA", "https://fixture.invalid/chat"):
            self.db.url = url
            with self.assertRaisesRegex(CDPError, "空白新建"):
                caps.select_capabilities(self.db, workbench="写作工作台")
        self.assertFalse(self.db.clicks)
        self.db.selected["workbench"] = ["写作工作台"]
        self.assertEqual(caps.verify_capabilities(self.db, workbench="写作工作台"),
                         {"workbench": "写作工作台"})
        with self.assertRaisesRegex(CDPError, "已有其他工作台"):
            caps.select_capabilities(self.db, workbench="其他工作台")
        self.assertFalse(self.db.clicks)

    def test_different_skill_ids_are_ambiguous(self):
        self.db.entries = [dict(item("写作", 10), itemId="one", heading="常用"),
                           dict(item("写作", 11), itemId="two", heading="技能")]
        with self.assertRaisesRegex(CDPError, "唯一"):
            caps.select_capabilities(self.db, skill="写作")
        self.assertEqual(self.db.clicks, [1])

    def test_page_switch(self):
        self.db._click_at = lambda x,y: setattr(self.db, "url", "https://fixture.invalid/chat/other")
        with self.assertRaisesRegex(CDPError, "页面已切换"):
            caps.select_capabilities(self.db, web_search=True)


HTML = """
<!doctype html><meta charset="utf-8">
<div data-testid="message_content"><button id="fake">联网搜索</button></div>
<div data-testid="chat_input">
  <button data-testid="chat_input_action_model" id="model" onclick="models.hidden=false">模型 高</button>
  <button data-testid="general-agent-skill-button" onclick="panel.hidden=!panel.hidden">技能</button>
  <div data-testid="chat_input_input"><div class="tiptap" contenteditable="true" id="editor"></div></div>
  <div data-testid="skill-panel-v2" role="region" id="panel" hidden style="overflow:auto;height:160px">
    <section data-skill-panel-group-id="common">
      <h3>常用 (1)</h3>
      <button data-skill-panel-action="item" data-skill-panel-item-id="docs" onclick="useSkill()">云文档</button>
    </section>
    <section data-skill-panel-group-id="other">
      <h3>快捷功能 (1)</h3><button data-skill-panel-action="item" id="feedback">反馈</button>
    </section>
    <section data-skill-panel-group-id="all">
      <h3>技能 (2)</h3>
      <button data-skill-panel-action="item" data-skill-panel-item-id="docs" onclick="useSkill()">云文档<br>从文档创建摘要</button>
      <button data-skill-panel-action="item">Word</button><button>安装</button>
    </section>
  </div>
  <button data-testid="sidebar_workbench_nav_button" onclick="showBenches()">工作台</button>
  <span data-testid="current-workbench-chip" id="selected"></span>
  <button aria-pressed="false" id="search"
    onclick="this.setAttribute('aria-pressed', this.getAttribute('aria-pressed') !== 'true')">联网搜索</button>
  <button id="send">发送</button>
</div>
<div id="models" role="menu" hidden>
  <div role="menuitem">模型 A</div>
  <div role="menuitem" id="trigger" onmouseenter="levels.hidden=false">推理强度 高</div>
  <div id="levels" hidden>
    <div role="menuitemradio" aria-checked="true">高</div>
    <div role="menuitem">极高</div>
    <div role="menuitemradio" aria-checked="false"
      onclick="model.textContent='模型 最高'; trigger.textContent='推理强度 最高'; closeMenus()">最高</div>
  </div>
</div>
<div id="benches" role="listbox" hidden>
  <article data-workbench-card-key="writer">写作工作台<br>
    <button onclick="selectBench()">使用</button></article>
  <article data-workbench-card-key="installer">新手工作台<br>
    <button id="install">安装</button></article>
</div>
<script>
window.unexpected = [];
function showBenches() {
  history.pushState(null,'','/chat/workbench');
  benches.hidden = false;
}
function selectBench() {
  selected.textContent = '写作工作台';
  history.pushState(null,'','/chat');
  closeMenus();
}
function useSkill() {
  panel.hidden = true;
  editor.innerHTML = '<span class="node-mention" contenteditable="false"><button class="mention">云文档</button></span>';
}
for (const id of ['send','install','fake','feedback'])
  document.getElementById(id).onclick = () => unexpected.push(id);
function closeMenus() { levels.hidden = models.hidden = benches.hidden = true; }
document.onkeydown = e => { if (e.key === 'Escape') closeMenus(); };
</script>
"""


@unittest.skipUnless(os.getenv("DOUBAO_SYNTHETIC_BROWSER") == "1", "optional synthetic browser")
class Browser(unittest.TestCase):
    def test_composer(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            options = dict(headless=True, args=["--disable-background-networking",
                                               "--host-resolver-rules=MAP * ~NOTFOUND"])
            if not Path(pw.chromium.executable_path).is_file():
                options["channel"] = "msedge"
            browser = pw.chromium.launch(**options)
            try:
                ctx = browser.new_context(offline=True, service_workers="block")
                ctx.route("**/*", lambda r: r.abort())
                page = ctx.new_page()
                ctx.route("https://fixture.invalid/**", lambda r: r.fulfill(body=HTML, content_type="text/html"))
                page.goto("https://fixture.invalid/chat")
                class Fixture:
                    def ev(self, js, **kwargs):
                        return page.evaluate(js)

                    def current_mode(self):
                        return "work"

                    def _click_at(self, x, y):
                        page.mouse.click(x, y)

                    def _call(self, name, params, **kwargs):
                        if name == "Page.navigate":
                            page.goto(params["url"])
                        elif name == "Input.dispatchMouseEvent" and params["type"] == "mouseMoved":
                            page.mouse.move(params["x"], params["y"])
                        elif name == "Input.dispatchKeyEvent" and params["key"] == "Escape":
                            if params["type"] == "keyDown":
                                page.keyboard.press("Escape")
                        else:
                            raise AssertionError(name)
                db = Fixture()
                info = caps.list_capabilities(db)
                self.assertEqual(info["workbench"]["available"], ["写作工作台"])
                self.assertEqual(info["reasoning"]["available"], ["高", "极高", "最高"])
                self.assertEqual(info["skill"]["available"], ["云文档", "Word"])
                self.assertTrue(page.locator('#panel').is_hidden())
                self.assertEqual(caps.select_capabilities(db, workbench="写作工作台"),
                                 {"workbench": "写作工作台"})
                with self.assertRaises(CDPError):
                    caps.select_capabilities(db, workbench="新手工作台")
                self.assertEqual(caps.select_capabilities(db, skill="云文档"), {"skill": "云文档"})
                result = caps.select_capabilities(db, workbench="写作工作台",
                                                  reasoning="最高", web_search=True)
                self.assertEqual(result, dict(workbench="写作工作台", reasoning="最高", web_search=True))
                self.assertEqual(page.evaluate("unexpected"), [])
                page.set_content("""<meta charset="utf-8">
                    <button data-testid="skill_bar_button_write"
                            onclick="active.hidden=false">帮我写作</button>
                    <button data-testid="skill_bar_button_other"
                            style="position:absolute; left:200vw;">不可见</button>
                    <div data-testid="skill_input_exit_button" id="active" hidden>
                      <button data-testid="skill_input_exit_button">帮我写作</button>
                    </div>""")
                self.assertEqual(caps.list_capabilities(db)["skill"]["available"], ["帮我写作"])
                self.assertEqual(caps.select_capabilities(db, skill="帮我写作"), {"skill": "帮我写作"})
                self.check_environments(page)
            finally:
                browser.close()

    def check_environments(self, page):
        # Exercise the same control detector during selection and in the
        # atomic send check. Neither the page nor the fixture can reach a client.
        page.goto("https://fixture.invalid/chat")
        page.set_content("""
          <button aria-haspopup=menu>云端运行</button>
          <div data-testid=chat_input>
            <div data-testid=config-action-toolbar>
              <button aria-haspopup=menu>项目</button>
              <button id=run aria-haspopup=menu aria-controls=options aria-expanded=false
               onclick="options.hidden=false; this.setAttribute('aria-expanded','true')">本地运行</button>
            </div>
            <div data-testid=chat_input_input contenteditable=true>测试</div>
            <button data-testid=chat_input_send_button onclick="window.sent=true">发送</button>
          </div>
          <div role=menuitem>云端运行</div>
          <div id=options role=menu hidden>
            <div role=menuitem>云端运行示例</div>
            <div role=menuitem onclick="run.textContent='云端运行'; options.hidden=true;
              run.setAttribute('aria-expanded','false')">在云端运行<br>说明</div>
          </div>""")
        db = DoubaoCDP()
        db.ws = object()
        db.ev = lambda expr, **kw: page.evaluate(expr)

        def dispatch(name, event, **kw):
            self.assertEqual(name, "Input.dispatchMouseEvent")
            if event["type"] == "mouseReleased":
                page.mouse.click(event["x"], event["y"])

        db._call = dispatch
        self.assertEqual(db.current_env(), "本地电脑")
        self.assertTrue(db.set_env("cloud")["changed"])
        self.assertEqual(db.current_env(), "云电脑")
        self.assertFalse(db.set_env("云端运行")["changed"])
        page.focus("[contenteditable=true]")
        send = db._SEND_JS.replace("__ARGS__", json.dumps(dict(
            question="测试", cid="", skill="", model="", env="云电脑", files=[])))
        page.evaluate("run.textContent='本地运行'")
        self.assertEqual(page.evaluate(send), "settings_changed")
        self.assertFalse(page.evaluate("!!window.sent"))
        page.evaluate("run.textContent='云端运行'")
        self.assertEqual(page.evaluate(send), "clicked")
        self.assertTrue(page.evaluate("!!window.sent"))
        page.evaluate("run.insertAdjacentHTML('afterend','<button aria-haspopup=menu>本地运行</button>')")
        self.assertEqual(db.current_env(), "")
        page.set_content('<button data-testid="chat_input_action_mode">云电脑</button>')
        self.assertEqual(db.current_env(), "云电脑")


if __name__ == "__main__":
    unittest.main()
