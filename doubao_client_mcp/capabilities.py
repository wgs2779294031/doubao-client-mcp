"""Discover and verify composer controls. No installation, authorization or send actions."""
import json
import re
import time

from .cdp_client import CancelledError, CDPError


_LABELS = {"workbench": "工作台", "skill": "技能", "reasoning": "推理强度", "web_search": "联网搜索"}
_LEVELS = {"low": "低", "medium": "中", "high": "高", "xhigh": "极高", "max": "最高"}
_LEVEL_RE = re.compile(r"^(?:推理强度|思考强度)\s*[:：]?\s*(最高|极高|高|中|低)?$")
_MODEL_LEVEL = re.compile(r"\s(最高|极高|高|中|低)$")
_FORBIDDEN = re.compile(r"^(?:安装|添加|授权|开通|订阅|购买|升级|删除|管理|卸载|创建|新建|申请|登录|启用权限|发送)")


def _requested(workbench, skill, reasoning, web_search):
    requested = {}
    for key, value in (("workbench", workbench), ("skill", skill), ("reasoning", reasoning)):
        if value is None or value == "":
            continue
        if not isinstance(value, str) or not value.strip():
            raise CDPError(f"{_LABELS[key]}需要完整名称")
        value = value.strip()
        if key == "reasoning":
            value = _LEVELS.get(value.lower(), value)
        requested[key] = value
    if web_search is not None:
        if type(web_search) is not bool:
            raise CDPError("web_search 必须是布尔值")
        requested["web_search"] = web_search
    return requested


def _matches(entries, want):
    return [e for e in entries if e["name"] == want and not e.get("disabled")]


def _result(selected=None, available=(), reason=""):
    values = list(dict.fromkeys(available))
    return dict(selected=selected, available=values, supported=bool(values),
                reason=reason or ("" if values else "当前界面没有可确认的选项"))


def _unavailable(key, want, result):
    reason = result.get("reason") or "未找到唯一、可用的目标选项"
    options = "、".join(str(x) for x in result["available"]) or "无"
    raise CDPError(f"{_LABELS[key]}「{want}」未确认。{reason}。当前可选项为 {options}")


