"""Read visible citations and rendered media belonging to a single assistant bubble."""
import base64
import binascii
import datetime
import hashlib
import json
import os
import re
import time
import zlib
from urllib.parse import parse_qsl, urlsplit

from .cdp_client import CDPError, CancelledError
from .cloud_fetch import save_unique

DEFAULT_MEDIA_BYTES = 32 * 1024 * 1024
_VIDEO_HOST = re.compile(r"\bv\d+-vdl\.doubao\.com\b", re.I)


# Keep the same DOM walk for discovery and delivery. Never accept a caller-supplied
# URL, expose object URLs, or read image/video elements from another message.
_PAGE = r"""
(async ({id, cid, index, limit, expected, slot, expand}) => {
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
  // A list consulted during search is different from an inline citation. Never read
  // search queries, follow links, or expand arbitrary Markdown details/buttons.
  const blockSelector = '[data-plugin-identifier="block_type:10025 | search_query_result_block.search_type:1"]';
  const refSelector = 'a[href][data-thinking-box-tool-call="true"][data-tool-call-item-id]';
  const blocks = [...root.querySelectorAll(blockSelector)].filter(own);
  const panels = [];
  const pageURL = location.href;
  const samePage = () => location.href === pageURL && root.isConnected &&
      root.getAttribute('data-message-id') === id && location.pathname.replace(/\/$/, '') === '/chat/' + cid;
  for (const block of blocks) {
    const buttons = [...block.querySelectorAll('div[data-copy-ignore]')].filter(own);
    if (buttons.length !== 1) continue;
    const btn = buttons[0];
    const label = clean(btn.innerText, 80);
    const count = /^(?:搜索\s*\d+\s*个关键词[，,]\s*)?参考\s*(\d{1,4})\s*篇资料$/.exec(label);
    if (!count || !Number(count[1])) continue;
    const links = () => [...block.querySelectorAll(refSelector)].filter(own);
    panels.push({block, btn, label, reported:Number(count[1]), links, opened:false});
  }
  const sources = [];
  const panelInfo = {reported:0, visible:0, opened:0, restored:true};
  try {
    if (!index && expand && panels.length && samePage() &&
        ![...document.querySelectorAll('[role=dialog],[aria-modal=true]')].some(visible)) {
      for (const p of panels) {
        const b = p.btn;
        if (p.links().length || !samePage() || !b.isConnected || !own(b) || !p.block.contains(b) ||
            b.parentElement.childElementCount !== 1 || getComputedStyle(b).cursor !== 'pointer' ||
            b.closest('a,button,[role=link],[role=button],[contenteditable=true]') ||
            b.querySelector('a,button,input,[role=link],[role=button]')) continue;
        b.click();
        p.opened = true;
        panelInfo.opened++;
      }
      if (panelInfo.opened) {
        for (let i=0; i<20 && samePage() &&
            panels.some(p => p.opened && p.links().length < p.reported); i++) {
          await new Promise(resolve => setTimeout(resolve, 60));
        }
        if (!samePage()) return {error:'message_changed'};
      }
    }
    for (const p of panels) {
      panelInfo.reported += p.reported;
      panelInfo.visible += p.links().length;
    }
    for (const a of root.querySelectorAll('a[href]')) {
      if (!own(a) || a.closest(ignored)) continue;
      let url;
      try { url = new URL(a.href); } catch { continue; }
      if (!/^https?:$/.test(url.protocol) || url.username || url.password) continue;
      const block = a.closest(blockSelector);
      if (block && root.contains(block)) {
        if (a.matches(refSelector)) {
          sources.push({kind:'reference', url:url.href,
            title:clean(a.innerText, 500).replace(/^\d{1,4}[.、]\s*/, ''), snippet:''});
        }
        continue;
      }
      const card = a.closest(cardSelector);
      const citation = !!(card && root.contains(card));
      if (!citation && !a.closest('[data-testid="message_text_content"]')) continue;
      const title = (citation && read(card,
          '[data-testid*="title" i], [class*="title" i], h2, h3, h4', 500)) ||
          clean(a.innerText || a.getAttribute('aria-label'), 500) ||
          (/^autolink$/i.test(a.title.trim()) ? '' : clean(a.title, 500));
      const snippet = citation ? read(card,
        '[data-testid*="snippet" i], [class*="snippet" i], [data-testid*="summary" i], ' +
        '[class*="description" i], blockquote, p', 2000) : '';
      const paragraph = a.closest('p,li,blockquote,td,dd,figcaption') ||
        a.closest('[data-testid="message_text_content"] div[class*="container-"]');
      const context = paragraph && own(paragraph) ? clean(paragraph.innerText, 1000) : '';
      sources.push({kind:citation ? 'citation' : 'link', url:url.href, title, snippet,
                    context:context === clean(a.innerText, 1000) ? '' : context});
    }
  } finally {
    for (const p of panels.filter(p => p.opened)) {
      const b = p.btn;
      if (samePage() && b.isConnected && own(b) && p.block.contains(b) &&
          clean(b.innerText, 80) === p.label && b.nextElementSibling?.querySelector(refSelector) &&
          !b.closest('a,button,[role=link],[role=button],[contenteditable=true]') &&
          !b.querySelector('a,button,input,[role=link],[role=button]')) {
        b.click();
        await new Promise(resolve => setTimeout(resolve, 150));
      }
      if (!samePage() || !b.isConnected || p.links().length || b.nextElementSibling) panelInfo.restored = false;
    }
  }

  const candidates = [];
  const videoBlocks = [...root.querySelectorAll('[class*="block-video-"]')];
  const counts = new Map();
  for (const el of document.querySelectorAll('img,video')) {
    const src = el.currentSrc;
    if (src) counts.set(src, (counts.get(src) || 0) + 1);
  }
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
    const videoBlock = el.closest('[class*="block-video-"]');
    if (img && videoBlock) {
      // The generated video's cover is a preview, never a delivered image.
      if (el.matches('[class*="cover-"]') && !videoBlock.querySelector('video') && own(videoBlock)) {
        const info = {index:candidates.length + 1, kind:'video', source:'client_preview',
          downloadable:false, unavailable:'preview_required', width:el.naturalWidth, height:el.naturalHeight,
          _slot:videoBlocks.indexOf(videoBlock),
          hint:'doubao_media 会尝试在本条消息内加载视频预览，再保存视频'};
        candidates.push({el:videoBlock, info});
      }
      continue;
    }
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
    // Only an explicit media save may request the active Doubao video from its
    // displayed download card. No caller URLs, credentials, redirects or cookies.
    const button = videoBlock?.querySelector('[data-testid="edit_image_hover_tag_download_btn"]');
    if (!img && button && videoBlocks.includes(videoBlock) && own(videoBlock) &&
        button.closest('[data-message-id]') === root &&
        url.protocol === 'https:' && /^v\d+-vdl\.doubao\.com$/.test(url.hostname) &&
        !url.port && !url.username && !url.password && el.readyState >= 2 && !el.error &&
        counts.get(src) === 1 && crypto.subtle) source = 'client_video';
    const network = ['same_origin', 'cross_origin'].includes(source);
    const alt = el.alt || el.title || el.getAttribute('aria-label') || '';
    const info = {index:candidates.length + 1, kind:img ? 'image' : 'video',
      alt:/https?:\/\/|v\d+-vdl\.doubao\.com/i.test(alt) ? '' : clean(alt, 500),
      width, height, source, downloadable:['data','blob','client_video'].includes(source)};
    if (!img && videoBlock) info._slot = videoBlocks.indexOf(videoBlock);
    if (network && (counts.get(src) !== 1 || (!img && (el.readyState < 2 || el.error)))) {
      info.unavailable = counts.get(src) !== 1 ? 'ambiguous_media' : 'not_loaded';
    }
    // A re-render can replace an equally sized image at the same index.
    // Compare opaque source fingerprints when the page exposes Web Crypto.
    if (crypto.subtle && (info.downloadable || (network && !info.unavailable))) {
      const bytes = new TextEncoder().encode(src);
      const digest = await crypto.subtle.digest('SHA-256', bytes);
      info.media_id = [...new Uint8Array(digest)].map(n => n.toString(16).padStart(2, '0')).join('');
    }
    // The desktop overlays a thumbnail and its original at the exact same
    // position inside a generated image. Keep one item per visual tile.
    const tile = img && el.closest('[data-testid="message_image_content"]');
    const overlap = tile && candidates.find(c => c.tile === tile &&
      ['x','y','width','height'].every(k => Math.abs(c.rect[k] - rect[k]) < 1));
    if (overlap) {
      const old = overlap.info;
      if (width * height > old.width * old.height ||
          (width * height === old.width * old.height && old.source === 'data' && network)) {
        info.index = old.index;
        Object.assign(overlap, {el, src, info, rect});
      }
    } else {
      candidates.push({el, src, info, rect, tile});
    }
  }
  if (!index) return {sources:sources.filter(s => !counts.has(s.url)), panel:panelInfo,
                      media:candidates.map(c => c.info)};
  const chosen = candidates[index - 1];
  if (!chosen) return {error:'media_not_visible'};
  const {el, src, info} = chosen;
  if (slot !== null && slot !== info._slot) return {error:'media_changed'};
  if (info.unavailable === 'preview_required') {
    const rect = el.getBoundingClientRect();
    const x = Math.round(rect.x + rect.width/2), y = Math.round(rect.y + rect.height/2);
    if (!el.contains(document.elementFromPoint(x,y))) return {error:'preview_obscured'};
    return {hover:{x,y}};
  }
  if (!limit) return {error:'media_changed'};
  if (!['blob', 'data', 'client_video'].includes(info.source)) return {error:info.source};
  if (info.source === 'client_video' && (!expected || expected !== info.media_id))
    return {error:'media_changed'};
  const unchanged = () => el.isConnected && el.currentSrc === src && own(el) &&
    root.getAttribute('data-message-id') === id;
  if (!unchanged()) return {error:'media_changed'};
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), 30000);
  try {
    const response = await fetch(src, {credentials:'omit', redirect:'error',
      mode:'cors', cache:'force-cache',
      referrerPolicy:'no-referrer', signal:abort.signal});
    if (!response.ok || !response.body || response.status === 206 || response.redirected)
      return {error:'unavailable'};
    let expected_ext;
    if (info.source === 'client_video') {
      const mime = (response.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
      if (response.status !== 200 || response.url !== src.split('#')[0] ||
          response.headers.has('content-range') || !['video/mp4','video/webm'].includes(mime))
        return {error:'unavailable'};
      expected_ext = mime === 'video/mp4' ? '.mp4' : '.webm';
    }
    const declared = response.headers.get('content-length');
    const length = Number(declared);
    if (declared !== null && (!/^\d+$/.test(declared) || !Number.isSafeInteger(length)))
      return {error:'size_mismatch'};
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
    if (declared !== null && !response.headers.has('content-encoding') && size !== length)
      return {error:'size_mismatch'};
    if (!unchanged()) return {error:'media_changed'};
    const blob = new Blob(chunks);
    const encoded = await new Promise((resolve,reject) => {
      const r = new FileReader();
      r.onload = () => resolve(r.result.split(',')[1]);
      r.onerror = reject;
      r.readAsDataURL(blob);
    });
    if (!unchanged()) return {error:'media_changed'};
    return expected_ext ? {info, size, encoded, expected_ext} : {info, size, encoded};
  } catch (err) {
    return {error:abort.signal.aborted ? 'media_timeout' : 'unavailable'};
  } finally {
    clearTimeout(timer);
    abort.abort();
  }
})(__ARGS__)
"""


