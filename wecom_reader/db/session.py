"""Session (会话) queries for decrypted WeCom databases."""

import sqlite3
from collections import Counter
from typing import Optional


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def list_sessions(
    db_path: str,
    limit: int = 50,
    offset: int = 0,
    keyword: Optional[str] = None,
    session_type: Optional[str] = None,
    contact_names: Optional[dict[int, str]] = None,
    latest_messages: Optional[dict[str, tuple[int, int]]] = None,
    latest_message_previews: Optional[dict[str, dict]] = None,
    external_user_ids: Optional[set[int]] = None,
    customer_user_ids: Optional[set[int]] = None,
    session_category: Optional[str] = None,
) -> list[dict]:
    """List sessions from session.db conversation_table.

    Args:
        db_path: Path to decrypted session.db.
        limit: Max results.
        offset: Pagination offset.
        keyword: Filter by name/remark keyword.
        session_type: Filter by prefix (R/S/M/O/Y).

    Returns:
        List of session dicts with id, name, type, last_message_time, etc.
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        if not _table_exists(conn, "conversation_table"):
            return []

        query = "SELECT id, name, roomname_remark, last_message_time, last_message_id FROM conversation_table"
        columns = {row[1] for row in conn.execute("PRAGMA table_info(conversation_table)")}
        if "customer_room_type" in columns:
            query = query.replace(
                "last_message_id FROM conversation_table",
                "last_message_id, customer_room_type FROM conversation_table",
            )
        else:
            query = query.replace(
                "last_message_id FROM conversation_table",
                "last_message_id, 0 AS customer_room_type FROM conversation_table",
            )
        conditions = []
        params = []

        # When contact metadata is available, the display name may come from
        # user.db rather than conversation_table.  Fetch the candidate rows
        # first and apply the keyword after resolving that display name so a
        # search for a contact's name or remark also works.
        keyword_in_contact_map = bool(keyword and contact_names)
        enrich_latest = bool(latest_messages)
        if keyword and not keyword_in_contact_map:
            conditions.append("(name LIKE ? OR roomname_remark LIKE ? OR id LIKE ?)")
            kw = f"%{keyword}%"
            params.extend([kw, kw, kw])

        if session_type:
            prefix = session_type.upper()
            if not prefix.endswith(":"):
                prefix = prefix + ":"
            conditions.append("id LIKE ?")
            params.append(f"{prefix}%")

        if conditions:
            query += " WHERE " + " AND ".join(conditions)

        query += " ORDER BY last_message_time DESC"
        if not keyword_in_contact_map and not enrich_latest and not session_category:
            query += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])

        rows = conn.execute(query, params).fetchall()

        # A single-chat ID contains the two participant IDs.  The current
        # account ID is the component repeated across the single-chat list,
        # so infer it once and use the other component as the contact key.
        # This avoids showing the user's own name for IDs formatted as
        # ``S:self_peer``.
        self_id = None
        if contact_names:
            all_single_ids = conn.execute(
                "SELECT id FROM conversation_table WHERE id LIKE 'S:%'"
            ).fetchall()
            counts = Counter()
            for single_row in all_single_ids:
                for part in str(single_row[0])[2:].split("_"):
                    if part.isdigit():
                        counts[int(part)] += 1
            if counts:
                self_id, _ = counts.most_common(1)[0]

        def single_contact_name(cid: str) -> str:
            if not contact_names or not cid or not cid.startswith("S:"):
                return ""
            candidates = []
            for part in cid[2:].split("_"):
                if part.isdigit():
                    uid = int(part)
                    if uid != self_id and uid in contact_names:
                        candidates.append(contact_names[uid])
            name = next((name for name in candidates if name), "")
            if name:
                return name
            # Keep the self-chat usable too.  It is uncommon, but otherwise
            # the UI would fall back to the raw S:<id>_<id> value.
            if self_id in contact_names and cid[2:].split("_") == [str(self_id), str(self_id)]:
                return contact_names[self_id]
            return ""

        external_group_ids: set[str] = set()
        known_external_ids = external_user_ids or set()
        known_customer_ids = customer_user_ids or set()
        if known_external_ids and _table_exists(conn, "conversation_user_table"):
            for member_row in conn.execute(
                "SELECT DISTINCT conversation_id FROM conversation_user_table "
                "WHERE user_id IN (%s)" % ",".join("?" for _ in known_external_ids),
                tuple(known_external_ids),
            ):
                external_group_ids.add(str(member_row[0]))

        sessions = []
        for row in rows:
            cid = row["id"]
            name = (
                row["roomname_remark"]
                or single_contact_name(cid)
                or row["name"]
                or ""
            )
            if keyword_in_contact_map:
                needle = keyword.casefold()
                searchable = " ".join(
                    str(value or "")
                    for value in (cid, row["name"], row["roomname_remark"], name)
                ).casefold()
                if needle not in searchable:
                    continue
            latest = latest_messages.get(cid) if latest_messages else None
            latest_time = latest[0] if latest else row["last_message_time"]
            latest_id = latest[1] if latest else row["last_message_id"]
            stype = _classify_session(cid)
            latest_preview = (
                latest_message_previews.get(cid) if latest_message_previews else None
            )
            preview_sender = ""
            if latest_preview and stype == "group" and contact_names:
                try:
                    preview_sender = contact_names.get(int(latest_preview.get("sender_id") or 0), "")
                except (TypeError, ValueError):
                    preview_sender = ""
            category = None
            category_label = None
            if stype == "group":
                is_external_group = bool(row["customer_room_type"]) or cid in external_group_ids
                category = "external_group" if is_external_group else "internal_group"
                category_label = "外部群" if is_external_group else "内部群"
            elif stype == "single":
                participant_ids = [
                    int(part) for part in cid[2:].split("_")
                    if part.isdigit() and int(part) != self_id
                ]
                is_customer = any(uid in known_customer_ids for uid in participant_ids)
                category = "customer" if is_customer else "colleague"
                category_label = "微信客户" if is_customer else "企微同事"
            elif stype == "wechat_contact":
                category = "customer"
                category_label = "微信客户"

            if session_category and category != session_category:
                continue
            sessions.append({
                "id": cid,
                "name": name,
                "type": stype,
                "category": category,
                "category_label": category_label,
                "last_message_time": latest_time,
                "last_message_id": latest_id,
                "last_message_preview": latest_preview.get("content", "") if latest_preview else "",
                "last_message_sender": preview_sender,
            })
        if enrich_latest:
            sessions.sort(
                key=lambda item: (
                    item["last_message_time"] or 0,
                    item["last_message_id"] or 0,
                ),
                reverse=True,
            )
        if keyword_in_contact_map or enrich_latest or session_category:
            return sessions[offset : offset + limit]
        return sessions
    finally:
        conn.close()


def _classify_session(cid: str) -> str:
    """Classify session by ID prefix."""
    if not cid:
        return "unknown"
    if cid.startswith("R:"):
        return "group"
    if cid.startswith("S:"):
        return "single"
    if cid.startswith("M:"):
        return "wechat_contact"
    if cid.startswith("O:"):
        return "app"
    if cid.startswith("Y:"):
        return "system"
    return "other"


def get_session_count(db_path: str) -> int:
    """Get total number of sessions."""
    conn = sqlite3.connect(db_path)
    try:
        if not _table_exists(conn, "conversation_table"):
            return 0
        row = conn.execute("SELECT COUNT(*) FROM conversation_table").fetchone()
        return row[0] if row else 0
    finally:
        conn.close()
