"""Offline fixtures for per-message citations and media delivery.

Set DOUBAO_SYNTHETIC_BROWSER=1 for a separate local Playwright run using a fresh
headless Chromium/Edge with only intercepted fixture pages and no client access.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import rich
from doubao_client_mcp.cdp_client import CDPError, CancelledError


def png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 256, 128, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress((b"\0" + b"\x20\x8a\xcc" * 256) * 128))
            + chunk(b"IEND", b""))


IMAGE = png()
ITEM = dict(kind="image", index=1, source="blob", downloadable=True, alt="", width=256, height=128)
PAYLOAD = dict(info=ITEM, size=len(IMAGE), encoded=base64.b64encode(IMAGE).decode())


class Page:
    page = "convA"

    def current_conversation(self):
        return {"conversation_id": self.page}


class Offline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name)
        self.db = Page()
        self.db.ev = Mock()

    def save(self, **kwargs):
        return rich.save_media(self.db, "convA", "answer-A", self.dest, **kwargs)

    def test_unavailable(self):
        self.assertEqual(rich.collect_rich(self.db, "convA", "")["source_status"], "unavailable")
        self.db.page = "convB"
        self.assertEqual(self.save()["failures"][0]["reason"], "conversation_changed")
        self.db.ev.assert_not_called()

    def test_invalid_page_data_is_not_an_empty_result(self):
        self.db.ev.return_value = {}
        self.assertEqual(rich.collect_rich(self.db, "convA", "answer-A")["rich_status"], "read_failed")
        self.db.ev.return_value = {"sources": [], "media": [{"kind": "image", "index": "other"}]}
        self.assertEqual(self.save()["failures"][0]["reason"], "read_failed")

    def test_links_only(self):
        link = dict(kind="link", url="https://example.invalid/source", title="参考", snippet="猜测")
        self.db.ev.return_value = dict(media=[], sources=[link, link, dict(link, url="javascript:no")])
        result = rich.collect_rich(self.db, "convA", "answer-A")
        self.assertEqual(result["source_status"], "links_only")
        self.assertEqual(result["sources"], [dict(link, snippet="")])

    def test_distinguish_search_references_and_citations(self):
        link = dict(kind="link", url="https://example.invalid/source", title="文档")
        ref = dict(link, kind="reference", snippet="private", context="private")
        panel = dict(reported=2, visible=2, opened=1, restored=True)
        data = dict(media=[], sources=[link, ref, ref], panel=dict(panel, query="private"))
        self.db.ev.return_value = data
        result = rich.collect_rich(self.db, "convA", "answer-A", expand=True)
        self.assertEqual(result["reference_panel"], panel)
        self.assertEqual(result["source_status"], "references")
        self.assertEqual(result["sources"], [dict(link, snippet=""), dict(link, kind="reference", snippet="")])
        self.assertNotIn("private", json.dumps(result))
        self.assertFalse(self.db.ev.call_args.kwargs["read_only"])
        data["sources"].append(dict(link, kind="citation", snippet="引文"))
        data["panel"]["reported"] = True
        result = rich.collect_rich(self.db, "convA", "answer-A", expand=False)
        self.assertNotIn("reference_panel", result)
        self.assertEqual(result["source_status"], "citations")
        self.assertEqual(result["sources"][-1]["snippet"], "引文")
        self.assertTrue(self.db.ev.call_args.kwargs["read_only"])

    def test_wrapped_sources(self):
        url = "https://link.wtturl.cn/?target="
        direct = "https://www.python.org/x?a=one&b=two"
        urls = [url + "https%3A%2F%2Fwww.python.org%2Fx%3Fa%3Done%26b%3Dtwo&scene=1",
                direct, url + "javascript:no", url + "https://user:password@host/",
                url + "https://a.invalid/&target=https://b.invalid/", url + "https://@host/"]
        self.db.ev.return_value = dict(media=[], sources=[
            dict(kind="link", url=u, title="autolink", context="See the reference") for u in urls])
        result = rich.collect_rich(self.db, "convA", "answer-A")
        self.assertEqual(result["source_status"], "links_only")
        self.assertEqual(result["sources"], [dict(kind="link", title="", url=direct,
                         snippet="", via="link.wtturl.cn", context="See the reference")])
        self.assertIn("retrieved_at", result)
        self.db.ev.assert_called_once()

    def cache_fixture(self):
        url = "https://other.invalid/path.png?key=secret"
        item = dict(ITEM, source="cross_origin", downloadable=False,
                    media_id=hashlib.sha256(url.encode()).hexdigest())
        self.db.ev.return_value = dict(media=[item], sources=[])
        self.resource = dict(url=url, type="Image", mimeType="image/png", contentSize=len(IMAGE))
        self.tree = dict(frame=dict(id="f", loaderId="doc"), resources=[self.resource])
        self.payload = dict(base64Encoded=True, content=PAYLOAD["encoded"])
        def call(method, params=None, **kwargs):
            if method == "Page.getResourceTree":
                return dict(result=dict(frameTree=self.tree))
            if method == "Page.enable":
                return dict(result={})
            self.assertEqual(method, "Page.getResourceContent")
            self.assertEqual(params, dict(frameId="f", url=url))
            return dict(result=self.payload)
        self.db._call = Mock(side_effect=call)

    def test_cached_resource(self):
        self.cache_fixture()
        result = self.save()
        self.assertTrue(result["ok"])
        self.assertEqual(Path(result["artifacts"][0]["path"]).read_bytes(), IMAGE)
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn("secret", json.dumps(rich.collect_rich(self.db, "convA", "answer-A")))
        self.assertNotEqual(self.save()["artifacts"][0]["path"], result["artifacts"][0]["path"])

    def test_reject_resource(self):
        for patch in [dict(failed=True), dict(canceled=True), dict(contentSize=0),
                      dict(type="Media"), dict(mimeType="text/html"), dict(url="https://a.invalid/")]:
            self.cache_fixture()
            self.resource.update(patch)
            self.assertFalse(self.save()["ok"])
            self.assertEqual(self.db._call.call_count, 1)
        self.cache_fixture()
        self.tree.update(resources=[], childFrames=[dict(resources=[self.resource])])
        self.assertFalse(self.save()["ok"])
        self.tree["resources"] = [self.resource, self.resource]
        self.assertEqual(self.save()["failures"][0]["reason"], "ambiguous_media")
        self.cache_fixture()
        self.assertEqual(self.save(max_bytes=1)["failures"][0]["reason"], "too_large")
        self.assertEqual(self.db._call.call_count, 1)
        self.resource.update(mimeType="image/jpeg")
        self.assertEqual(self.save()["failures"][0]["reason"], "mime_mismatch")
        self.payload.update(base64Encoded=False)
        self.assertEqual(self.save()["failures"][0]["reason"], "resource_unavailable")
        self.assertFalse(list(self.dest.iterdir()))

    def test_cache_changed_or_evicted(self):
        for changed in [True, False]:
            self.cache_fixture()
            original = self.db._call.side_effect
            def call(method, *args, **kwargs):
                if method == "Page.getResourceContent":
                    if changed:
                        self.tree["frame"]["loaderId"] = "new"
                    else:
                        raise CDPError("secret URL")
                return original(method, *args, **kwargs)
            self.db._call.side_effect = call
            result = self.save()
            self.assertEqual(result["failures"][0]["reason"],
                             "media_changed" if changed else "resource_unavailable")
            self.assertNotIn("secret", json.dumps(result))
        self.assertFalse(list(self.dest.iterdir()))

    def test_repeat_save_does_not_overwrite(self):
        self.db.ev.side_effect = [{"sources": [], "media": [ITEM]}, PAYLOAD] * 2
        first, second = self.save(), self.save()
        self.assertEqual(first["status"], "done")
        self.assertNotEqual(first["artifacts"][0]["path"], second["artifacts"][0]["path"])
        self.assertEqual(first["artifacts"][0]["sha256"], hashlib.sha256(IMAGE).hexdigest())
        self.assertEqual([p.read_bytes() for p in self.dest.iterdir()], [IMAGE, IMAGE])

    def test_validation(self):
        for payload, reason in [
                (dict(PAYLOAD, size=1), "size_mismatch"),
                (dict(PAYLOAD, encoded="xxx?"), "invalid_encoding"),
                (dict(PAYLOAD, info=dict(ITEM, width=128)), "media_changed"),
                (dict(PAYLOAD, encoded=base64.b64encode(IMAGE[:-1]).decode(), size=len(IMAGE) - 1),
                 "invalid_or_unsupported_format")]:
            self.db.ev.side_effect = [{"sources": [], "media": [ITEM]}, payload]
            self.assertEqual(self.save()["failures"][0]["reason"], reason)
        self.db.ev.side_effect = [{"sources": [], "media": [ITEM]}, PAYLOAD]
        self.assertEqual(self.save(max_bytes=100)["failures"][0]["reason"], "too_large")
        self.assertFalse(list(self.dest.iterdir()))

    def test_conversation_changed_during_read(self):
        def read(expr, **options):
            if not options["read_only"]:
                self.db.page = "convB"
                return PAYLOAD
            return {"sources": [], "media": [ITEM]}
        self.db.ev.side_effect = read
        self.assertEqual(self.save()["failures"][0]["reason"], "conversation_changed")
        self.assertFalse(list(self.dest.iterdir()))

    def test_no_download_for_third_party(self):
        self.db.ev.return_value = {"sources": [], "media": [dict(ITEM, source="cross_origin", downloadable=False)]}
        self.assertEqual(self.save()["failures"][0]["reason"], "cross_origin")
        self.assertEqual(self.db.ev.call_count, 1)

    def test_partial_and_total_budget(self):
        other = dict(ITEM, index=2)
        self.db.ev.side_effect = [{"sources": [], "media": [ITEM, other]}, PAYLOAD]
        result = self.save(max_bytes=len(IMAGE))
        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["ok"])
        self.assertEqual(result["failures"], [dict(index=2, reason="too_large")])

    def test_cancellation(self):
        self.db.ev.side_effect = [{"sources": [], "media": [ITEM]}, PAYLOAD]
        with self.assertRaises(CancelledError):
            self.save(cancel_check=Mock(side_effect=[False, False, True]))
        self.assertFalse(list(self.dest.iterdir()))

    def test_no_video_link_in_sources(self):
        sample_url = "https://v42-vdl.doubao.com/asset?signature=test-secret"
        self.db.ev.return_value = dict(media=[], sources=[
            dict(kind="link", url="https://link.wtturl.cn/?target=" + sample_url),
            dict(kind="citation", url="https://docs.invalid", title=sample_url, snippet=sample_url,
                 context="text " + sample_url)])
        result = rich.collect_rich(self.db, "convA", "answer-A")
        self.assertNotIn("test-secret", json.dumps(result))
        self.assertEqual(len(result["sources"]), 1)

    def test_video_saved_once_without_overwrite(self):
        video = dict(ITEM, kind="video", source="client_video", media_id="a"*64, _slot=0)
        data = b"".join(struct.pack(">I", 12) + box + b"data" for box in (b"ftyp", b"moov", b"mdat"))
        payload = dict(info=video, size=len(data), encoded=base64.b64encode(data).decode(),
                       expected_ext=".mp4")
        old = self.dest / "video-1.mp4"
        old.write_bytes(b"old")
        self.db.ev.side_effect = [dict(sources=[], media=[video, dict(video, index=2)]), payload]
        result = self.save()
        self.assertEqual(self.db.ev.call_count, 2)
        self.assertFalse(self.db.ev.call_args.kwargs["read_only"])
        self.assertEqual(result["failures"], [dict(index=2, reason="ambiguous_media")])
        self.assertEqual(Path(result["artifacts"][0]["path"]).read_bytes(), data)
        self.assertEqual(old.read_bytes(), b"old")
        self.db.ev.side_effect = [dict(sources=[], media=[video]), dict(payload, expected_ext=".webm")]
        self.assertEqual(self.save()["failures"][0]["reason"], "mime_mismatch")
        self.assertEqual(len(list(self.dest.iterdir())), 2)

    @patch("doubao_client_mcp.rich.time.sleep", return_value=None)
    def test_preview_slot_changed(self, _sleep):
        self.db._call = Mock()
        preview = dict(ITEM, kind="video", source="client_preview", _slot=0,
                       downloadable=False, unavailable="preview_required")
        other = dict(ITEM, kind="video", source="client_video", _slot=1, media_id="b"*64)
        self.db.ev.side_effect = [dict(sources=[], media=[preview]), dict(hover=dict(x=2, y=3)),
                                  dict(sources=[], media=[other])]
        self.assertFalse(self.save()["ok"])
        self.assertEqual(self.db.ev.call_count, 3)
        self.assertFalse(list(self.dest.iterdir()))

    @unittest.skipUnless(shutil.which("node"), "optional JavaScript runtime")
    def test_video_stream_in_memory(self):
        # Evaluate the real extraction script with local DOM stubs. No browser, server or HTTP.
        fixture = r"""
        const assert = require('assert').strict;
        const crypto = require('crypto').webcrypto;
        const {Blob} = require('buffer');
        const location = {origin:'chrome://doubao-chat'};
        const getComputedStyle = () => ({display:'block',visibility:'visible',opacity:'1'});
        const base = {getClientRects:()=>[1], getAttribute:()=>null, isConnected:true};
        const root = {...base, matches:()=>true, closest:()=>null,
          getAttribute:k=>k==='data-message-id'?'answer-A':null,
          querySelectorAll:s=>s.includes('block-video-')?[block]:s==='img, video'?[video]:[]};
        const closest = s=>s==='[data-message-id]'?root:s.includes('block-video-')?block:null;
        const block = {...base, closest, querySelector:()=>({closest})};
        const valid = 'https://v42-vdl.doubao.com/asset?signature=synthetic';
        const video = {...base,closest,tagName:'VIDEO',currentSrc:valid,readyState:4,
          videoWidth:256,videoHeight:128,getBoundingClientRect:()=>({width:256,height:128})};
        const document = {querySelectorAll:s=>s==='[data-message-id]'?[root]:[video]};
        class FileReader {
          async readAsDataURL(blob) {
            this.result = 'data:;base64,' + Buffer.from(await blob.arrayBuffer()).toString('base64');
            this.onload();
          }
        }
        let mode = '', calls=0, reads=0, signal;
        async function fetch(url, opts) {
          calls++;
          assert.equal(url,valid);
          assert.equal(opts.redirect,'error');
          assert.equal(opts.credentials,'omit');
          assert.equal(opts.referrerPolicy,'no-referrer');
          assert.equal(opts.cache,'force-cache');
          assert.equal(opts.mode,'cors');
          assert.equal(opts.headers,undefined);
          signal = opts.signal;
          const headers = new Map([['content-type','video/mp4']]);
          if (mode==='large') headers.set('content-length','10');
          if (mode==='range') headers.set('content-range','bytes 0-3/6');
          return {ok:true,status:mode==='partial'?206:200, redirected:mode==='redirect',
            url:mode==='changed'?'https://other.invalid/':url,
            headers:{get:key=>headers.get(key)??null,has:key=>headers.has(key)},
            body:{getReader:()=>({read:async()=>({done:++reads>2,value:new Uint8Array(2)})})}};
        }
        async function run(args) {return (__SCRIPT__);}
        (async () => {
          const args = {id:'answer-A',slot:0,index:1,limit:4,
            expected:require('crypto').createHash('sha256').update(valid).digest('hex')};
          for(const src of ['http://v42-vdl.doubao.com/','https://v42-vdl.doubao.com.evil.invalid/',
                            'https://user'+'@v42-vdl.doubao.com/','https://v42-vdl.doubao.com:444/']) {
            video.currentSrc = src;
            assert((await run(args)).error);
          }
          video.currentSrc=valid;
          assert((await run({...args,expected:'different'})).error);
          assert.equal(calls,0);
          for(const test of ['large','stream','partial','redirect','range','changed','ok']) {
            mode=test; reads=0; calls=0;
            const result=await run({...args,limit:mode==='stream'?3:4});
            assert.equal(calls,1);
            assert(signal.aborted);
            if(mode==='ok') assert.equal(result.expected_ext,'.mp4');
            else if(['large','stream'].includes(mode)) assert.equal(result.error,'too_large');
            else assert.equal(result.error,'unavailable');
            if(!['stream','ok'].includes(mode)) assert.equal(reads,0);
            assert(!JSON.stringify(result).includes('signature'));
          }
        })().catch(e=>{console.error(e);process.exitCode=1});
        """
        program = fixture.replace("__SCRIPT__", rich._PAGE.replace("__ARGS__", "args"))
        env = os.environ.copy()
        env.pop("NODE_OPTIONS", None)
        result = subprocess.run([shutil.which("node"), "-"], input=program, encoding="utf-8",
                                capture_output=True, timeout=15, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)


HTML = """
<!doctype html><meta charset=utf-8>
<section class="justify-end">
  <div data-testid="message_content" data-message-id="question">
    <div data-testid="message_text_content"><a href="/user">提问</a></div>
  </div>