def _read(db, conversation_id, answer_id, index=0, limit=0, expected=None, slot=None, expand=False):
    if not answer_id or not conversation_id:
        return {"error": "missing_message_identity"}
    args = json.dumps(dict(id=str(answer_id), cid=str(conversation_id), index=index, limit=limit,
                           expected=expected, slot=slot, expand=expand))
    try:
        if db.current_conversation().get("conversation_id") != conversation_id:
            return {"error": "conversation_changed"}
        result = db.ev(_PAGE.replace("__ARGS__", args), await_p=True,
                       timeout=40000 if index else 8000, read_only=not index and not expand)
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
                                                   "cross_origin", "client_video", "client_preview", "unsupported")
                    or type(item.get("downloadable")) is not bool):
                return {"error": "read_failed"}
    return result


def _http_url(url):
    if not isinstance(url, str) or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or
                parsed.username is not None or parsed.password is not None):
            return None
        _ = parsed.port  # rejects malformed ports
        return parsed
    except ValueError:
        return None


def _sources(rows):
    seen = set()
    for row in rows:
        kind, url = row.get("kind"), row.get("url", "")
        snippet = row.get("snippet", "") if kind == "citation" else ""
        if kind not in ("citation", "reference", "link") or not isinstance(snippet, str):
            continue
        parsed = _http_url(url)
        if not parsed:
            continue
        via = {}
        if (parsed.scheme == "https" and parsed.netloc.lower() == "link.wtturl.cn"
                and parsed.path in ("", "/")):
            try:
                pairs = parse_qsl(parsed.query, keep_blank_values=True, errors="strict")
            except ValueError:
                continue
            targets = [v for k, v in pairs if k == "target"]
            if len(targets) != 1 or not _http_url(targets[0]):
                continue
            url, via = targets[0], {"via": "link.wtturl.cn"}
        # A wrapped media link can carry a signed query even when not equal to currentSrc.
        if _VIDEO_HOST.search(url):
            continue
        if _VIDEO_HOST.search(snippet):
            snippet = ""
        if (kind, url, snippet) in seen:
            continue
        seen.add((kind, url, snippet))
        title = row.get("title", "")
        if not isinstance(title, str) or title.strip().lower() == "autolink" or _VIDEO_HOST.search(title):
            title = ""
        if (kind != "reference" and isinstance(row.get("context"), str) and row["context"].strip()
                and not _VIDEO_HOST.search(row["context"])):
            via["context"] = row["context"].strip()[:1000]
        yield dict(kind=kind, title=title, url=url, snippet=snippet, **via)


