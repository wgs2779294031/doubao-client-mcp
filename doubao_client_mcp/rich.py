"""Read visible citations and rendered media belonging to a single assistant bubble."""
import base64
import binascii
import hashlib
import json
import os
import re
import zlib
from urllib.parse import urlsplit

from .cdp_client import CDPError, CancelledError
from .cloud_fetch import save_unique

DEFAULT_MEDIA_BYTES = 32 * 1024 * 1024


# Keep the same DOM walk for discovery and delivery. Never accept a caller-supplied
# URL, expose object URLs, or read image/video elements from another message.
_PAGE = r"""
(async ({id, index, limit}) => {
  const visible = el => {
    if (!el || !el.getClientRects().length) return false;
    for (let e = el; e; e = e.parentElement) {
      const s = getComputedStyle(e);
      if (s.display === 'none' || s.visibility !== 'visible' ||
          s.opacity === '0' || e.getAttribute('aria-hidden') === 'true') return false;
    }
    return true;
  };
  const owners = [...document.querySelectorAll('[data-message-id]')]
    .filter(e => e.getAttribute('data-message-id') === id && visible(e));
  if (!owners.length) return {error:'message_not_visible'};
  if (owners.length !== 1) return {error:'ambiguous_message'};
  const root = owners[0];
  const row = root.matches('[data-testid="message_content"]') ? root :
    root.querySelector('[data-testid="message_content"]') || root;
  if (row.closest('.justify-end, [data-message-role="user"], [data-role="user"]'))
    return {error:'not_assistant'};
  if (!row.matches('[data-testid="message_content"], [data-testid="message_text_content"], ' +
                   '[data-message-role="assistant"], [data-role="assistant"]') &&
      !row.querySelector('[data-testid="message_text_content"]'))
    return {error:'unrecognized_message'};
  const own = el => el.closest('[data-message-id]') === root && visible(el);
  const cardSelector = [
    '[data-citation-id]', '[data-testid*="citation" i]', '[data-testid*="reference-card" i]',
    '[data-testid*="source-card" i]', '[data-testid*="search-result-card" i]',
    '[class*="citation-card" i]', '[class*="reference-card" i]', '[class*="source-card" i]',
    '[aria-label="引用来源"]', '[aria-label="参考来源"]'
  ].join(',');
  const ignored = '[data-testid*="action_bar"], [data-testid*="action-bar"], nav, footer';
  const clean = (s, limit) => (s || '').replace(/\s+/g, ' ').trim().slice(0, limit);
  const read = (el, selector, size) => {
    const hit = [...el.querySelectorAll(selector)].find(own);
    return hit ? clean(hit.innerText, size) : '';
  };
  const sources = [];
  for (const a of root.querySelectorAll('a[href]')) {
    if (!own(a) || a.closest(ignored)) continue;
    let url;
    try { url = new URL(a.href); } catch { continue; }
    if (!/^https?:$/.test(url.protocol) || url.username || url.password) continue;
    const card = a.closest(cardSelector);
    const citation = !!(card && root.contains(card));
    if (!citation && !a.closest('[data-testid="message_text_content"]')) continue;
    const title = (citation && read(card,
        '[data-testid*="title" i], [class*="title" i], h2, h3, h4', 500)) ||
        clean(a.title || a.innerText || a.getAttribute('aria-label'), 500);
    const snippet = citation ? read(card,
      '[data-testid*="snippet" i], [class*="snippet" i], [data-testid*="summary" i], ' +
      '[class*="description" i], blockquote, p', 2000) : '';
    sources.push({kind:citation ? 'citation' : 'link', url:url.href, title, snippet});
  }

  const candidates = [];
  const decorations = /avatar|emoji|icon|thumbnail|thumb-|favicon|badge|logo|头像|缩略图/i;
  for (const el of root.querySelectorAll('img, video')) {
    if (!own(el) || el.closest(ignored + ',' + cardSelector)) continue;
    let decorative = false;
    for (let e = el; e && e !== root; e = e.parentElement) {
      if (decorations.test([e.className, e.getAttribute('data-testid'),
                            e.getAttribute('aria-label'), e.getAttribute('alt')].join(' '))) {
        decorative = true;
        break;
      }
    }
    const src = el.currentSrc;
    const img = el.tagName === 'IMG';
    const width = img ? el.naturalWidth : el.videoWidth;
    const height = img ? el.naturalHeight : el.videoHeight;
    const rect = el.getBoundingClientRect();
    if (decorative || !src || !width || !height || (img && !el.complete) ||
        Math.max(rect.width, rect.height) < 96 || Math.min(rect.width, rect.height) < 48)
      continue;
    let url;
    try { url = new URL(src); } catch { continue; }
    let source = 'unsupported';
    if (url.protocol === 'data:') source = 'data';
    if (url.protocol === 'blob:' && url.origin === location.origin) source = 'blob';
    if (/^https?:$/.test(url.protocol) && !url.username && !url.password)
      source = url.origin === location.origin ? 'same_origin' : 'cross_origin';
    const info = {index:candidates.length + 1, kind:img ? 'image' : 'video',
      alt:clean(el.alt || el.title || el.getAttribute('aria-label'), 500),
      width, height, source, downloadable:['data','blob','same_origin'].includes(source)};
    // A re-render can replace an equally sized image at the same index.
    // Compare opaque source fingerprints when the page exposes Web Crypto.
    if (crypto.subtle && info.downloadable) {
      const bytes = new TextEncoder().encode(src);
      const digest = await crypto.subtle.digest('SHA-256', bytes);
      info.media_id = [...new Uint8Array(digest)].map(n => n.toString(16).padStart(2, '0')).join('');
    }
    candidates.push({el, src, info});
  }
  if (!index) return {sources, media:candidates.map(c => c.info)};
  const chosen = candidates[index - 1];
  if (!chosen) return {error:'media_not_visible'};
  const {el, src, info} = chosen;
  if (!info.downloadable) return {error:info.source};
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), 30000);
  try {
    const response = await fetch(src, {credentials:'omit', redirect:'error',
      referrerPolicy:'no-referrer', signal:abort.signal});
    if (!response.ok || !response.body || response.status === 206)
      return {error:'unavailable'};
    const length = Number(response.headers.get('content-length') || 0);
    if (length > limit) return {error:'too_large'};
    const reader = response.body.getReader();
    let size = 0;
    const chunks = [];
    while (true) {
      const {done,value} = await reader.read();
      if (done) break;
      size += value.length;
      if (size > limit) return {error:'too_large'};
      chunks.push(value);
    }
    if (!size) return {error:'empty_media'};
    if (length && !response.headers.has('content-encoding') && size !== length)
      return {error:'size_mismatch'};
    if (!el.isConnected || el.currentSrc !== src || !own(el) ||
        root.getAttribute('data-message-id') !== id) return {error:'media_changed'};
    const blob = new Blob(chunks);
    const encoded = await new Promise((resolve,reject) => {
      const r = new FileReader();
      r.onload = () => resolve(r.result.split(',')[1]);
      r.onerror = reject;
      r.readAsDataURL(blob);
    });
    return {info, size, encoded};
  } catch (err) {
    return {error:abort.signal.aborted ? 'media_timeout' : 'unavailable'};
  } finally {
    clearTimeout(timer);
    abort.abort();
  }
})(__ARGS__)
"""


