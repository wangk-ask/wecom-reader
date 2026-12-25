"""Message (消息) queries for decrypted WeCom databases.

Actual schema (from decrypted message.db):
  message_table: message_id, server_id, sequence, sender_id, conversation_id,
                 content_type, send_time, flag, content, devinfo, from_app_id,
                 msg_from_devinfo, extra_content, local_extra_content, client_id, ...
  message_small_table: same schema
  kf_message_tableV1: same schema (客服消息)
"""

import re
import sqlite3
from urllib.parse import urlsplit
from typing import Optional

MESSAGE_TABLES = ("message_table", "message_small_table", "kf_message_tableV1")

MSG_TYPES = {
    0: "text",
    2: "text",
    4: "image",
    14: "image",
    7: "voice",
    22: "video",
    29: "custom_emoji",
    15: "image/file",
    38: "app_message",
    40: "call",
    503: "status",
    1011: "meeting",
}

def _inline_emoji_only_lines(text: str) -> str:
    """Join standalone WeCom bracket emojis to surrounding text.

    The client can add newly named emojis that are absent from any fixed
    dictionary. A standalone short ``[name]`` line is therefore treated as an
    emoji by shape, so repeated leading emojis do not create a tall message.
    """
    lines = str(text).splitlines()
    normalized: list[str] = []
    previous_was_emoji = False
    for line in lines:
        token = line.strip()
        emoji_only = bool(re.fullmatch(r"\[[^\[\]\r\n]{1,32}\]", token))
        if emoji_only:
            if normalized and normalized[-1].strip():
                normalized[-1] = normalized[-1].rstrip() + " " + token
            else:
                normalized.append(token)
            previous_was_emoji = True
        elif previous_was_emoji and token:
            normalized[-1] = normalized[-1].rstrip() + " " + line.lstrip()
            previous_was_emoji = False
        else:
            normalized.append(line)
            if not token:
                previous_was_emoji = False
            else:
                previous_was_emoji = False
    return "\n".join(normalized)


def _merged_forward_lines(*raw_values) -> list[str]:
    """Extract human-readable lines from a merged-forward protobuf payload."""
    lines: list[str] = []
    for raw in raw_values:
        if not isinstance(raw, bytes):
            continue
        values = _extract_protobuf_text(raw) or []
        for value in values:
            for line in str(value).splitlines():
                line = line.strip()
                if not line or len(line) > 500:
                    continue
                if line.startswith(("http://", "https://", "v1_")):
                    continue
                if re.fullmatch(r"[0-9a-fA-F]{16,}", line):
                    continue
                if re.fullmatch(r"[A-Za-z0-9+/=_-]{20,}", line):
                    continue
                if re.fullmatch(r"(?:CA|CI|CIG|CIE)[A-Za-z0-9+/=_-]{12,}", line):
                    continue
                if re.fullmatch(r"\d+", line):
                    continue
                # These are wxwork's embedded file-record blobs rather than
                # text from the forwarded conversation.
                if re.match(r"^(?:30[0-9a-f]|a6[0-9a-f]|78[0-9a-f]|68[0-9a-f])", line, re.I) and len(line) > 40:
                    continue
                if line in {"群聊", "微信"}:
                    continue
                if line != (lines[-1] if lines else None):
                    lines.append(line)
    return lines


def _format_merged_forward(
    content_raw,
    extra_raw,
    local_extra_raw,
    content_type: int,
) -> tuple[bool, str]:
    """Return whether a message is a merged forward and its display text."""
    # The primary content field contains the forwarded conversation.  The
    # extra fields may contain OCR results or local cache metadata, which are
    # not part of the chat record and should not be shown as message text.
    content_values = [content_raw] if isinstance(content_raw, bytes) else []
    raw_text = "\n".join(
        text for raw in content_values for text in (_extract_protobuf_text(raw) or [])
    )
    is_merged = (
        content_type == 36
        or "聊天记录" in raw_text
        or ("群聊" in raw_text and raw_text.count("CAEQ") >= 2)
    )
    if not is_merged:
        return False, ""

    lines = _merged_forward_lines(content_raw)
    title = next((line for line in lines if line.endswith("聊天记录")), "")
    if title:
        lines = [line for line in lines if line != title]
    header = "[合并转发]" + (f" {title}" if title else "")
    return True, "\n".join([header, *lines])