_MIME = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
         "image/webp": ".webp", "video/mp4": ".mp4", "video/webm": ".webm"}


def _cached_resources(db, media):
    """Match opaque currentSrc hashes to exactly one resource on this main document."""
    wanted = {}
    for item in media:
        if item["source"] not in ("same_origin", "cross_origin"):
            continue
        item["downloadable"] = False
        key = item.get("media_id")
        if not item.get("unavailable") and isinstance(key, str) and re.fullmatch("[a-f0-9]{64}", key):
            wanted.setdefault(key, []).append(item)
    if not wanted:
        return {}
    for group in wanted.values():
        for item in group:
            item["unavailable"] = "resource_unavailable"
    try:
        tree = db._call("Page.getResourceTree", timeout=8)["result"]["frameTree"]
        frame = tree["frame"]
        fid, loader = frame["id"], frame["loaderId"]
        if not fid or not loader or frame.get("parentId"):
            return {}
        matches = {}
        for resource in tree["resources"]:  # Never recurse into childFrames.
            url = resource["url"]
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                continue
            key = hashlib.sha256(url.encode("utf-8")).hexdigest()
            if key in wanted:
                matches.setdefault(key, []).append(resource)
    except CancelledError:
        raise
    except (CDPError, KeyError, TypeError, ValueError, AttributeError):
        return {}
    found = {}
    for key, group in wanted.items():
        entries = matches.get(key, [])
        if not entries:
            continue
        if len(group) != 1 or len(entries) != 1:
            for item in group:
                item["unavailable"] = "ambiguous_media"
            continue
        entry, item = entries[0], group[0]
        mime = entry.get("mimeType")
        size = entry.get("contentSize")
        kind = item["kind"]
        if (not _http_url(entry["url"]) or entry.get("failed") or entry.get("canceled")
                or type(size) is not int or size <= 0 or not isinstance(mime, str)
                or mime not in _MIME or not mime.startswith(kind + "/")
                or entry.get("type") != ("Image" if kind == "image" else "Media")):
            continue
        item.pop("unavailable")
        item["downloadable"] = True
        found[item["index"]] = (fid, loader, entry["url"], size, _MIME[mime])
    return found