def _read(db, conversation_id, answer_id, index=0, limit=0):
    if not answer_id or not conversation_id:
        return {"error": "missing_message_identity"}
    args = json.dumps(dict(id=str(answer_id), index=index, limit=limit))
    try:
        if db.current_conversation().get("conversation_id") != conversation_id:
            return {"error": "conversation_changed"}
        result = db.ev(_PAGE.replace("__ARGS__", args), await_p=True,
                       timeout=40000 if index else 8000, read_only=not index)
        if db.current_conversation().get("conversation_id") != conversation_id:
            return {"error": "conversation_changed"}
    except CancelledError:
        raise
    except CDPError:
        return {"error": "read_failed"}
    if not isinstance(result, dict):
        return {"error": "read_failed"}
    if not index and not result.get("error"):
        sources, media = result.get("sources"), result.get("media")
        if (not isinstance(sources, list) or not isinstance(media, list)
                or not all(isinstance(s, dict) for s in sources)):
            return {"error": "read_failed"}
        for i, item in enumerate(media, 1):
            if (not isinstance(item, dict) or item.get("index") != i
                    or item.get("kind") not in ("image", "video")
                    or item.get("source") not in ("blob", "data", "same_origin",
                                                   "cross_origin", "unsupported")
                    or type(item.get("downloadable")) is not bool):
                return {"error": "read_failed"}
    return result


def _sources(rows):
    seen = set()
    for row in rows:
        kind, url = row.get("kind"), row.get("url", "")
        snippet = row.get("snippet", "") if kind == "citation" else ""
        if (kind not in ("citation", "link") or not isinstance(url, str)
                or not isinstance(snippet, str) or (kind, url, snippet) in seen):
            continue
        try:
            parsed = urlsplit(url)
            if (parsed.scheme not in ("http", "https") or not parsed.hostname
                    or parsed.username or parsed.password):
                continue
        except ValueError:
            continue
        seen.add((kind, url, snippet))
        yield dict(kind=kind, title=row.get("title", ""), url=url, snippet=snippet)


def collect_rich(db, conversation_id, answer_id):
    """Return only evidence visible at this message, without navigating or saving."""
    result = _read(db, conversation_id, answer_id)
    if result.get("error"):
        return dict(rich_status=result["error"], source_status="unavailable",
                    sources=[], media=[])
    sources = list(_sources(result.get("sources", [])))
    status = ("citations" if any(s["kind"] == "citation" for s in sources)
              else "links_only" if sources else "none_visible")
    return dict(rich_status="ok", source_status=status, sources=sources,
                media=result.get("media", []))