</section>
<div data-testid="message_content" data-message-id="old">
  <div data-testid="message_text_content"><a href="/old">旧来源</a></div>
  <img src="/older.png" alt="另一轮的图片">
</div>
<div data-testid="message_content" data-message-id="answer-A">
  <div data-testid="message_text_content">
    正文 <a href="/article">正文链接</a><a href="javascript:void(0)">无效</a>
    <a href="/article">重复链接</a><a hidden href="/hidden">隐藏</a>
  </div>
  <article data-testid="citation-card"><h3>示例资料</h3>
    <a href="https://example.invalid/ref">[1]</a><p>可见引文片段</p>
    <img src="/card.png">
  </article>
  <img class="avatar" src="/avatar.png"><img width=28 src="/tiny.png">
  <img class="thumbnail" src="/thumb.png"><img hidden src="/hidden.png">
  <img src="data:image/png;base64,__DATA__" alt="生成图">
  <img src="/local.png" alt="同源图片">
  <img src="https://other.invalid/external.png" alt="外部图片">
  <img id="blob" alt="对象地址图片">
  <video muted id="movie"></video>
</div>
""".replace("__DATA__", PAYLOAD["encoded"])


@unittest.skipUnless(os.getenv("DOUBAO_SYNTHETIC_BROWSER") == "1", "optional synthetic browser")
class BrowserFixture(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import Error, sync_playwright
        pw = sync_playwright().start()
        self.addCleanup(pw.stop)
        options = dict(headless=True, args=["--disable-background-networking",
                                            "--host-resolver-rules=MAP * ~NOTFOUND"])
        if not Path(pw.chromium.executable_path).is_file():
            options["channel"] = "msedge"
        browser = pw.chromium.launch(**options)
        self.addCleanup(browser.close)
        context = browser.new_context(service_workers="block", offline=True)
        self.requests = []
        def route(r):
            url = r.request.url
            self.requests.append((url, r.request.resource_type))
            if url == "https://fixture.invalid/chat/convA":
                r.fulfill(body=HTML, content_type="text/html")
            elif url.endswith(".png"):
                r.fulfill(body=IMAGE, content_type="image/png")
            else:
                r.abort()
        context.route("**/*", route)
        self.page = context.new_page()
        self.page.goto("https://fixture.invalid/chat/convA")
        self.page.evaluate("""async () => {
          const img = document.querySelector('#blob');
          const first = document.querySelector('img[alt="生成图"]');
          img.src = URL.createObjectURL(await (await fetch(first.src)).blob());
          await img.decode();
        }""")
        self.db = Page()
        self.db.ev = lambda expr, **kwargs: self.page.evaluate(expr)
        cdp = context.new_cdp_session(self.page)
        def call(method, params=None, **kwargs):
            try:
                return dict(result=cdp.send(method, params or {}))
            except Error:
                raise CDPError("resource unavailable") from None
        self.db._call = call
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name)

    def test_dom(self):
        result = rich.collect_rich(self.db, "convA", "answer-A")
        self.assertEqual(result["source_status"], "citations")
        self.assertEqual(result["sources"], [
            dict(kind="link", url="https://fixture.invalid/article", title="正文链接", snippet=""),
            dict(kind="citation", url="https://example.invalid/ref", title="示例资料",
                 snippet="可见引文片段")])
        self.assertEqual([m["source"] for m in result["media"]],
                         ["data", "same_origin", "cross_origin", "blob"])
        self.assertNotIn("base64", json.dumps(result))
        for mid, expected in (("question", "not_assistant"), ("missing", "message_not_visible")):
            self.assertEqual(rich.collect_rich(self.db, "convA", mid)["rich_status"], expected)
        before = list(self.requests)
        result = rich.save_media(self.db, "convA", "answer-A", self.dest)
        self.assertEqual(result["status"], "done", result)
        self.assertEqual(result["failures"], [])
        self.assertEqual([Path(i["path"]).read_bytes() for i in result["artifacts"]], [IMAGE] * 4)
        self.assertEqual(before, self.requests)
        self.assertNotIn("other.invalid", json.dumps(result))
        self.assertNotIn(("https://other.invalid/external.png", "fetch"), self.requests)
        large = rich.save_media(self.db, "convA", "answer-A", self.dest, index=1, max_bytes=64)
        self.assertEqual(large["failures"][0]["reason"], "too_large")
        self.page.evaluate("""() => {
          document.querySelector('a[href="/article"]').outerHTML =
            '<p>官网参考 <a title="autolink" href="https://link.wtturl.cn/?target=https%3A%2F%2Fwww.python.org%2F&scene=1">https://www.python.org/</a></p>';
        }""")
        link = rich.collect_rich(self.db, "convA", "answer-A")["sources"][0]
        self.assertEqual(link["title"], "https://www.python.org/")
        self.assertEqual(link["context"], "官网参考 https://www.python.org/")
        self.assertEqual(link["via"], "link.wtturl.cn")

    def test_folded_search_references(self):
        self.page.evaluate("""() => {
          const root = document.createElement('section');
          root.dataset.messageId = 'ref-A';
          root.dataset.messageRole = 'assistant';
          root.innerHTML = '<div data-plugin-identifier="block_type:10025 | search_query_result_block.search_type:1">' +
            '<div data-copy-ignore style="cursor:pointer">搜索 3 个关键词，参考 1 篇资料</div></div>';
          document.body.appendChild(root);
          const button = root.querySelector('[data-copy-ignore]');
          window.toggles = 0;
          button.onclick = () => {
            window.toggles++;
            if (button.nextElementSibling) return button.nextElementSibling.remove();
            const panel = document.createElement('div');
            panel.innerHTML = '<a href="https://docs.example.invalid/archive" ' +
              'data-thinking-box-tool-call="true" data-tool-call-item-id="1"><span>1.</span>Official</a>' +
              '<a href="/other">Other</a>';
            button.after(panel);
          };
        }""")
        def read(expand=True):
            return rich.collect_rich(self.db, "convA", "ref-A", expand=expand)
        before = list(self.requests)
        folded = dict(reported=1, visible=0, opened=0, restored=True)
        self.assertEqual(read(False)["reference_panel"], folded)
        self.assertEqual(self.page.evaluate("window.toggles"), 0)
        result = read()
        self.assertEqual(result["source_status"], "references")
        self.assertEqual(result["sources"], [dict(kind="reference", title="Official", snippet="",
                         url="https://docs.example.invalid/archive")])
        self.assertEqual(result["reference_panel"], dict(folded, opened=1, visible=1))
        self.assertEqual(read(False)["reference_panel"], folded)
        self.assertEqual(self.page.evaluate("window.toggles"), 2)
        self.page.evaluate("document.querySelector('[data-copy-ignore]').click()")
        self.assertEqual(read()["reference_panel"], dict(folded, visible=1))
        self.assertEqual(self.page.evaluate("window.toggles"), 3)
        self.page.evaluate("document.querySelector('[data-copy-ignore]').click()")
        self.page.evaluate("history.replaceState(null,'','/chat/convB')")
        self.assertEqual(read()["reference_panel"], folded)
        self.assertEqual(self.page.evaluate("window.toggles"), 4)
        self.assertEqual(self.requests, before)

    def test_only_the_current_reply_can_name_a_file_on_a_button(self):
        from doubao_client_mcp.cdp_client import DoubaoCDP
        self.page.evaluate("""() => {
          for (const id of ['old','answer-A','question']) {
            const button = document.createElement('button');
            button.setAttribute('aria-label', 'Open D:/fixture/' + id + '.md');
            document.querySelector('[data-message-id="'+id+'"]').appendChild(button);
          }
        }""")
        def paths(mid):
            return json.loads(self.page.evaluate(DoubaoCDP._ART_JS.replace("__ANSWER_ID__", json.dumps(mid))))
        self.assertEqual(paths("answer-A"), ["D:/fixture/answer-A.md"])
        self.assertEqual(paths("question"), [])
        self.assertEqual(paths("missing"), [])

    def test_generated_thumbnail_and_original_share_one_tile(self):
        self.page.evaluate("""() => {
          const root = document.querySelector('[data-message-id="answer-A"]');
          const tile = document.createElement('div');
          tile.dataset.testid = 'message_image_content';
          tile.style.cssText = 'position:relative;width:200px;height:130px';
          const images = [root.querySelector('img[alt="生成图"]'), root.querySelector('#blob')];
          for (const image of images) {
            image.style.cssText = 'position:absolute;inset:0;width:200px;height:130px';
            tile.appendChild(image);
          }
          root.appendChild(tile);
        }""")
        result = rich.collect_rich(self.db, "convA", "answer-A")
        self.assertEqual([m["index"] for m in result["media"]], [1, 2, 3])

    def test_video(self):
        self.page.evaluate("""async () => {
          const canvas = document.createElement('canvas');
          canvas.width = 256; canvas.height = 128;
          const ctx = canvas.getContext('2d');
          const stream = canvas.captureStream(15);
          const recorder = new MediaRecorder(stream, {mimeType:'video/webm;codecs=vp8'});
          const chunks = [];
          recorder.ondataavailable = e => chunks.push(e.data);
          const done = new Promise(resolve => recorder.onstop = resolve);
          recorder.start();
          for (let i = 0; i < 12; i++) {
            const color = ['#ffc', '#08d', '#0bb'][i % 3];
            ctx.fillStyle = color;
            ctx.fillRect(0,0,256,128);
            await new Promise(r => setTimeout(r, 120));
          }
          recorder.stop();
          await done;
          const sample = new Blob(chunks, {type:'video/webm'});
          if (!sample.size) throw Error('no encoded frames');
          stream.getTracks().forEach(t => t.stop());
          const video = document.querySelector('video');
          video.src = URL.createObjectURL(sample);
          await new Promise((resolve,reject) => {
            video.onloadedmetadata = resolve;
            video.onerror = () => reject(new Error('Fixture video size=' + sample.size + ' error=' + video.error.message));
          });
        }""")
        result = rich.save_media(self.db, "convA", "answer-A", self.dest, index=5)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["artifacts"][0]["kind"], "video")
        self.assertEqual(Path(result["artifacts"][0]["path"]).suffix, ".webm")
        # Some Chromium builds expose a Media record but cannot return its bytes.
        sample = Path(result["artifacts"][0]["path"]).read_bytes()
        def route_video(r):
            self.requests.append((r.request.url, r.request.resource_type))
            r.fulfill(body=sample, content_type="video/webm")
        self.page.route("https://other.invalid/fixture.webm", route_video)
        self.page.evaluate("""async () => {
          const video = document.querySelector('#movie');
          await new Promise((resolve, reject) => {
            video.onloadeddata = resolve;
            video.onerror = () => reject(new Error('Fixture video unavailable'));
            video.src = 'https://other.invalid/fixture.webm';
          });
        }""")
        before = list(self.requests)
        self.assertEqual(before[-1][1], "media")
        result = rich.save_media(self.db, "convA", "answer-A", self.dest, index=5)
        self.assertEqual(before, self.requests)
        if result["ok"]:
            self.assertEqual(Path(result["artifacts"][0]["path"]).read_bytes(), sample)
        else:
            self.assertEqual(result["failures"], [dict(index=5, reason="resource_unavailable")])
            self.assertEqual(len(list(self.dest.iterdir())), 1)

        # Reproduce a desktop card that initially renders only its still frame.
        # Both media calls are fulfilled in the offline fixture, never on the public network.
        fake = "https://v42-vdl.doubao.com/fixture.webm"
        def card(r):
            self.requests.append((r.request.url, r.request.resource_type))
            r.fulfill(body=sample, content_type="video/webm",
                      headers={"Access-Control-Allow-Origin": "*"})
        self.page.route(fake, card)
        self.page.evaluate("""(url) => {
          const root = document.querySelector('[data-message-id="answer-A"]');
          root.replaceChildren();
          root.innerHTML = '<div data-testid="message_text_content">Ready</div>' +
            '<div class="block-video-fixture" style="width:256px;height:128px">' +
            '<img class="cover-test" src="https://fixture.invalid/still.png"></div>';
          const block = root.querySelector('.block-video-fixture');
          block.addEventListener('mouseenter', () => {
            block.innerHTML = '<video width="256" height="128" muted></video>' +
              '<div data-testid="edit_image_hover_tag_download_btn"></div>';
            block.querySelector('video').src = url;
          }, {once:true});
        }""", fake)
        self.page.wait_for_function("document.querySelector('.cover-test')?.naturalWidth === 256")
        result = rich.collect_rich(self.db, "convA", "answer-A")
        self.assertEqual(result["media"][0]["source"], "client_preview")
        self.assertFalse(any(url == fake for url, _ in self.requests))
        result = rich.save_media(self.db, "convA", "answer-A", self.dest)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["artifacts"][0]["source"], "client_video")
        self.assertEqual(Path(result["artifacts"][0]["path"]).read_bytes(), sample)
        self.assertNotIn(fake, json.dumps(result))


if __name__ == "__main__":
    unittest.main()