def _format_quoted_reply(raw) -> Optional[tuple[str, str]]:
    """Split a reply's quoted message from its new text using WeCom's divider."""
    mention_segments = _parse_mention_segments(raw) if isinstance(raw, bytes) else None
    values = (
        mention_segments[2]
        if mention_segments
        else (_extract_protobuf_text(raw) if isinstance(raw, bytes) else None)
    )
    if not values:
        return None

    def clean(value: str) -> str:
        return value.strip().strip('"“”')

    for index, value in enumerate(values):
        divider = re.sub(r"[\s\"“”]", "", value)
        if not re.fullmatch(r"-{3,}", divider):
            continue
        quoted = "\n".join(part for item in values[:index] if (part := clean(item)))
        if mention_segments:
            reply = "".join(values[index + 1 :]).strip().strip('"“”')
        else:
            reply = "\n".join(part for item in values[index + 1 :] if (part := clean(item)))
        if quoted and reply:
            return quoted, reply
    return None


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _existing_message_tables(conn: sqlite3.Connection) -> list[str]:
    """Return message tables that exist in this database."""
    return [table for table in MESSAGE_TABLES if _table_exists(conn, table)]


def _read_varint(data: bytes, offset: int):
    """Read a protobuf varint and return (value, new_offset)."""
    value = 0
    shift = 0
    while offset < len(data) and shift <= 63:
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, offset
        shift += 7
    return None, offset


def _decode_text_field(data: bytes):
    """Decode a length-delimited protobuf field when it is readable text."""
    if not data:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    printable = sum(ch.isprintable() or ch in "\r\n\t" for ch in text)
    if printable / max(len(text), 1) < 0.85:
        return None
    if not any(ch.isalnum() or ch in "[](){}<>@#%:/._-，。！？、；：" for ch in text):
        return None
    return text


def _extract_protobuf_text(data: bytes, depth: int = 0):
    """Extract readable leaf strings from a protobuf message.

    WeCom stores text inside nested length-delimited protobuf fields. Treating
    the complete byte stream as UTF-8 makes field keys and lengths appear as
    stray digits, so parse the wire format before decoding text.
    """
    if depth > 8 or not data:
        return None

    offset = 0
    fields = 0
    texts = []
    while offset < len(data):
        key, offset = _read_varint(data, offset)
        if key is None:
            return None
        field_number = key >> 3
        wire_type = key & 0x07
        if field_number <= 0 or wire_type == 4:
            return None
        fields += 1

        if wire_type == 0:  # varint
            _, offset = _read_varint(data, offset)
            if offset > len(data):
                return None
        elif wire_type == 1:  # fixed64
            offset += 8
        elif wire_type == 2:  # length-delimited
            length, offset = _read_varint(data, offset)
            if length is None or length < 0 or offset + length > len(data):
                return None
            payload = data[offset : offset + length]
            offset += length

            nested = _extract_protobuf_text(payload, depth + 1)
            if nested:
                texts.extend(nested)
            else:
                text = _decode_text_field(payload)
                if text is not None:
                    texts.append(text)
        elif wire_type == 5:  # fixed32
            offset += 4
        else:
            return None

        if offset > len(data):
            return None

    return texts if fields and texts else None