def _inspect(db, conversation_id, answer_id, expand=False):
    result = _read(db, conversation_id, answer_id, expand=expand)
    if result.get("error"):
        return dict(rich_status=result["error"], source_status="unavailable",
                    sources=[], media=[]), {}
    media = [dict(item) for item in result["media"]]
    handles = _cached_resources(db, media)
    sources = list(_sources(result.get("sources", [])))
    status = ("citations" if any(s["kind"] == "citation" for s in sources)
              else "references" if any(s["kind"] == "reference" for s in sources)
              else "links_only" if sources else "none_visible")
    panel = result.get("panel")
    extra = {}
    if (isinstance(panel, dict) and type(panel.get("restored")) is bool
            and all(type(panel.get(k)) is int and panel[k] >= 0 for k in ("reported", "visible", "opened"))
            and panel["reported"]):
        extra["reference_panel"] = {k: panel[k] for k in ("reported", "visible", "opened", "restored")}
    return dict(rich_status="ok", source_status=status, sources=sources,
                retrieved_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                media=media, **extra), handles


def collect_rich(db, conversation_id, answer_id, expand=False):
    """Return only evidence visible at this message, without navigating or saving."""
    result, _ = _inspect(db, conversation_id, answer_id, expand=expand)
    for item in result["media"]:
        item.pop("_slot", None)
    return result


