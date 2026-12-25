"""Export a complete decrypted WeCom dataset as JSON plus classified media."""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from ..db.message import (
    MSG_TYPES,
    _custom_emoji_url,
    _extract_protobuf_text,
    _format_merged_forward,
    _parse_content,
)
from ..reader import WeComReader


MESSAGE_TABLES = ("message_table", "message_small_table", "kf_message_tableV1")
MEDIA_KINDS = ("image", "video", "voice", "file")


def _json_safe(value: Any) -> Any:
    """Keep SQLite values lossless while making them JSON serializable."""
    if isinstance(value, memoryview):
        value = value.tobytes()
    if isinstance(value, (bytes, bytearray)):
        return {
            "__type__": "bytes",
            "base64": base64.b64encode(bytes(value)).decode("ascii"),
        }
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _plain_text(value: Any) -> str:
    """Decode a SQLite TEXT value even when the column contains bad UTF-8."""
    if isinstance(value, dict) and value.get("__type__") == "bytes":
        try:
            return base64.b64decode(value.get("base64", "")).decode("utf-8", "replace")
        except Exception:
            return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        try:
            return bytes(value).decode("utf-8", "replace")
        except Exception:
            return ""
    return str(value or "")


def _safe_name(value: str, fallback: str = "attachment.bin") -> str:
    value = os.path.basename(str(value or fallback).replace("\\", "/"))
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    return (value or fallback)[:160]


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone())