def _read_protobuf_fields(data: bytes):
    """Read protobuf fields as ``(number, wire_type, value)`` tuples."""
    fields = []
    offset = 0
    while offset < len(data):
        key, offset = _read_varint(data, offset)
        if key is None:
            return None
        field_number, wire_type = key >> 3, key & 0x07
        if field_number <= 0:
            return None
        if wire_type == 0:
            value, offset = _read_varint(data, offset)
            if value is None:
                return None
        elif wire_type == 1:
            if offset + 8 > len(data):
                return None
            value, offset = data[offset : offset + 8], offset + 8
        elif wire_type == 2:
            length, offset = _read_varint(data, offset)
            if length is None or offset + length > len(data):
                return None
            value, offset = data[offset : offset + length], offset + length
        elif wire_type == 5:
            if offset + 4 > len(data):
                return None
            value, offset = data[offset : offset + 4], offset + 4
        else:
            return None
        fields.append((field_number, wire_type, value))
    return fields


def _decode_inline_text(data: bytes) -> Optional[str]:
    """Decode printable UTF-8, including whitespace-only text segments."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if all(char.isprintable() or char in "\r\n\t" for char in text):
        return text
    return None


def _inline_segment_text(data: bytes) -> list[str]:
    """Decode printable text children within a text or emoji segment."""
    fields = _read_protobuf_fields(data)
    if not fields:
        return []
    values = []
    for _, wire_type, value in fields:
        if wire_type != 2:
            continue
        text = _decode_inline_text(value)
        if text is not None:
            values.append(text)
            continue
        nested = _read_protobuf_fields(value)
        if nested:
            values.extend(_inline_segment_text(value))
    return values


def _parse_mention_segments(raw: bytes):
    """Return inline text and explicit @mention metadata from WeCom segments.

    WeCom's type-5 text segment stores both the target user ID and display
    name. The generic recursive text decoder previously retained only the
    display name, making an @mention look like text written by the sender.
    """
    if not isinstance(raw, bytes) or not raw:
        return None
    root_fields = _read_protobuf_fields(raw)
    if not root_fields or any(
        number != 1 or wire_type != 2 for number, wire_type, _ in root_fields
    ):
        return None

    segments = []
    mentions = []
    for _, _, payload in root_fields:
        segment_fields = _read_protobuf_fields(payload)
        if not segment_fields:
            return None
        segment_type = next(
            (value for number, wire_type, value in segment_fields
             if number == 1 and wire_type == 0),
            None,
        )
        segment_payload = next(
            (value for number, wire_type, value in segment_fields
             if number == 2 and wire_type == 2),
            None,
        )
        if segment_type is None or segment_payload is None:
            return None

        if segment_type == 5:
            mention_fields = _read_protobuf_fields(segment_payload)
            if not mention_fields:
                return None
            user_id = next(
                (value for number, wire_type, value in mention_fields
                 if number == 1 and wire_type == 0),
                None,
            )
            name_bytes = next(
                (value for number, wire_type, value in mention_fields
                 if number == 2 and wire_type == 2),
                None,
            )
            name = _decode_inline_text(name_bytes) if isinstance(name_bytes, bytes) else None
            if not name:
                return None
            mentions.append({"user_id": user_id, "name": name})
            segments.append("@" + name)
        elif segment_type in (0, 3):
            segments.extend(_inline_segment_text(segment_payload))
        else:
            # Keep less common segment kinds compatible with the existing
            # decoder while marking any neighboring explicit mentions.
            segments.extend(_extract_protobuf_text(segment_payload) or [])

    if not mentions:
        return None
    return "".join(segments), mentions, segments


def _parse_content(raw) -> str:
    """Parse message content, handling binary/protobuf data.

    WeCom message content is protobuf-encoded. The actual text is typically
    embedded as a length-delimited string after field tags like 0x12.
    We try multiple strategies to extract readable text.
    """
    if raw is None:
        return ""
    if isinstance(raw, str):
        return _inline_emoji_only_lines(raw.strip())
    if isinstance(raw, bytes):
        protobuf_text = _extract_protobuf_text(raw)
        if protobuf_text:
            return _inline_emoji_only_lines(
                "\n".join(text.strip() for text in protobuf_text if text.strip())
            )

        # Fallback for older or non-protobuf records. Keep square brackets so
        # WeCom emoji such as [捂脸] are not truncated.
        try:
            s = raw.decode("utf-8", errors="ignore")
            chunks = re.findall(
                r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef"
                r"a-zA-Z0-9\[\]（）【】《》(){}@#%:/_.-]"
                r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef"
                r'a-zA-Z0-9\[\]（）【】《》(){}@#%:/_.\- ，。！？、；：\n\r\t]*',
                s,
            )
            texts = [c.strip() for c in chunks if c.strip()]
            if texts:
                return _inline_emoji_only_lines("\n".join(texts))
        except Exception:
            pass

        return f"[binary {len(raw)} bytes]"
    return _inline_emoji_only_lines(str(raw).strip())


def _custom_emoji_url(raw) -> Optional[str]:
    """Extract a WeCom custom-emoji image URL from a type-29 message."""
    if isinstance(raw, bytes):
        candidates = _extract_protobuf_text(raw) or []
    elif isinstance(raw, str):
        candidates = [raw]
    else:
        return None

    allowed_hosts = {"wework.qpic.cn", "wxapp.tc.qq.com", "wx.qlogo.cn"}
    for candidate in candidates:
        for match in re.finditer(r"https?://[^\s<>\"']+", candidate):
            url = match.group(0).rstrip(".,;，。；")
            try:
                parsed = urlsplit(url)
                host = (parsed.hostname or "").casefold()
            except ValueError:
                continue
            if parsed.scheme in {"http", "https"} and host in allowed_hosts:
                return url
    return None


def get_messages(
    db_path: str,
    conversation_id: str,
    limit: int = 50,
    offset: int = 0,
    since: Optional[int] = None,
    until: Optional[int] = None,
    msg_type: Optional[int] = None,
) -> list[dict]:
    """Get messages for a specific conversation.

    Uses actual column names from decrypted WeCom schema:
      sender_id, conversation_id, content_type, send_time, content, message_id, server_id
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        tables = _existing_message_tables(conn)
        if not tables:
            return []

        # Query all message tables as one logical stream. Applying LIMIT and
        # OFFSET to each table separately loses rows from message_small_table.
        branches = []
        params: list = []
        for table in tables:
            branch = (
                f'SELECT message_id, server_id, sequence, sender_id, conversation_id, '
                f'content_type, send_time, flag, content, extra_content, '
                f'local_extra_content, from_app_id '
                f'FROM "{table}" WHERE conversation_id = ?'
            )
            branch_params: list = [conversation_id]

            if since is not None:
                branch += " AND send_time >= ?"
                branch_params.append(since)
            if until is not None:
                branch += " AND send_time < ?"
                branch_params.append(until)
            if msg_type is not None:
                branch += " AND content_type = ?"
                branch_params.append(msg_type)

            branches.append(branch)
            params.extend(branch_params)

        query = (
            "SELECT * FROM ("
            + " UNION ALL ".join(branches)
            + ") ORDER BY send_time DESC, sequence DESC, message_id DESC LIMIT ? OFFSET ?"
        )
        params.extend([limit, offset])

        # The API returns each page oldest-to-newest. That lets the web UI
        # prepend an older page without reversing the conversation.
        rows = list(conn.execute(query, params))
        rows.reverse()
        messages = []
        for row in rows:
            ct = row["content_type"]
            merged_forward, merged_content = _format_merged_forward(
                row["content"],
                row["extra_content"],
                row["local_extra_content"],
                ct,
            )
            custom_emoji_url = _custom_emoji_url(row["content"]) if ct == 29 else None
            mention_segments = (
                _parse_mention_segments(row["content"])
                if not merged_forward and ct in (0, 2)
                else None
            )
            content = (
                merged_content
                if merged_forward
                else mention_segments[0]
                if mention_segments
                else _parse_content(row["content"])
            )
            quoted_reply = (
                _format_quoted_reply(row["content"])
                if not merged_forward and ct in (0, 2)
                else None
            )
            if quoted_reply:
                reply_quote, content = quoted_reply
            else:
                reply_quote = None
            content = _inline_emoji_only_lines(content)
            if custom_emoji_url:
                content = "[自定义表情]"
            messages.append({
                "message_id": row["message_id"],
                "server_id": row["server_id"],
                "sequence": row["sequence"],
                "sender_id": row["sender_id"],
                "conversation_id": row["conversation_id"],
                "content_type": ct,
                "type_name": "merged_forward" if merged_forward else MSG_TYPES.get(ct, f"type_{ct}"),
                "merged_forward": merged_forward,
                "reply_quote": reply_quote,
                "mentions": mention_segments[1] if mention_segments else [],
                "custom_emoji_url": custom_emoji_url,
                "send_time": row["send_time"],
                "flag": row["flag"],
                "content": content,
                "from_app_id": row["from_app_id"],
            })
        return messages
    finally:
        conn.close()