# Capture only composer controls and visible menu rows. Never scan conversation
# text, click a library card by a substring, or treat store availability as activation.
_VIEW = r"""
(() => {
  const all = (selector, parent=document) => [...parent.querySelectorAll(selector)];
  const visible = el => {
    if (!el || !el.getClientRects().length || el.closest('[hidden], [aria-hidden="true"]')) return false;
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return !!(r.width && r.height && s.visibility === 'visible' && s.opacity !== '0');
  };
  const short = s => (s || '').trim().split(/\n/)[0].trim();
  const label = el => short(el.getAttribute('data-name') || el.innerText ||
                            el.getAttribute('aria-label') || el.title);
  const checked = el => {
    const node = el.querySelector('[role="switch"], input[type="checkbox"], input[type="radio"]') || el;
    for (const key of ['aria-checked','aria-selected','aria-pressed','data-state']) {
      const value = node.getAttribute(key);
      if (['true','checked','on','selected'].includes(value)) return true;
      if (['false','unchecked','off','unselected'].includes(value)) return false;
    }
    return typeof node.checked === 'boolean' ? node.checked : null;
  };
  const info = el => {
    const rect = el.getBoundingClientRect();
    const x = Math.round(rect.x + rect.width / 2), y = Math.round(rect.y + rect.height / 2);
    const hit = document.elementFromPoint(x, y);
    return {name:label(el), tid:el.getAttribute('data-testid') || '',
            checkMark:!!el.querySelector('svg'), text:(el.innerText || '').replace(/\s+/g,' ').trim(),
            disabled:!!el.closest('[disabled], [aria-disabled="true"], [data-disabled]'),
            checked:checked(el), clickable:!!hit && el.contains(hit), x,y};
  };
  const composer = document.querySelector('[data-testid="chat_input"]');
  const controls = {}, selected = {}, options = {};
  const triggers = {
    model:'[data-testid="chat_input_action_model"]',
    skill:'[data-testid="general-agent-skill-button"], [data-testid="chat_input_action_skill"], [data-testid="chat_input_action_skills"]',
    workbench:'[data-testid="chat_input_action_workbench"]',
    library:'[data-testid="sidebar_workbench_nav_button"]',
    reasoning:'[data-testid="chat_input_action_reasoning"]',
    web_search:'[data-testid="chat_input_action_search"], [data-testid="chat_input_action_web_search"]'
  };
  for (const [key, selector] of Object.entries(triggers)) {
    let buttons = all(selector).filter(visible);
    if (composer && !buttons.length && key === 'web_search')
      buttons = all('button,[role="switch"],[role="button"]', composer)
        .filter(e => visible(e) && ['联网搜索','联网','联网检索'].includes(label(e)));
    controls[key] = buttons.map(info);
    if (key === 'skill' && !controls[key].length) {
      controls[key] = all('[data-testid="skill_bar_button_more"]').filter(visible)
        .map(info).filter(i => i.clickable);
    }
  }
  for (const key of ['skill','workbench']) {
    selected[key] = all('[data-testid="chat_input_selected_' + key + '"], ' +
                        '[data-testid="chat_input_' + key + '_tag"]')
                    .filter(visible).map(label);
    options[key] = all('[data-testid="chat_input_' + key + '_option"]')
                   .filter(visible).map(info);
  }
  selected.skill.push(...all('[data-testid="chat_input_input"] .tiptap .node-mention[contenteditable="false"] button.mention')
                           .filter(visible).map(label));
  selected.skill.push(...all('[data-testid="skill_input_exit_button"]').filter(visible).map(label));
  selected.skill = [...new Set(selected.skill.filter(Boolean))];
  selected.workbench.push(...all('[data-testid="current-workbench-chip"]').filter(visible).map(label));
  selected.workbench = [...new Set(selected.workbench.filter(Boolean))];
  const editor = document.querySelector('[data-testid="chat_input_input"] .tiptap') ||
                 document.querySelector('[data-testid="chat_input_input"]');
  const blank = !!editor && !editor.innerText.trim() && !editor.querySelector('.node-mention') &&
                !selected.skill.length && !document.querySelector('[data-testid="chat_input"] [data-file-name]');
  const panel = all('[data-testid="skill-panel-v2"][role="region"]').find(visible);
  if (panel) {
    for (const group of all('section[data-skill-panel-group-id]', panel)) {
      const heading = short(group.querySelector('h3')?.innerText);
      const id = group.getAttribute('data-skill-panel-group-id');
      const quick = /快捷功能|快捷操作|快速功能|反馈|用量/.test(heading)
                    || /^quick[-_]?actions?$/i.test(id);
      for (const button of all('button[data-skill-panel-action="item"]', group).filter(visible)) {
        if (quick && !/^(图片生成|视频生成|帮我写作|PPT 生成|AI 表格)$/.test(label(button))) continue;
        if (!label(button) || /^(用量|反馈|更多|查看全部|收起|展开|管理技能)$/.test(label(button)))
          continue;
        const itemId = button.getAttribute('data-skill-panel-item-id') ||
                       button.getAttribute('data-suggestion-key') || '';
        options.skill.push({...info(button), group:id, heading, itemId});
      }
    }
  } else {
    options.skill.push(...all('[data-testid^="skill_bar_button_"]')
      .filter(e => visible(e) && !e.parentElement?.closest('[data-testid^="skill_bar_button_"]'))
      .map(info).filter(i => i.clickable && i.tid !== 'skill_bar_button_more' && i.name !== '更多'));
  }
  const rows = all('[role="option"],[role="menuitem"],[role="menuitemradio"],[role="menuitemcheckbox"]')
               .filter(visible).map(info);
  return {controls, selected, options, rows, blank, panel:!!panel, url:location.href,
          dialog:all('[role="dialog"],[role="alertdialog"]').some(visible)};
})()
"""


_WORKBENCH = r"""
(([key, name]) => {
  if (!/^\/chat\/workbench\/?$/.test(location.pathname)) return {page:false};
  const cards = [...document.querySelectorAll('article[data-workbench-card-key]')];
  const items = [];
  for (const card of cards) {
    if (!card.getClientRects().length || card.closest('[hidden], [aria-hidden="true"]')) continue;
    const title = card.innerText.trim().split(/\n/)[0].trim();
    const use = [...card.querySelectorAll('button')].filter(b =>
      b.innerText.trim() === '使用' && !b.disabled && b.getAttribute('aria-disabled') !== 'true');
    if (!title || use.length !== 1) continue;
    items.push({key:card.getAttribute('data-workbench-card-key'), name:title, action:use[0]});
  }
  if (key) {
    const hits = items.filter(i => i.key === key && i.name === name);
    if (hits.length !== 1 || document.querySelector('[role="alertdialog"],[role="dialog"]'))
        return {page:true, clicked:false};
    hits[0].action.click();
    return {page:true, clicked:true};
  }
  return {page:true, cards:items.map(({key,name}) => ({key,name}))};
})(__ARGS__)
"""


