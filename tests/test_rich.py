"""Offline fixtures for per-message citations and media delivery.

Set DOUBAO_SYNTHETIC_BROWSER=1 for a separate local Playwright run using a fresh
headless Chromium/Edge with only intercepted fixture pages and no client access.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import rich
from doubao_client_mcp.cdp_client import CancelledError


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
        from playwright.sync_api import sync_playwright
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
        result = rich.save_media(self.db, "convA", "answer-A", self.dest)
        self.assertEqual(result["status"], "partial", result)
        self.assertEqual(result["failures"], [dict(index=3, reason="cross_origin")])
        self.assertEqual([Path(i["path"]).read_bytes() for i in result["artifacts"]], [IMAGE] * 3)
        self.assertNotIn(("https://other.invalid/external.png", "fetch"), self.requests)
        large = rich.save_media(self.db, "convA", "answer-A", self.dest, index=1, max_bytes=64)
        self.assertEqual(large["failures"][0]["reason"], "too_large")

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


if __name__ == "__main__":
    unittest.main()