def search_messages(
    db_path: str,
    keyword: str,
    conversation_id: Optional[str] = None,
    limit: int = 50,
) -> list[dict]:
    """Search messages by keyword in content field."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        tables = _existing_message_tables(conn)
        if not tables:
            return []

        branches = []
        params: list = []
        for table in tables:
            branch = (
                f'SELECT message_id, server_id, sequence, sender_id, conversation_id, '
                f'content_type, send_time, flag, content '
                f'FROM "{table}" WHERE content LIKE ?'
            )
            branch_params: list = [f"%{keyword}%"]

            if conversation_id:
                branch += " AND conversation_id = ?"
                branch_params.append(conversation_id)

            branches.append(branch)
            params.extend(branch_params)

        query = (
            "SELECT * FROM ("
            + " UNION ALL ".join(branches)
            + ") ORDER BY send_time DESC, sequence DESC, message_id DESC LIMIT ?"
        )
        params.append(limit)

        messages = []
        for row in conn.execute(query, params):
            ct = row["content_type"]
            messages.append({
                "message_id": row["message_id"],
                "server_id": row["server_id"],
                "sequence": row["sequence"],
                "sender_id": row["sender_id"],
                "conversation_id": row["conversation_id"],
                "content_type": ct,
                "type_name": MSG_TYPES.get(ct, f"type_{ct}"),
                "send_time": row["send_time"],
                "flag": row["flag"],
                "content": _parse_content(row["content"]),
            })
        return messages
    finally:
        conn.close()


def get_message_count(db_path: str, conversation_id: str) -> int:
    """Get total message count for a conversation."""
    conn = sqlite3.connect(db_path)
    try:
        total = 0
        for table in MESSAGE_TABLES:
            if not _table_exists(conn, table):
                continue
            row = conn.execute(
                f'SELECT COUNT(*) FROM "{table}" WHERE conversation_id = ?',
                (conversation_id,),
            ).fetchone()
            total += row[0] if row else 0
        return total
    finally:
        conn.close()


def get_latest_message_map(db_path: str) -> dict[str, tuple[int, int]]:
    """Return conversation_id -> (latest send_time, message_id).

    conversation_table is updated asynchronously by WeCom and can lag behind
    message_table.  This map lets the session list use the actual newest
    message timestamp and ID.
    """
    conn = sqlite3.connect(db_path)
    try:
        tables = _existing_message_tables(conn)
        if not tables:
            return {}
        branches = [
            f'SELECT conversation_id, message_id, sequence, send_time FROM "{table}"'
            for table in tables
        ]
        query = (
            "SELECT conversation_id, message_id, send_time FROM ("
            "SELECT conversation_id, message_id, send_time, "
            "ROW_NUMBER() OVER (PARTITION BY conversation_id "
            "ORDER BY send_time DESC, sequence DESC, message_id DESC) AS rn "
            "FROM (" + " UNION ALL ".join(branches) + ")"
            ") WHERE rn = 1"
        )
        return {
            row[0]: (int(row[2] or 0), int(row[1] or 0))
            for row in conn.execute(query)
            if row[0]
        }
    finally:
        conn.close()


def get_latest_message_preview_map(
    db_path: str, file_db_path: Optional[str] = None, max_length: int = 180
) -> dict[str, dict]:
    """Return the newest message summary for each conversation.

    The session table's last_message_id/time can lag behind the message tables.
    This query follows the same ordering used by the conversation view and is
    cached by ``WeComReader`` until message.db changes.
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        tables = _existing_message_tables(conn)
        if not tables:
            return {}
        branches = [
            f'SELECT message_id, sender_id, conversation_id, content_type, '
            f'send_time, sequence, content FROM "{table}"'
            for table in tables
        ]
        query = (
            "SELECT message_id, sender_id, conversation_id, content_type, send_time, content "
            "FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY conversation_id "
            "ORDER BY send_time DESC, sequence DESC, message_id DESC) AS rn "
            "FROM (" + " UNION ALL ".join(branches) + ")) WHERE rn = 1"
        )
        rows = list(conn.execute(query))
    finally:
        conn.close()

    attachments: dict[int, list[tuple[int, str]]] = {}
    if file_db_path:
        try:
            file_conn = sqlite3.connect(file_db_path)
            try:
                if _table_exists(file_conn, "file_table4"):
                    ids = [int(row["message_id"]) for row in rows]
                    for start in range(0, len(ids), 800):
                        batch = ids[start : start + 800]
                        if not batch:
                            continue
                        placeholders = ",".join("?" for _ in batch)
                        for message_id, message_type, name in file_conn.execute(
                            "SELECT message_id, message_type, name FROM file_table4 "
                            f"WHERE message_id IN ({placeholders}) ORDER BY message_id, file_index",
                            batch,
                        ):
                            attachments.setdefault(int(message_id), []).append(
                                (int(message_type or 0), str(name or ""))
                            )
            finally:
                file_conn.close()
        except sqlite3.Error:
            attachments = {}

    kind_labels = {1: "图片", 2: "语音", 3: "视频"}
    result = {}
    for row in rows:
        content_type = int(row["content_type"] or 0)
        raw = row["content"]
        merged_forward, merged_content = _format_merged_forward(raw, None, None, content_type)
        mention_segments = (
            _parse_mention_segments(raw)
            if not merged_forward and content_type in (0, 2)
            else None
        )
        content = (
            merged_content
            if merged_forward
            else mention_segments[0]
            if mention_segments
            else _parse_content(raw)
        )
        quoted_reply = (
            _format_quoted_reply(raw)
            if not merged_forward and content_type in (0, 2)
            else None
        )
        if quoted_reply:
            content = quoted_reply[1]

        message_id = int(row["message_id"])
        message_attachments = attachments.get(message_id, [])
        if merged_forward:
            preview = "[转发消息]"
        elif content_type == 38:
            preview = "[应用]"
        elif content_type == 29:
            preview = "[自定义表情]"
        elif content_type == 7:
            preview = "[语音]"
        elif content_type in (4, 14, 15, 22) or message_attachments:
            attachment_kinds = {
                kind_labels.get(message_type, "文件")
                for message_type, _ in message_attachments
            }
            if len(attachment_kinds) == 1:
                kind = next(iter(attachment_kinds))
            elif len(attachment_kinds) > 1:
                kind = "附件"
            else:
                kind = {4: "图片", 14: "图片", 15: "文件", 22: "视频"}.get(
                    content_type, "文件"
                )
            preview = f"[{kind}]"
        elif content_type == 40:
            preview = "[通话]"
        elif content_type == 1011:
            preview = "[会议]"
        elif content_type == 503:
            preview = "[系统消息]"
        elif content.strip():
            preview = content
        else:
            preview = f"[{MSG_TYPES.get(content_type, '消息')}]"

        preview = re.sub(r"\s+", " ", str(preview)).strip()
        if len(preview) > max_length:
            preview = preview[: max_length - 1].rstrip() + "…"
        cid = row["conversation_id"]
        if cid:
            result[str(cid)] = {
                "message_id": message_id,
                "sender_id": int(row["sender_id"] or 0),
                "content": preview,
            }
    return result