def _cached_payload(db, cid, aid, item, handle, remaining, check_cancel):
    fid, _, url, size, ext = handle
    if size > remaining:
        return {"error": "too_large"}
    # Do not reconstruct a URL from arguments or fall back to a network request.
    # Check both the loaded document and the visible message around the CDP read.
    def unchanged():
        current, handles = _inspect(db, cid, aid)
        return handles.get(item["index"]) == handle and item in current["media"]

    try:
        # Page.getResourceContent needs the Page domain enabled for this CDP session.
        db._call("Page.enable", timeout=8)
        if not unchanged():
            return {"error": "media_changed"}
        check_cancel()
        payload = db._call("Page.getResourceContent", {"frameId": fid, "url": url},
                           timeout=30)["result"]
        check_cancel()
        if payload.get("base64Encoded") is not True:
            return {"error": "resource_unavailable"}
        if not unchanged():
            return {"error": "media_changed"}
        return dict(info=item, size=size, encoded=payload.get("content"), expected_ext=ext)
    except CancelledError:
        raise
    except (CDPError, KeyError, TypeError, AttributeError):
        return {"error": "resource_unavailable"}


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
    if payload.get("expected_ext", ext) != ext:
        raise ValueError("mime_mismatch")
    return data, ext


def _preview_video(db, cid, aid, item, check_cancel):
    """Ask the client to mount its inline preview by hovering the verified video tile."""
    n = item["index"]
    slot = item.get("_slot")
    if type(slot) is not int or slot < 0:
        return None
    result = _read(db, cid, aid, n, slot=slot)
    hover = result.get("hover")
    if not isinstance(hover, dict) or any(type(hover.get(k)) is not int for k in ("x", "y")):
        return None
    if db.current_conversation().get("conversation_id") != cid:
        return None
    check_cancel()
    db._call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": hover["x"], "y": hover["y"]},
             timeout=5)
    for _ in range(25):
        check_cancel()
        time.sleep(0.3)
        current, handles = _inspect(db, cid, aid)
        if current["rich_status"] != "ok":
            return None
        row = next((m for m in current["media"] if m["index"] == n and m["kind"] == "video"), None)
        if row and row.get("_slot") != slot:
            return None
        if row and row.get("downloadable"):
            return row, handles
    return None


def save_media(db, conversation_id, answer_id, dest="", index=0,
               max_bytes=DEFAULT_MEDIA_BYTES, cancel_check=None, kind_filter=None, reuse=False,
               on_count=None):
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
    rich, handles = _inspect(db, conversation_id, answer_id)
    selected = [m for m in rich["media"] if (not index or m["index"] == index)
                and (kind_filter is None or m["kind"] == kind_filter)]
    if on_count and len(selected) < on_count(len(selected)):
        failures.append(dict(index=index, reason="incomplete_media"))
        return finish()
    if not selected:
        reason = rich["rich_status"] if rich["rich_status"] != "ok" else "media_not_visible"
        failures.append(dict(index=index, reason=reason))
        return finish()
    directory = os.path.abspath(os.path.expanduser(dest or os.path.join(
        "~", "Doubao", "media", conversation_id)))
    remaining = max_bytes
    attempted = set()
    for item in selected:
        check_cancel()
        number, kind = item["index"], item["kind"]
        if item.get("unavailable") == "preview_required" and remaining > 0:
            preview = _preview_video(db, conversation_id, answer_id, item, check_cancel)
            if preview:
                item, handles = preview
        if not item["downloadable"] or remaining <= 0:
            reason = item.get("unavailable", item["source"]) if not item["downloadable"] else "too_large"
            failures.append(dict(index=number, reason=reason))
            continue
        if item["source"] == "client_video":
            key = item.get("media_id")
            if (kind != "video" or not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key)
                    or key in attempted):
                failures.append(dict(index=number, reason="ambiguous_media"))
                continue
            attempted.add(key)
        if number in handles:
            payload = _cached_payload(db, conversation_id, answer_id, item, handles[number],
                                      remaining, check_cancel)
        else:
            payload = _read(db, conversation_id, answer_id, number, remaining,
                            item.get("media_id"), item.get("_slot"))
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
            destination = os.path.join(directory, f"{kind}-{number}{ext}")
            path = save_unique(destination, data, reuse_identical=True) if reuse else save_unique(destination, data)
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
