"""Web UI for browsing WeCom chat data.

Usage: python -m wecom_reader.web --db-dir E:/WXWork/<account_id>/Data
"""

import json
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime

from flask import Flask, Response, abort, render_template_string, request, send_from_directory

from .reader import WeComReader

app = Flask(__name__)
reader: WeComReader = None
media_archive_root: str = None
media_cache_root: str = None


def safe_jsonify(data):
    """JSON response that handles bytes, datetime, etc."""

    def _default(obj):
        if isinstance(obj, bytes):
            try:
                return obj.decode("utf-8", errors="replace")
            except Exception:
                return obj.hex()
        if isinstance(obj, datetime):
            return obj.isoformat()
        if hasattr(obj, "__dict__"):
            return str(obj)
        return str(obj)

    return Response(
        json.dumps(data, ensure_ascii=False, default=_default),
        mimetype="application/json",
    )

HTML_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>企微聊天记录查看器</title>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif; background: #f0f2f5; height: 100vh; overflow: hidden; }
.app { display: flex; height: 100vh; }

/* Left sidebar - session list */
.sidebar { width: 320px; background: #fff; border-right: 1px solid #e8e8e8; display: flex; flex-direction: column; }
.sidebar-header { padding: 16px; border-bottom: 1px solid #e8e8e8; }
.sidebar-header h2 { font-size: 16px; color: #333; margin-bottom: 8px; }
.sidebar-header input { width: 100%; padding: 8px 12px; border: 1px solid #d9d9d9; border-radius: 6px; font-size: 14px; outline: none; }
.sidebar-header input:focus { border-color: #1890ff; }
.sidebar-header select { width: 100%; margin-top: 8px; padding: 7px 10px; border: 1px solid #d9d9d9; border-radius: 6px; background: #fff; color: #444; font-size: 13px; }
.session-count { padding: 4px 16px; font-size: 12px; color: #999; background: #fafafa; border-bottom: 1px solid #f0f0f0; }
.session-list { flex: 1; overflow-y: auto; }
.session-item { padding: 12px 16px; border-bottom: 1px solid #f0f0f0; cursor: pointer; transition: background 0.15s; }
.session-item:hover { background: #f5f5f5; }
.session-item.active { background: #e6f7ff; border-left: 3px solid #1890ff; }
.session-name { font-size: 14px; color: #333; font-weight: 500; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.session-meta { display: flex; justify-content: space-between; margin-top: 4px; }
.session-type { font-size: 11px; color: #999; background: #f0f0f0; padding: 1px 6px; border-radius: 3px; }
.session-type.internal_group { color: #237804; background: #f6ffed; }
.session-type.external_group { color: #ad6800; background: #fffbe6; }
.session-type.colleague { color: #0958d9; background: #e6f4ff; }
.session-type.customer { color: #c41d7f; background: #fff0f6; }
.session-time { font-size: 11px; color: #bbb; }
.session-preview { display: block; box-sizing: border-box; width: 100%; height: 17px; max-height: 17px; margin-top: 5px; color: #8c8c8c; font-size: 12px; line-height: 17px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

/* Right panel - messages */
.main { flex: 1; display: flex; flex-direction: column; background: #f0f2f5; }
.chat-header { padding: 16px 20px; background: #fff; border-bottom: 1px solid #e8e8e8; display: flex; align-items: center; gap: 12px; }
.chat-header h3 { font-size: 15px; color: #333; }
.chat-header .badge { font-size: 11px; color: #999; background: #f0f0f0; padding: 2px 8px; border-radius: 4px; }
.message-area { flex: 1; overflow-y: auto; padding: 16px 20px; display: flex; flex-direction: column; gap: 12px; }
.msg { max-width: 70%; min-width: 0; display: flex; flex-direction: column; }
.msg.sent { align-self: flex-end; }
.msg.received { align-self: flex-start; }
.msg-sender { font-size: 12px; color: #999; margin-bottom: 4px; }
.msg-bubble { min-width: 0; padding: 10px 14px; border-radius: 8px; font-size: 14px; line-height: 1.5; word-break: break-word; white-space: pre-wrap; }
.msg.sent .msg-bubble { background: #95ec69; color: #333; border-bottom-right-radius: 2px; }
.msg.received .msg-bubble { background: #fff; color: #333; border-bottom-left-radius: 2px; box-shadow: 0 1px 2px rgba(0,0,0,0.06); }
.reply-quote { margin-bottom: 7px; padding: 5px 8px; border-left: 3px solid #c9cdd3; border-radius: 3px; background: rgba(0,0,0,0.045); color: #777; font-size: 12px; white-space: pre-wrap; }
.mention { color: #1677ff; font-weight: 500; }
.msg-time { font-size: 11px; color: #bbb; margin-top: 4px; }
.msg.sent .msg-time { text-align: right; }
.msg-type-tag { font-size: 10px; color: #fff; background: #1890ff; padding: 1px 5px; border-radius: 3px; margin-left: 6px; }
.msg-type-tag.image { background: #722ed1; }
.msg-type-tag.voice { background: #fa8c16; }
.msg-type-tag.file { background: #13c2c2; }
.msg-type-tag.merged { background: #eb2f96; }
.msg-type-tag.system { background: #999; }
.media-image { display: block; max-width: min(420px, 100%); max-height: 420px; margin-top: 8px; border-radius: 6px; cursor: zoom-in; }
.media-video { display: block; width: min(480px, 100%); max-height: 420px; margin-top: 8px; border-radius: 6px; background: #111; }
.media-audio { display: block; box-sizing: border-box; flex: none; width: 320px; max-width: min(360px, calc(100vw - 300px)); min-width: min(280px, calc(100vw - 300px)); height: 40px; margin-top: 8px; }
.media-link { display: block; margin-top: 8px; color: #1677ff; text-decoration: none; word-break: break-all; }
.media-missing { display: block; margin-top: 8px; color: #999; font-size: 12px; }
.custom-emoji-image { display: block; width: auto; height: auto; max-width: 220px; max-height: 220px; margin-top: 6px; object-fit: contain; }
.custom-emoji-fallback { display: none; margin-top: 6px; color: #1677ff; font-size: 12px; }
.voice-transcript { margin-top: 8px; padding: 7px 9px; border-left: 2px solid #fa8c16; background: rgba(0,0,0,0.025); color: #666; font-size: 13px; white-space: pre-wrap; }
.voice-transcript.pending { color: #999; }
.voice-transcript.error { color: #c00; }

/* Empty state */
.empty-state { display: flex; align-items: center; justify-content: center; height: 100%; color: #999; font-size: 15px; }
.loading { text-align: center; padding: 20px; color: #999; }
.load-more { text-align: center; padding: 12px; }
.load-more button { padding: 6px 20px; background: #fff; border: 1px solid #d9d9d9; border-radius: 4px; cursor: pointer; font-size: 13px; color: #666; }
.load-more button:hover { border-color: #1890ff; color: #1890ff; }
</style>
</head>
<body>
<div class="app">
  <div class="sidebar">
    <div class="sidebar-header">
      <h2>企微聊天记录</h2>
      <input type="text" id="searchInput" placeholder="搜索会话..." oninput="debounceSearch()">
      <select id="categoryFilter" onchange="changeCategoryFilter()">
        <option value="">全部会话</option>
        <option value="internal_group">内部群</option>
        <option value="external_group">外部群</option>
        <option value="colleague">企微同事</option>
        <option value="customer">微信客户</option>
      </select>
      <button onclick="refreshData()" style="margin-top:8px;padding:6px 12px;background:#1890ff;color:#fff;border:none;border-radius:4px;cursor:pointer;font-size:12px;width:100%">刷新数据</button>
    </div>
    <div class="session-count" id="sessionCount">加载中...</div>
    <div class="session-list" id="sessionList"></div>
  </div>
  <div class="main">
    <div class="empty-state" id="emptyState">← 选择一个会话查看消息</div>
    <div id="chatView" style="display:none; flex:1; flex-direction:column; height:100%;">
      <div class="chat-header">
        <h3 id="chatTitle">-</h3>
        <span class="badge" id="chatBadge">-</span>
      </div>
      <div class="message-area" id="messageArea"></div>
    </div>
  </div>
</div>
<script>
let currentSession = null;
let currentOffset = 0;
let searchTimer = null;
let currentNewestMessageId = null;
let currentNewestFingerprint = null;
let currentSessionCategoryFilter = '';
let currentSessionCategoryLabel = '';
let livePollBusy = false;
let currentSessionViewToken = 0;
let openingSessionScrollUntil = 0;

function debounceSearch() {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => loadSessions(document.getElementById('searchInput').value), 300);
}

function changeCategoryFilter() {
  currentSessionCategoryFilter = document.getElementById('categoryFilter').value;
  loadSessions(document.getElementById('searchInput').value);
}

async function loadSessions(keyword = '') {
  const params = new URLSearchParams({limit: 500});
  if (keyword) params.set('keyword', keyword);
  if (currentSessionCategoryFilter) params.set('category', currentSessionCategoryFilter);
  const resp = await fetch('/api/sessions?' + params);
  const data = await resp.json();
  const list = document.getElementById('sessionList');
  const count = document.getElementById('sessionCount');
  count.textContent = `${data.count} 个会话`;
  list.innerHTML = data.sessions.map(s => {
    const prefix = s.type === 'group' && s.last_message_sender ? s.last_message_sender + ': ' : '';
    const preview = prefix + (s.last_message_preview || '');
    return `
    <div class="session-item ${currentSession === s.id ? 'active' : ''}" data-id="${escapeHtml(s.id)}" onclick="selectSession('${escapeJsString(s.id)}', '${escapeJsString(s.name)}', '${escapeJsString(s.type)}', '${escapeJsString(s.category_label)}')">
      <div class="session-name">${escapeHtml(s.name) || s.id}</div>
      <div class="session-meta">
        <span class="session-type ${escapeHtml(s.category || s.type)}">${escapeHtml(s.category_label || typeLabel(s.type))}</span>
        <span class="session-time">${s.last_message_time ? formatTime(s.last_message_time) : ''}</span>
      </div>
      ${preview ? `<div class="session-preview" title="${escapeHtml(preview)}">${escapeHtml(preview)}</div>` : ''}
    </div>
    `;
  }).join('');
}

function typeLabel(t, categoryLabel = '') {
  if (categoryLabel) return categoryLabel;
  return {group:'群聊',single:'单聊',wechat_contact:'微信',app:'应用',system:'系统',other:'其他'}[t]||t;
}

function formatTime(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  const now = new Date();
  if (d.toDateString() === now.toDateString()) return d.toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'});
  return d.toLocaleDateString('zh-CN',{month:'2-digit',day:'2-digit'})+' '+d.toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'});
}

function escapeHtml(s) { const d=document.createElement('div'); d.textContent=s||''; return d.innerHTML; }
function escapeJsString(s) { return String(s||'').replace(/\\/g,'\\\\').replace(/'/g,"\\'").replace(/\r/g,'\\r').replace(/\n/g,'\\n'); }
function renderMessageText(content, mentions) {
  let html = escapeHtml(content);
  for (const mention of (mentions || [])) {
    const token = escapeHtml('@' + (mention.name || ''));
    if (token && token !== '@') html = html.split(token).join(`<span class="mention">${token}</span>`);
  }
  return html;
}

function mediaUrl(path, storage) {
  return '/media/' + (storage || 'archive') + '/' + path.split('/').map(encodeURIComponent).join('/');
}

function renderAttachments(attachments) {
  return (attachments || []).map(a => {
    const label = escapeHtml(a.name || (a.kind === 'image' ? '图片' : a.kind === 'video' ? '视频' : a.kind === 'voice' ? '语音' : '文件'));
    if (!a.available || !a.path) return `<span class="media-missing">${label}（本机缓存中不存在）</span>`;
    const url = mediaUrl(a.path, a.storage);
    if (a.kind === 'image') return `<a href="${url}" target="_blank"><img class="media-image" src="${url}" loading="lazy" alt="${label}"></a>`;
    if (a.kind === 'video') return `<video class="media-video" controls preload="metadata" src="${url}"></video>`;
    if (a.kind === 'voice') {
      const playableUrl = a.playback_path ? mediaUrl(a.playback_path, 'archive') : url;
      return `<audio class="media-audio" controls preload="metadata" src="${playableUrl}"></audio>`;
    }
    return `<a class="media-link" href="${url}" target="_blank">📎 ${label}</a>`;
  }).join('');
}

function renderCustomEmoji(url) {
  if (!url) return '';
  const safeUrl = escapeHtml(url);
  return `<a class="custom-emoji-link" href="${safeUrl}" target="_blank" rel="noopener noreferrer">
    <img class="custom-emoji-image" src="${safeUrl}" alt="自定义表情" loading="lazy" referrerpolicy="no-referrer"
      onerror="this.style.display='none';this.nextElementSibling.style.display='inline-block'">
    <span class="custom-emoji-fallback">自定义表情图片暂时无法加载，点击打开原图</span>
  </a>`;
}

function renderVoiceTranscript(m) {
  if (!m.voice_transcript_status && !m.voice_transcript) return '';
  if (m.voice_transcript_status === 'pending' || m.voice_transcript_status === 'processing')
    return '<div class="voice-transcript pending">语音已保存，本机正在转写…</div>';
  if (m.voice_transcript_status === 'error')
    return `<div class="voice-transcript error">本机转写失败：${escapeHtml(m.voice_transcript_error || '请检查 Whisper 模型和语音格式')}</div>`;
  if (m.voice_transcript_status === 'disabled' && !m.voice_transcript) return '';
  return `<div class="voice-transcript">语音转文字：${escapeHtml(m.voice_transcript || '未识别到语音内容')}</div>`;
}

function messageFingerprint(m) {
  return JSON.stringify({id:m.message_id, content:m.content, attachments:m.attachments, transcript:m.voice_transcript, status:m.voice_transcript_status});
}

function scrollChatToBottom(sessionId, viewToken) {
  if (currentSession !== sessionId || currentSessionViewToken !== viewToken) return;
  const area = document.getElementById('messageArea');
  area.scrollTop = area.scrollHeight;
}

function scheduleChatToBottom(sessionId, viewToken) {
  requestAnimationFrame(() => {
    scrollChatToBottom(sessionId, viewToken);
    requestAnimationFrame(() => scrollChatToBottom(sessionId, viewToken));
  });
}

function pinChatForMediaLoads(area, sessionId, viewToken) {
  const pinIfOpening = () => {
    if (Date.now() <= openingSessionScrollUntil) scheduleChatToBottom(sessionId, viewToken);
  };
  area.querySelectorAll('.media-image, .media-video').forEach(media => {
    const eventName = media.tagName === 'VIDEO' ? 'loadedmetadata' : 'load';
    if (media.tagName === 'IMG' && media.complete) {
      if (media.naturalWidth > 0) pinIfOpening();
    } else if (media.tagName === 'VIDEO' && media.readyState >= 1) {
      pinIfOpening();
    } else {
      media.addEventListener(eventName, pinIfOpening, {once: true});
    }
  });
}

async function selectSession(id, name, type, categoryLabel = '') {
  currentSession = id;
  currentSessionViewToken += 1;
  const viewToken = currentSessionViewToken;
  openingSessionScrollUntil = Date.now() + 10000;
  currentSessionCategoryLabel = categoryLabel;
  currentOffset = 0;
  currentNewestMessageId = null;
  document.querySelectorAll('.session-item').forEach(el => el.classList.toggle('active', el.dataset.id===id));
  document.getElementById('emptyState').style.display = 'none';
  const cv = document.getElementById('chatView');
  cv.style.display = 'flex';
  document.getElementById('chatTitle').textContent = name || id;
  document.getElementById('chatBadge').textContent = typeLabel(type, categoryLabel) + ' · ' + id;
  const area = document.getElementById('messageArea');
  if (!area.dataset.manualScrollGuard) {
    const stopOpeningPin = () => { openingSessionScrollUntil = 0; };
    area.addEventListener('wheel', event => {
      if (event.deltaY < 0) stopOpeningPin();
    }, {passive: true});
    area.addEventListener('touchstart', stopOpeningPin, {passive: true});
    area.addEventListener('pointerdown', stopOpeningPin, {passive: true});
    area.dataset.manualScrollGuard = 'true';
  }
  area.innerHTML = '<div class="loading">加载中...</div>';
  await loadMessages(id, true);
}

async function loadMessages(sessionId, reset=false) {
  const viewToken = currentSessionViewToken;
  if (reset) currentOffset = 0;
  const params = new URLSearchParams({session_id: sessionId, limit: 50, offset: currentOffset});
  const resp = await fetch('/api/messages?' + params);
  const data = await resp.json();
  if (sessionId !== currentSession || viewToken !== currentSessionViewToken) return;
  const area = document.getElementById('messageArea');
  if (reset) area.innerHTML = '';
  const html = data.messages.map(m => {
    const isSend = false; // WeCom doesn't expose self_id easily, treat all as received
    const sender = m.sender_name || (m.sender_id != null ? String(m.sender_id) : '');
    const content = m.content || '';
    const quote = m.reply_quote ? `<div class="reply-quote">${escapeHtml(m.reply_quote)}</div>` : '';
    const attachments = renderAttachments(m.attachments);
    const tname = m.type_name || '';
    const typeClass = {image:'image',voice:'voice','image/file':'file',status:'system',meeting:'system',call:'system',app_message:'file',merged_forward:'merged',custom_emoji:'image'}[tname]||'';
    const typeText = {merged_forward:'合并转发',custom_emoji:'自定义表情'}[tname] || tname;
    const tag = tname && tname!=='text' && !tname.startsWith('type_') ? `<span class="msg-type-tag ${typeClass}">${escapeHtml(typeText)}</span>` : '';
    return `<div class="msg ${isSend?'sent':'received'}">
      ${!isSend && sender ? `<div class="msg-sender">${escapeHtml(sender)}</div>` : ''}
      <div class="msg-bubble">${quote}${renderMessageText(content, m.mentions) || '<i style="color:#bbb">[空消息]</i>'}${tag}${renderCustomEmoji(m.custom_emoji_url)}${attachments}${renderVoiceTranscript(m)}</div>
      <div class="msg-time">${formatTime(m.send_time)}</div>
    </div>`;
  }).join('');
  if (data.messages.length === 0 && currentOffset === 0) {
    area.innerHTML = '<div class="loading">暂无消息</div>';
  } else {
    if (currentOffset === 0) area.innerHTML = html;
    else area.insertAdjacentHTML('afterbegin', html);
    if (data.messages.length >= 50) {
      let lb = area.querySelector('.load-more');
      if (!lb) { area.insertAdjacentHTML('afterbegin','<div class="load-more"><button onclick="loadMore()">加载更多</button></div>'); }
    }
  }
  if (reset) {
    scheduleChatToBottom(sessionId, viewToken);
    pinChatForMediaLoads(area, sessionId, viewToken);
  }
  if (currentOffset === 0 && data.messages.length) {
    const newest = data.messages[data.messages.length - 1];
    currentNewestMessageId = newest.message_id;
    currentNewestFingerprint = messageFingerprint(newest);
  }
  currentOffset += data.messages.length;
}

function loadMore() {
  if (currentSession) loadMessages(currentSession, false);
}

async function pollLiveUpdates() {
  if (livePollBusy || document.hidden) return;
  livePollBusy = true;
  try {
    const search = document.getElementById('searchInput').value;
    if (!search) await loadSessions();
    if (!currentSession || currentOffset > 50) return;
    const params = new URLSearchParams({session_id: currentSession, limit: 50, offset: 0});
    const resp = await fetch('/api/messages?' + params, {cache: 'no-store'});
    const data = await resp.json();
    const latestMessage = data.messages.length ? data.messages[data.messages.length - 1] : null;
    const newest = latestMessage ? latestMessage.message_id : null;
    const fingerprint = latestMessage ? messageFingerprint(latestMessage) : null;
    if (newest !== currentNewestMessageId || fingerprint !== currentNewestFingerprint) await loadMessages(currentSession, true);
  } catch (e) {
    // A refresh can briefly overlap a host-side atomic database replacement.
    // Keep polling on the next tick instead of interrupting the chat view.
  } finally {
    livePollBusy = false;
  }
}

async function refreshData() {
  const btn = event.target;
  btn.textContent = '解密中...';
  btn.disabled = true;
  try {
    const resp = await fetch('/api/refresh', {method: 'POST'});
    const data = await resp.json();
    if (data.success) {
      btn.textContent = '刷新成功';
      await loadSessions();
      if (currentSession) await selectSession(currentSession, document.getElementById('chatTitle').textContent, '', currentSessionCategoryLabel);
    } else {
      btn.textContent = '刷新失败: ' + (data.error || '');
    }
  } catch(e) {
    btn.textContent = '刷新失败';
  }
  setTimeout(() => { btn.textContent = '刷新数据'; btn.disabled = false; }, 2000);
}

loadSessions();
setInterval(pollLiveUpdates, 1000);
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(HTML_TEMPLATE)


@app.route("/media/<path:relative_path>")
def serve_media(relative_path):
    parts = relative_path.split("/", 1)
    if len(parts) != 2:
        abort(404)
    storage, path = parts
    root = media_archive_root if storage == "archive" else media_cache_root if storage == "cache" else None
    if not root:
        abort(404)
    return send_from_directory(root, path, conditional=True)


@app.route("/api/sessions")
def api_sessions():
    keyword = request.args.get("keyword")
    limit = int(request.args.get("limit", 200))
    category = request.args.get("category")
    sessions = reader.list_sessions(limit=limit, keyword=keyword, session_category=category)
    return safe_jsonify({"count": len(sessions), "sessions": sessions})


@app.route("/api/messages")
def api_messages():
    session_id = request.args.get("session_id")
    if not session_id:
        return safe_jsonify({"error": "session_id required"}), 400
    limit = int(request.args.get("limit", 50))
    offset = int(request.args.get("offset", 0))
    messages = reader.get_messages(session_id, limit=limit, offset=offset)
    return safe_jsonify({"count": len(messages), "messages": messages})


@app.route("/api/search")
def api_search():
    keyword = request.args.get("q", "")
    session_id = request.args.get("session_id")
    limit = int(request.args.get("limit", 50))
    results = reader.search_messages(keyword, conversation_id=session_id, limit=limit)
    return safe_jsonify({"count": len(results), "results": results})


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    """Re-decrypt databases to get latest data."""
    try:
        result = reader.init(verbose=False)
        return safe_jsonify(result)
    except Exception as e:
        return safe_jsonify({"success": False, "error": str(e)})


def main():
    import argparse
    parser = argparse.ArgumentParser(description="WeCom chat web viewer")
    parser.add_argument("--db-dir", required=True, help="WeCom data directory")
    parser.add_argument("--decrypted-dir", default="wxwork_decrypted", help="Decrypted DB directory")
    parser.add_argument("--media-dir", default=os.environ.get("WECOM_MEDIA_DIR"), help="WeCom Cache directory for local media")
    parser.add_argument("--media-archive-dir", default=os.environ.get("WECOM_MEDIA_ARCHIVE_DIR"), help="Persistent archive for cached attachments and transcripts")
    parser.add_argument("--port", type=int, default=8765, help="Web server port")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address")
    args = parser.parse_args()

    global reader
    global media_archive_root
    global media_cache_root
    media_archive_root = os.path.abspath(args.media_archive_dir or os.path.join(args.decrypted_dir, "media_archive"))
    media_cache_root = os.path.abspath(args.media_dir) if args.media_dir else None
    reader = WeComReader(
        db_dir=args.db_dir,
        decrypted_dir=args.decrypted_dir,
        media_dir=media_cache_root,
        media_archive_dir=media_archive_root,
    )

    sync_interval = max(15, int(os.environ.get("WECOM_MEDIA_SYNC_INTERVAL", "60")))
    sync_lookback = max(1, int(os.environ.get("WECOM_MEDIA_SYNC_LOOKBACK_HOURS", "48")))

    def media_sync_worker():
        while True:
            try:
                archived = reader.sync_cached_media(lookback_hours=sync_lookback)
                print(f"[*] Media cache scan complete, {archived} cached attachments checked")
            except Exception as exc:
                print(f"[!] Media cache scan failed: {exc}")
            time.sleep(sync_interval)

    threading.Thread(target=media_sync_worker, name="wecom-media-sync", daemon=True).start()
    print(f"[*] Decrypted data: {args.decrypted_dir}")
    print(f"[*] Media archive: {media_archive_root}")
    print(f"[*] Starting web UI on http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=False)


if __name__ == "__main__":
    main()