class _Composer:
    def __init__(self, db, cancel_check):
        self.db = db
        self.cancel_check = cancel_check
        self.url = None
        self.opened = False

    def check(self):
        if self.cancel_check and self.cancel_check():
            raise CancelledError("已取消能力选择")

    def view(self):
        self.check()
        data = self.db.ev(_VIEW, timeout=6000, read_only=True)
        if not isinstance(data, dict) or not data.get("url"):
            raise CDPError("无法读取输入区的能力选项")
        url = data["url"].split("?")[0].split("#")[0].rstrip("/")
        if self.url is None:
            self.url = url
        elif url != self.url:
            raise CDPError("选择期间页面已切换，无法确认当前能力")
        if data["dialog"]:
            raise CDPError("当前存在弹窗，请先在客户端处理")
        return data

    def click(self, item):
        self.check()
        if not item["clickable"] or item["disabled"]:
            raise CDPError("当前选项已禁用或被遮挡，未点击")
        self.db._click_at(item["x"], item["y"])
        time.sleep(0.16)

    def until(self, ready, seconds=1.6):
        deadline = time.monotonic() + seconds
        while True:
            view = self.view()
            if ready(view) or time.monotonic() >= deadline:
                return view
            time.sleep(0.12)

    def open(self, entry, key):
        self.opened = True
        self.click(entry)
        return self.until(lambda v: v["rows"] or v.get("panel") or v["options"].get(key))

    def close(self):
        if not self.opened:
            return
        self.opened = False
        for _ in range(2):
            view = self.view()
            if view.get("panel"):
                trigger = self.one(view["controls"]["skill"])
                if not trigger or trigger.get("tid") not in ("general-agent-skill-button", "skill_bar_button_more"):
                    raise CDPError("无法确认技能菜单关闭入口")
                self.click(trigger)
                view = self.until(lambda v: not v.get("panel"))
                if view.get("panel"):
                    raise CDPError("技能菜单未收起，请先在客户端关闭")
                return
            if not view["rows"]:
                return
            for event in ("keyDown", "keyUp"):
                self.db._call("Input.dispatchKeyEvent", {
                    "type": event, "windowsVirtualKeyCode": 27,
                    "key": "Escape", "code": "Escape"}, timeout=5000)
            time.sleep(0.16)
        if self.view()["rows"]:
            raise CDPError("能力菜单未关闭，无法确认输入区状态")

    @staticmethod
    def one(items):
        return items[0] if len(items) == 1 and not items[0]["disabled"] else None

    def scroll_skill(self, item):
        args = json.dumps([item["group"], item["name"]])
        moved = self.db.ev(r"""(([group, name]) => {
          const buttons = [...document.querySelectorAll(
            '[data-testid="skill-panel-v2"] section[data-skill-panel-group-id] button[data-skill-panel-action="item"]'
          )].filter(el => el.closest('section[data-skill-panel-group-id]').dataset.skillPanelGroupId === group &&
            el.innerText.trim().split(/\n/)[0].trim() === name && el.getClientRects().length);
          if (buttons.length !== 1) return false;
          buttons[0].scrollIntoView({block:'center', inline:'nearest', behavior:'instant'});
          return true;
        })(""" + args + ")", timeout=6000)
        if not moved:
            return None
        time.sleep(0.12)
        entries = self.view()["options"]["skill"]
        return self.one([e for e in entries if e.get("group") == item["group"] and
                         e["name"] == item["name"] and e.get("itemId") == item.get("itemId")
                         and e["clickable"]])

    def workbench(self, view, want, change):
        active = view["selected"]["workbench"]
        current = active[0] if len(active) == 1 else None
        if active:
            if current == want or (current and not want):
                return _result(current, [current])
            return _result(current, reason="已有其他工作台，请先切至空白新建页")
        if want and not change:
            return _result(reason="输入区没有选中的工作台标记")
        nav = self.one(view["controls"].get("library", []))
        if not nav and not view["controls"]["workbench"]:
            return _result(reason="当前界面没有工作台入口")
        if (not self.url.endswith("/chat") or not view.get("blank")
                or self.db.current_mode() != "work"):
            return _result(reason="切换工作台需要没有草稿的空白新建工作页")
        if not nav:
            return self.names("workbench", view, want, change)

        def cards(key="", name=""):
            self.check()
            script = _WORKBENCH.replace("__ARGS__", json.dumps([key, name]))
            return self.db.ev(script, read_only=not key, timeout=6000)

        def wait_home(expected=None):
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline:
                self.check()
                try:
                    now = self.db.ev(_VIEW, timeout=6000, read_only=True)
                except CancelledError:
                    raise
                except CDPError:
                    # Page.navigate can destroy the previous JS execution context.
                    time.sleep(0.25)
                    continue
                url = now["url"].split("?")[0].split("#")[0].rstrip("/")
                if (url == self.url and now.get("blank") and
                        any(b["clickable"] for b in now["controls"]["model"])):
                    if not expected or now["selected"]["workbench"] == [expected]:
                        return
                if url not in (self.url, self.url + "/workbench") or now.get("dialog"):
                    break
                time.sleep(0.25)
            raise CDPError("工作台切换后未能确认当前新建页和选中标记")

        self.click(nav)
        submitted = False
        try:
            deadline = time.monotonic() + 8
            rows = []
            while time.monotonic() < deadline:
                snapshot = cards()
                fresh = snapshot.get("cards", [])
                if rows and fresh == rows:
                    break
                rows = fresh
                time.sleep(0.35)
            result = _result(available=[r["name"] for r in rows if r["key"]])
            if not change:
                return result
            matches = [r for r in rows if r["name"] == want and r["key"]]
            if len(matches) != 1:
                _unavailable("workbench", want, result)
            # The button navigates back to /chat. Never click again on a lost response.
            submitted = True
            if not cards(matches[0]["key"], want).get("clicked"):
                raise CDPError("工作台卡片已变化，没有点击使用")
            wait_home(want)
            return _result(want, result["available"])
        finally:
            if not submitted and cards().get("page"):
                # Keep the existing renderer (including client settings) when the sidebar can return.
                point = self.db.ev("""(() => {
                  if (!location.pathname.endsWith('/workbench')) return null;
                  const button = document.querySelector('[data-testid=create_office_task_button]');
                  if (!button?.offsetWidth) return null;
                  const r = button.getBoundingClientRect();
                  const x = r.x + r.width / 2, y = r.y + r.height / 2;
                  return button.contains(document.elementFromPoint(x, y)) ? {x,y} : null;
                })()""", read_only=True)
                if point:
                    self.db._click_at(point["x"], point["y"])
                elif cards().get("page"):
                    self.db._call("Page.navigate", {"url": view["url"]}, timeout=10)
                wait_home()

    def names(self, key, view, want, change):
        selected = view["selected"][key]
        current = selected[0] if len(selected) == 1 else None
        if want and current == want:
            return _result(current, [current])
        trigger = self.one(view["controls"][key])
        if not trigger and not view["options"][key]:
            return _result(current, reason="输入区没有可核验的选择入口")
        if want and not change and trigger and trigger.get("tid") == "general-agent-skill-button":
            return _result(current, reason="输入框没有对应的已选技能标签")
        direct = view["options"][key]
        if trigger and trigger.get("tid") == "skill_bar_button_more" and not _matches(direct, want):
            self.opened = True
            self.click(trigger)
            view = self.until(lambda v: v.get("panel") and v["options"][key], 2.5)
            rows = (direct if not change else []) + view["options"][key]
        else:
            if trigger and not direct:
                view = self.open(trigger, key)
            rows = view["options"][key]
        if not rows and trigger and trigger.get("tid") != "general-agent-skill-button":
            rows = view["rows"]
        entries = [e for e in rows if e["name"] and not e["disabled"]
                   and not _FORBIDDEN.search(e["name"])]
        marked = [e["name"] for e in entries if e["checked"] is True]
        current = marked[0] if len(marked) == 1 else current
        result = _result(current, [e["name"] for e in entries])
        if change and current != want:
            matches = _matches(entries, want)
            if len(matches) > 1 and matches[0].get("itemId") and len({e.get("itemId") for e in matches}) == 1:
                # 常用和完整分组可能重复展示同一个已安装技能。
                matches = [next((e for e in matches if e["clickable"]), matches[0])]
            hit = self.one(matches)
            if hit and not hit["clickable"] and "group" in hit:
                hit = self.scroll_skill(hit)
            if not hit:
                _unavailable(key, want, result)
            self.click(hit)
            # A selected skill replaces the mode bar during an animated transition.
            # Wait for its tag without ever replaying the selection.
            self.until(lambda v: want in v["selected"][key], 3.5)
        return result

    @staticmethod
    def levels(view):
        return [e for e in view["rows"] if e["name"] in _LEVELS.values() and not e["disabled"]]

    def reasoning(self, view, want, change):
        direct = self.one(view["controls"]["reasoning"])
        model = self.one(view["controls"]["model"])
        if not direct and not model:
            return _result(reason="输入区没有推理强度或模型菜单")
        chip = _MODEL_LEVEL.search(model["text"]) if model else None
        if want and chip and chip.group(1) == want:
            return _result(want, [want])
        view = self.open(direct or model, "reasoning")
        trigger = direct or self.one([e for e in view["rows"] if _LEVEL_RE.fullmatch(e["text"])])
        current = chip.group(1) if chip else None
        if trigger:
            match = _LEVEL_RE.fullmatch(trigger["text"])
            if not current and match:
                current = match.group(1)
        if want and current == want:
            return _result(current, [current])
        if not direct and trigger and not self.levels(view):
            self.db._call("Input.dispatchMouseEvent", {
                "type": "mouseMoved", "x": trigger["x"], "y": trigger["y"]}, timeout=5000)
            view = self.until(lambda v: any(e["clickable"] for e in self.levels(v)), 1.4)
            if not self.levels(view):
                self.click(trigger)
                view = self.until(self.levels)
        levels = self.levels(view) if trigger else []
        marked = [e["name"] for e in levels if e["checked"] is True]
        if not marked:
            marked = [e["name"] for e in levels if e.get("checkMark")]
        if not current and len(marked) == 1:
            current = marked[0]
        result = _result(current, [e["name"] for e in levels])
        if change and current != want:
            # 菜单展开动画中的首帧位置尚未稳定，点击前按同一名称重新定位。
            time.sleep(0.25)
            levels = self.levels(self.view())
            hit = self.one(_matches(levels, want))
            if not hit:
                _unavailable("reasoning", want, result)
            self.click(hit)
        return result

    def web_search(self, view, want, change):
        switch = self.one(view["controls"]["web_search"])
        if not switch or type(switch["checked"]) is not bool:
            return _result(reason="没有可确认开关状态的联网搜索控件")
        current = switch["checked"]
        if change and current != want:
            self.click(switch)
        return _result(current, [True, False])

    def inspect(self, key, want=None, change=False):
        view = self.view()
        if view["rows"] or view.get("panel"):
            raise CDPError("输入区已有打开的菜单，请先关闭后重试")
        try:
            if key == "workbench":
                return self.workbench(view, want, change)
            if key == "reasoning":
                return self.reasoning(view, want, change)
            if key == "web_search":
                return self.web_search(view, want, change)
            return self.names(key, view, want, change)
        finally:
            self.close()


def list_capabilities(db, cancel_check=None):
    """Inspect the active composer. The library catalog alone is not proof of availability."""
    ui = _Composer(db, cancel_check)
    return {key: ui.inspect(key) for key in _LABELS}


def _verify(ui, requested):
    for key, want in requested.items():
        result = ui.inspect(key, want)
        if result["selected"] != want:
            _unavailable(key, want, result)
    return requested


def select_capabilities(db, workbench="", skill="", reasoning="", web_search=None, cancel_check=None):
    """Apply requested settings once, then re-read every requested selection."""
    requested = _requested(workbench, skill, reasoning, web_search)
    ui = _Composer(db, cancel_check)
    for key, want in requested.items():
        result = ui.inspect(key, want, change=True)
        if result["selected"] != want and want not in result["available"]:
            _unavailable(key, want, result)
    return _verify(ui, requested)


def verify_capabilities(db, workbench="", skill="", reasoning="", web_search=None, cancel_check=None):
    """Confirm the settings still match, without changing them or submitting text."""
    requested = _requested(workbench, skill, reasoning, web_search)
    return _verify(_Composer(db, cancel_check), requested)