def _iso_timestamp(value: Any) -> Optional[str]:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if not number:
        return None
    # WeCom stores seconds. A few installations have millisecond timestamps.
    if number > 10_000_000_000:
        number //= 1000
    try:
        return datetime.fromtimestamp(number, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _iter_rows(conn: sqlite3.Connection, table: str) -> Iterable[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    return conn.execute(f'SELECT * FROM "{table}"')


def _load_raw_messages(message_db: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(message_db)
    conn.text_factory = bytes
    conn.row_factory = sqlite3.Row
    try:
        rows: list[dict[str, Any]] = []
        for table in MESSAGE_TABLES:
            if not _table_exists(conn, table):
                continue
            for row in conn.execute(f'SELECT * FROM "{table}"'):
                raw = {key: _json_safe(row[key]) for key in row.keys()}
                raw["_source_table"] = table
                rows.append(raw)
        rows.sort(key=lambda item: (
            int(item.get("send_time") or 0),
            int(item.get("sequence") or 0),
            int(item.get("message_id") or 0),
        ))
        return rows
    finally:
        conn.close()


def _load_sessions(session_db: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(session_db)
    conn.text_factory = bytes
    conn.row_factory = sqlite3.Row
    try:
        if not _table_exists(conn, "conversation_table"):
            return []
        return [
            {key: _json_safe(row[key]) for key in row.keys()}
            for row in conn.execute('SELECT * FROM "conversation_table"')
        ]
    finally:
        conn.close()


def _load_contacts(user_db: str) -> dict[str, list[dict[str, Any]]]:
    conn = sqlite3.connect(user_db)
    conn.text_factory = bytes
    conn.row_factory = sqlite3.Row
    try:
        result: dict[str, list[dict[str, Any]]] = {}
        for table in ("user_table", "external_user_relation_v3", "wx_friend", "wechat_contactV1"):
            if not _table_exists(conn, table):
                continue
            result[table] = [
                {key: _json_safe(row[key]) for key in row.keys()}
                for row in conn.execute(f'SELECT * FROM "{table}"')
            ]
        return result
    finally:
        conn.close()


def _media_kind(row: sqlite3.Row) -> str:
    name = _plain_text(row["name"]).casefold()
    message_type = int(row["message_type"] or 0)
    if message_type == 3 or name.endswith((".mp4", ".mov", ".avi", ".mkv", ".webm")):
        return "video"
    if message_type == 2 or name.endswith((".silk", ".wav", ".amr", ".mp3", ".m4a")):
        return "voice"
    if message_type == 1 or name.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")):
        return "image"
    return "file"


def _media_download_hints(*raw_values: Any) -> dict[str, list[str]]:
    """Extract URLs and opaque media tokens preserved in local message fields."""
    candidates: list[str] = []
    for raw in raw_values:
        if isinstance(raw, memoryview):
            raw = raw.tobytes()
        if isinstance(raw, (bytes, bytearray)):
            candidates.extend(_extract_protobuf_text(bytes(raw)) or [])
        elif isinstance(raw, str):
            candidates.append(raw)
    urls = list(dict.fromkeys(
        value.strip() for value in candidates
        if value.strip().startswith(("https://", "http://"))
    ))
    file_tokens = list(dict.fromkeys(
        value.strip() for value in candidates
        if value.strip().startswith("v1_") and len(value.strip()) > 3
    ))
    return {"urls": urls, "file_tokens": file_tokens}


def _load_message_media_hints(message_db: str, message_ids: list[int]) -> dict[int, dict[str, list[str]]]:
    """Associate raw message URLs/tokens with the attachment sidecar records."""
    if not message_ids:
        return {}
    conn = sqlite3.connect(message_db)
    result: dict[int, dict[str, list[str]]] = {}
    try:
        tables = [
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ("
                + ",".join("?" for _ in MESSAGE_TABLES) + ")",
                MESSAGE_TABLES,
            )
        ]
        for start in range(0, len(message_ids), 800):
            batch = message_ids[start : start + 800]
            placeholders = ",".join("?" for _ in batch)
            for table in tables:
                query = f'SELECT message_id, content FROM "{table}" WHERE message_id IN ({placeholders})'
                for message_id, content in conn.execute(query, batch):
                    hints = _media_download_hints(content)
                    if not hints["urls"] and not hints["file_tokens"]:
                        continue
                    existing = result.setdefault(int(message_id), {"urls": [], "file_tokens": []})
                    existing["urls"] = list(dict.fromkeys(existing["urls"] + hints["urls"]))
                    existing["file_tokens"] = list(dict.fromkeys(existing["file_tokens"] + hints["file_tokens"]))
    finally:
        conn.close()
    return result


def _export_file_row(
    row: sqlite3.Row,
    reader: WeComReader,
    export_root: str,
    source_to_path: dict[str, str],
    stats: dict[str, Any],
    download_hints: Optional[dict[str, list[str]]] = None,
) -> dict[str, Any]:
    kind = _media_kind(row)
    # The exporter opens file.db with text_factory=bytes to preserve malformed
    # TEXT columns. The resolver only needs these three normalized fields.
    source_rel = reader._resolve_media_path({
        "name": _plain_text(row["name"]),
        "message_type": int(row["message_type"] or 0),
        "size": int(row["size"] or 0),
    })
    source_path = (
        os.path.join(reader.media_dir, *source_rel.split("/"))
        if source_rel and reader.media_dir else None
    )
    local_path: Optional[str] = None
    storage = "missing"
    if source_rel and source_path and os.path.isfile(source_path):
        local_path = source_to_path.get(source_rel)
        if local_path is None:
            conversation_hash = hashlib.sha1(
                _plain_text(row["conversation_id"]).encode("utf-8")
            ).hexdigest()[:16]
            filename = (
                f"{int(row['message_id'])}_{int(row['file_index'])}_"
                f"{_safe_name(_plain_text(row['name']), kind + '.bin')}"
            )
            local_path = f"media/{kind}/{conversation_hash}/{filename}"
            destination = os.path.join(export_root, *local_path.split("/"))
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            try:
                if not os.path.isfile(destination) or (
                    int(row["size"] or 0)
                    and os.path.getsize(destination) != int(row["size"] or 0)
                ):
                    shutil.copy2(source_path, destination)
                    stats["media_bytes_copied"] += os.path.getsize(destination)
                storage = "cache_copy"
                stats["media_unique_copied"] += 1
            except OSError as exc:
                stats["copy_errors"] += 1
                stats["copy_error_details"].append({"path": source_rel, "error": str(exc)})
                local_path = None
            source_to_path[source_rel] = local_path or ""
        elif local_path:
            storage = "cache_copy"
        if local_path:
            storage = "cache_copy"
    if not local_path:
        stats["media_missing"] += 1

    readable_text_columns = {"name", "conversation_id", "md5", "url"}
    metadata = {
        key: _plain_text(row[key]) if key in readable_text_columns else _json_safe(row[key])
        for key in row.keys()
    }
    metadata.update({
        "kind": kind,
        "cache_path": source_rel,
        "local_path": local_path,
        "storage": storage,
        "available": bool(local_path),
        "download_hints": download_hints or {"urls": [], "file_tokens": []},
    })
    return metadata


def _download_custom_emoji(
    url: str,
    export_root: str,
    cache: dict[str, Optional[str]],
    stats: dict[str, Any],
) -> Optional[str]:
    if url in cache:
        return cache[url]
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    request = urllib.request.Request(url, headers={"User-Agent": "wecom-reader-export/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            content_type = (response.headers.get("Content-Type") or "").split(";", 1)[0].lower()
            if not content_type.startswith("image/"):
                raise ValueError(f"unexpected content type {content_type or 'unknown'}")
            data = response.read(20 * 1024 * 1024 + 1)
        if len(data) > 20 * 1024 * 1024:
            raise ValueError("image exceeds 20 MiB limit")
        extension = mimetypes.guess_extension(content_type) or ".jpg"
        if extension == ".jpe":
            extension = ".jpg"
        rel = f"media/custom_emoji/{digest}{extension}"
        path = os.path.join(export_root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(data)
        cache[url] = rel
        stats["custom_emoji_downloaded"] += 1
        stats["custom_emoji_bytes"] += len(data)
        return rel
    except Exception as exc:
        cache[url] = None
        stats["custom_emoji_failed"] += 1
        stats["custom_emoji_errors"].append({"url": url, "error": str(exc)})
        return None


def export_all(
    output_dir: str,
    decrypted_dir: str = "wxwork_decrypted",
    media_dir: Optional[str] = None,
    download_custom_emoji: bool = True,
    progress: bool = True,
) -> dict[str, Any]:
    """Export all messages, sessions, contacts, attachment metadata and media."""
    message_db = os.path.join(decrypted_dir, "message.db")
    session_db = os.path.join(decrypted_dir, "session.db")
    user_db = os.path.join(decrypted_dir, "user.db")
    file_db = os.path.join(decrypted_dir, "file.db")
    for path in (message_db, session_db, user_db, file_db):
        if not os.path.isfile(path):
            raise FileNotFoundError(path)

    requested_root = os.path.abspath(os.path.expanduser(output_dir))
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    export_root = os.path.join(requested_root, f"export_{timestamp}")
    os.makedirs(export_root, exist_ok=False)
    for directory in ("media/image", "media/video", "media/voice", "media/file", "media/custom_emoji"):
        os.makedirs(os.path.join(export_root, *directory.split("/")), exist_ok=True)

    if media_dir is None:
        media_dir = os.environ.get("WECOM_MEDIA_ROOT") or os.environ.get("WECOM_MEDIA_DIR")
    reader = WeComReader(
        decrypted_dir=decrypted_dir,
        media_dir=media_dir,
        media_archive_dir=os.path.join(export_root, "_voice_work"),
    )
    reader._ensure_user_map()
    session_rows = _load_sessions(session_db)
    session_list = reader.list_sessions(limit=1_000_000)
    session_map = {str(item["id"]): item for item in session_list}
    sessions: list[dict[str, Any]] = []
    for raw in session_rows:
        item = dict(raw)
        raw_id = _plain_text(raw.get("id"))
        enriched = session_map.get(raw_id, {})
        item.update({
            "display_name": enriched.get("name", _plain_text(raw.get("name")) or _plain_text(raw.get("roomname_remark"))),
            "session_type": enriched.get("type"),
            "session_category": enriched.get("category"),
            "session_category_label": enriched.get("category_label"),
        })
        sessions.append(item)
    with open(os.path.join(export_root, "sessions.json"), "w", encoding="utf-8") as handle:
        json.dump(sessions, handle, ensure_ascii=False, indent=2)
    contacts = _load_contacts(user_db)
    with open(os.path.join(export_root, "contacts.json"), "w", encoding="utf-8") as handle:
        json.dump(contacts, handle, ensure_ascii=False, indent=2)

    stats: dict[str, Any] = {
        "messages": 0,
        "attachments": 0,
        "media_unique_copied": 0,
        "media_bytes_copied": 0,
        "media_missing": 0,
        "media_download_hints": 0,
        "copy_errors": 0,
        "copy_error_details": [],
        "custom_emoji_urls": 0,
        "custom_emoji_downloaded": 0,
        "custom_emoji_failed": 0,
        "custom_emoji_bytes": 0,
        "custom_emoji_errors": [],
    }
    source_to_path: dict[str, str] = {}
    emoji_paths: dict[str, Optional[str]] = {}
    attachment_map: dict[int, list[dict[str, Any]]] = {}
    if media_dir and os.path.isdir(media_dir):
        # _resolve_media_path builds a reusable index. Build it once before the
        # attachment loop, because the cache can contain tens of thousands of files.
        reader._ensure_media_index()

    file_conn = sqlite3.connect(file_db)
    file_conn.text_factory = bytes
    file_conn.row_factory = sqlite3.Row
    try:
        file_rows = list(file_conn.execute("SELECT * FROM file_table4 ORDER BY message_id, file_index"))
    finally:
        file_conn.close()
    message_media_hints = _load_message_media_hints(
        message_db, list({int(row["message_id"]) for row in file_rows})
    )
    for row in file_rows:
        hints = message_media_hints.get(int(row["message_id"]), {"urls": [], "file_tokens": []})
        item = _export_file_row(
            row, reader, export_root, source_to_path, stats, download_hints=hints
        )
        if hints["urls"] or hints["file_tokens"]:
            stats["media_download_hints"] += 1
        attachment_map.setdefault(int(row["message_id"]), []).append(item)
    stats["attachments"] = len(file_rows)
    with open(os.path.join(export_root, "attachments.json"), "w", encoding="utf-8") as handle:
        json.dump([item for values in attachment_map.values() for item in values], handle, ensure_ascii=False, indent=2)

    # Read the optional WeCom speech-to-text table. It is keyed by message_id.
    transcript_map: dict[int, str] = {}
    conn = sqlite3.connect(message_db)
    try:
        if _table_exists(conn, "msg_voice2text"):
            transcript_map = {
                int(row[0]): row[1] or ""
                for row in conn.execute("SELECT message_id, text FROM msg_voice2text")
                if row[1]
            }
    finally:
        conn.close()

    raw_messages = _load_raw_messages(message_db)
    session_counts: dict[str, int] = {}
    with open(os.path.join(export_root, "messages.json"), "w", encoding="utf-8") as handle:
        handle.write("[\n")
        for index, raw in enumerate(raw_messages):
            message_id = int(raw.get("message_id") or 0)
            conversation_id = _plain_text(raw.get("conversation_id"))
            session = session_map.get(conversation_id, {})
            content_type = int(raw.get("content_type") or 0)
            # The raw field is preserved above. This decoded field is only a
            # convenience and must never replace the original payload.
            content_raw = raw.get("content")
            if isinstance(content_raw, dict) and content_raw.get("__type__") == "bytes":
                try:
                    decoded_raw = base64.b64decode(content_raw["base64"])
                except Exception:
                    decoded_raw = b""
            else:
                decoded_raw = content_raw
                if isinstance(decoded_raw, str):
                    decoded_raw = decoded_raw.encode("utf-8", "replace")
            merged, merged_text = _format_merged_forward(
                decoded_raw, None, None, content_type
            )
            decoded_content = merged_text if merged else _parse_content(decoded_raw)
            emoji_url = _custom_emoji_url(decoded_raw) if content_type == 29 else None
            emoji_path = None
            if emoji_url:
                stats["custom_emoji_urls"] += 1
                if download_custom_emoji:
                    emoji_path = _download_custom_emoji(emoji_url, export_root, emoji_paths, stats)
            attachments = attachment_map.get(message_id, [])
            attachment_kinds = {item.get("kind") for item in attachments}
            type_name = "merged_forward" if merged else MSG_TYPES.get(content_type, f"type_{content_type}")
            if type_name.startswith("type_") and len(attachment_kinds) == 1:
                attachment_kind = next(iter(attachment_kinds))
                type_name = "image/file" if attachment_kind == "file" else attachment_kind
            if attachments and not merged and content_type not in (0, 2):
                kind = next(iter(attachment_kinds)) if len(attachment_kinds) == 1 else "附件"
                display_kind = {"image": "图片", "video": "视频", "voice": "语音", "file": "文件"}.get(kind, "附件")
                decoded_content = f"[{display_kind}]"
            category = session.get("category") or "other"
            session_counts[category] = session_counts.get(category, 0) + 1
            item = {
                "message_id": message_id,
                "conversation_id": conversation_id,
                "session_name": session.get("name", ""),
                "session_type": session.get("type"),
                "session_category": category,
                "session_category_label": session.get("category_label"),
                "sender_name": reader._user_map.get(int(raw.get("sender_id") or 0), ""),
                "content_type": content_type,
                "type_name": type_name,
                "merged_forward": merged,
                "send_time": raw.get("send_time"),
                "send_time_iso": _iso_timestamp(raw.get("send_time")),
                "sequence": raw.get("sequence"),
                "decoded_content": decoded_content,
                "attachments": attachments,
                "voice_transcript": transcript_map.get(message_id),
                "custom_emoji_url": emoji_url,
                "custom_emoji_path": emoji_path,
                "raw_fields": raw,
            }
            if index:
                handle.write(",\n")
            json.dump(item, handle, ensure_ascii=False, separators=(",", ":"))
            stats["messages"] += 1
            if progress and (stats["messages"] % 1000 == 0):
                print(f"exported {stats['messages']} messages", file=sys.stderr, flush=True)
        handle.write("\n]\n")

    # The two detailed error files keep manifest.json compact and make missing
    # downloads easy to review.
    if stats["copy_error_details"]:
        with open(os.path.join(export_root, "media_copy_errors.json"), "w", encoding="utf-8") as handle:
            json.dump(stats["copy_error_details"], handle, ensure_ascii=False, indent=2)
    if stats["custom_emoji_errors"]:
        with open(os.path.join(export_root, "custom_emoji_errors.json"), "w", encoding="utf-8") as handle:
            json.dump(stats["custom_emoji_errors"], handle, ensure_ascii=False, indent=2)

    manifest = {
        "format": "wecom-reader-raw-export-v1",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "export_root": export_root,
        "source_decrypted_dir": os.path.abspath(decrypted_dir),
        "source_media_dir": os.path.abspath(media_dir) if media_dir else None,
        "files": [
            "messages.json", "sessions.json", "contacts.json", "attachments.json", "manifest.json",
        ],
        "counts": {
            "messages": stats["messages"],
            "sessions": len(sessions),
            "attachments": stats["attachments"],
            "message_categories": session_counts,
            "media_unique_copied": stats["media_unique_copied"],
            "media_missing": stats["media_missing"],
            "media_download_hints": stats["media_download_hints"],
            "media_bytes_copied": stats["media_bytes_copied"],
            "custom_emoji_urls": stats["custom_emoji_urls"],
            "custom_emoji_downloaded": stats["custom_emoji_downloaded"],
            "custom_emoji_failed": stats["custom_emoji_failed"],
            "custom_emoji_bytes": stats["custom_emoji_bytes"],
        },
        "notes": [
            "raw_fields preserves SQLite binary fields as {__type__: bytes, base64: ...}.",
            "media_missing means the attachment was not present in the local WXWork Cache at export time.",
            "attachments[].download_hints preserves raw HTTP URLs and v1_ file tokens for archive rules.",
            "A media hint alone does not mean the file bytes are locally available.",
        ],
    }
    with open(os.path.join(export_root, "manifest.json"), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
    return manifest