def _png(data):
    pos, image = 8, False
    while pos + 12 <= len(data):
        size = int.from_bytes(data[pos:pos + 4], "big")
        end = pos + size + 12
        if end > len(data):
            return False
        kind = data[pos + 4:pos + 8]
        if pos == 8 and (kind != b"IHDR" or size != 13):
            return False
        if zlib.crc32(data[pos + 4:end - 4]) != int.from_bytes(data[end - 4:end], "big"):
            return False
        if kind == b"IEND":
            return image and not size and end == len(data)
        image |= kind == b"IDAT" and size > 0
        pos = end
    return False


def _mp4(data):
    pos, boxes = 0, set()
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8]
        if size == 1:
            size = int.from_bytes(data[pos + 8:pos + 16], "big")
            if size < 16:
                return False
        elif not size:
            size = len(data) - pos
        if size < 8 or pos + size > len(data):
            return False
        if size > 8:
            boxes.add(kind)
        pos += size
    return pos == len(data) and {b"ftyp", b"moov", b"mdat"} <= boxes


def _extension(data, kind):
    """Container checks only. No claim that the file has been fully decoded."""
    if kind == "image":
        if data.startswith(b"\x89PNG\r\n\x1a\n") and _png(data):
            return ".png"
        if data.startswith(b"\xff\xd8\xff") and b"\xff\xda" in data and data.endswith(b"\xff\xd9"):
            return ".jpg"
        if (data.startswith((b"GIF87a", b"GIF89a")) and len(data) > 13 and
                b"\x2c" in data[13:] and data.endswith(b";")):
            return ".gif"
        if (data.startswith(b"RIFF") and data[8:12] == b"WEBP" and
                data[12:16] in (b"VP8 ", b"VP8L", b"VP8X") and
                int.from_bytes(data[4:8], "little") + 8 == len(data)):
            return ".webp"
    if kind == "video":
        if data[4:8] == b"ftyp" and _mp4(data):
            return ".mp4"
        if (data.startswith(b"\x1a\x45\xdf\xa3") and b"webm" in data[:128] and
                b"\x1f\x43\xb6\x75" in data):
            return ".webm"
    return ""


def _decode(payload, kind, remaining):
    size, content = payload.get("size"), payload.get("encoded")
    if not isinstance(size, int) or size <= 0 or not isinstance(content, str):
        raise ValueError("invalid_media")
    if size > remaining or len(content) > ((remaining + 2) // 3) * 4:
        raise ValueError("too_large")
    try:
        data = base64.b64decode(content, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("invalid_encoding") from None
    if len(data) != size:
        raise ValueError("size_mismatch")
    ext = _extension(data, kind)
    if not ext:
        raise ValueError("invalid_or_unsupported_format")
    return data, ext


def save_media(db, conversation_id, answer_id, dest="", index=0,
               max_bytes=DEFAULT_MEDIA_BYTES, cancel_check=None):
    """Save a 1-based item or all items (index=0), sharing one total byte budget."""
    artifacts, failures = [], []

    def finish():
        status = "partial" if artifacts and failures else "done" if artifacts else "error"
        return dict(ok=status == "done", status=status, conversation_id=conversation_id,
                    answer_id=answer_id, artifacts=artifacts, failures=failures)

    def check_cancel():
        if cancel_check and cancel_check():
            raise CancelledError("媒体取回已取消")

    if (type(index) is not int or index < 0 or type(max_bytes) is not int
            or max_bytes <= 0 or not re.fullmatch(r"[A-Za-z0-9_-]+", conversation_id or "")):
        failures.append(dict(index=index, reason="invalid_arguments"))
        return finish()
    check_cancel()
    rich = collect_rich(db, conversation_id, answer_id)
    selected = [m for m in rich["media"] if not index or m["index"] == index]
    if not selected:
        reason = rich["rich_status"] if rich["rich_status"] != "ok" else "media_not_visible"
        failures.append(dict(index=index, reason=reason))
        return finish()
    directory = os.path.abspath(os.path.expanduser(dest or os.path.join(
        "~", "Doubao", "media", conversation_id)))
    remaining = max_bytes
    for item in selected:
        check_cancel()
        number, kind = item["index"], item["kind"]
        if not item["downloadable"] or remaining <= 0:
            reason = item["source"] if not item["downloadable"] else "too_large"
            failures.append(dict(index=number, reason=reason))
            continue
        payload = _read(db, conversation_id, answer_id, number, remaining)
        check_cancel()
        if payload.get("error"):
            failures.append(dict(index=number, reason=payload["error"]))
            if payload["error"] in ("conversation_changed", "message_not_visible", "media_changed"):
                break
            continue
        if payload.get("info") != item:
            failures.append(dict(index=number, reason="media_changed"))
            break
        try:
            data, ext = _decode(payload, kind, remaining)
            path = save_unique(os.path.join(directory, f"{kind}-{number}{ext}"), data)
        except ValueError as exc:
            failures.append(dict(index=number, reason=str(exc)))
            continue
        except OSError:
            failures.append(dict(index=number, reason="write_failed"))
            continue
        remaining -= len(data)
        artifacts.append(dict(index=number, kind=kind, source=item["source"],
                              name=os.path.basename(path), path=path, size=len(data),
                              sha256=hashlib.sha256(data).hexdigest()))
    return finish()
