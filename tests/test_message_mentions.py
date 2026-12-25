import os
import sqlite3
import tempfile
import unittest

from wecom_reader.db.message import (
    _format_quoted_reply,
    _parse_content,
    _parse_mention_segments,
    get_latest_message_preview_map,
)
from wecom_reader.export.raw import _media_download_hints


def _varint(value: int) -> bytes:
    output = bytearray()
    while value > 0x7F:
        output.append((value & 0x7F) | 0x80)
        value >>= 7
    output.append(value)
    return bytes(output)


def _field_varint(number: int, value: int) -> bytes:
    return _varint(number << 3) + _varint(value)


def _field_bytes(number: int, value: bytes) -> bytes:
    return _varint((number << 3) | 2) + _varint(len(value)) + value


def _text_segment(text: str) -> bytes:
    nested = _field_bytes(1, text.encode("utf-8"))
    return _field_bytes(1, _field_varint(1, 0) + _field_bytes(2, nested))


def _mention_segment(user_id: int, name: str) -> bytes:
    mention = _field_varint(1, user_id) + _field_bytes(2, name.encode("utf-8"))
    return _field_bytes(1, _field_varint(1, 5) + _field_bytes(2, mention))


class MentionParsingTests(unittest.TestCase):
    def test_emoji_on_its_own_line_is_inlined_without_flattening_other_lines(self):
        self.assertEqual(
            _parse_content("发给他看看\n[捂脸]\n他很注重和图纸的一致性"),
            "发给他看看 [捂脸] 他很注重和图纸的一致性",
        )
        self.assertEqual(
            _parse_content("第一段\n第二段\n[抱拳]\n第三段"),
            "第一段\n第二段 [抱拳] 第三段",
        )
        self.assertEqual(
            _parse_content("[庆祝]\n[庆祝]\n[庆祝]\n恭喜合同签订"),
            "[庆祝] [庆祝] [庆祝] 恭喜合同签订",
        )

    def test_raw_export_collects_remote_media_download_hints(self):
        raw = _text_segment("https://imunion.weixin.qq.com/media?param=v1_signed")
        raw += _text_segment("v1_signed_file_token")
        hints = _media_download_hints(raw)

        self.assertEqual(hints["urls"], ["https://imunion.weixin.qq.com/media?param=v1_signed"])
        self.assertEqual(hints["file_tokens"], ["v1_signed_file_token"])

    def test_actual_wecom_mention_is_marked_and_keeps_target_id(self):
        raw = _mention_segment(123456789, "测试用户") + _text_segment(" ")

        parsed = _parse_mention_segments(raw)

        self.assertIsNotNone(parsed)
        content, mentions, _ = parsed
        self.assertEqual(content, "@测试用户 ")
        self.assertEqual(mentions, [{"user_id": 123456789, "name": "测试用户"}])

    def test_quoted_reply_keeps_at_marker_in_reply_text(self):
        raw = (
            _text_segment('"测试用户:\n上一条内容"')
            + _text_segment("------")
            + _mention_segment(123456789, "测试用户")
            + _text_segment(" 请确认")
        )

        self.assertEqual(
            _format_quoted_reply(raw),
            ("测试用户:\n上一条内容", "@测试用户 请确认"),
        )

    def test_session_preview_uses_latest_decoded_message(self):
        raw = _mention_segment(123456789, "测试用户") + _text_segment(" 请确认")
        with tempfile.TemporaryDirectory() as directory:
            message_db = os.path.join(directory, "message.db")
            connection = sqlite3.connect(message_db)
            connection.execute(
                "CREATE TABLE message_table (message_id INTEGER, server_id INTEGER, "
                "sequence INTEGER, sender_id INTEGER, conversation_id TEXT, "
                "content_type INTEGER, send_time INTEGER, flag INTEGER, content BLOB)"
            )
            connection.execute(
                "INSERT INTO message_table VALUES (1, 11, 1, 22, 'R:1', 2, 100, 0, ?)",
                (raw,),
            )
            connection.commit()
            connection.close()

            previews = get_latest_message_preview_map(message_db)

        self.assertEqual(previews["R:1"]["content"], "@测试用户 请确认")
        self.assertEqual(previews["R:1"]["sender_id"], 22)

    def test_session_preview_classifies_file_attachment_without_filename(self):
        with tempfile.TemporaryDirectory() as directory:
            message_db = os.path.join(directory, "message.db")
            file_db = os.path.join(directory, "file.db")
            connection = sqlite3.connect(message_db)
            connection.execute(
                "CREATE TABLE message_table (message_id INTEGER, server_id INTEGER, "
                "sequence INTEGER, sender_id INTEGER, conversation_id TEXT, "
                "content_type INTEGER, send_time INTEGER, flag INTEGER, content BLOB)"
            )
            connection.execute(
                "INSERT INTO message_table VALUES (1, 11, 1, 22, 'R:1', 15, 100, 0, X'')"
            )
            connection.commit()
            connection.close()

            connection = sqlite3.connect(file_db)
            connection.execute(
                "CREATE TABLE file_table4 (message_id INTEGER, file_index INTEGER, "
                "message_type INTEGER, name TEXT)"
            )
            connection.execute(
                "INSERT INTO file_table4 VALUES (1, 0, 0, '施工方案.pdf')"
            )
            connection.commit()
            connection.close()

            previews = get_latest_message_preview_map(message_db, file_db)

        self.assertEqual(previews["R:1"]["content"], "[文件]")

    def test_session_preview_uses_short_labels_for_voice_forward_and_app(self):
        with tempfile.TemporaryDirectory() as directory:
            message_db = os.path.join(directory, "message.db")
            connection = sqlite3.connect(message_db)
            connection.execute(
                "CREATE TABLE message_table (message_id INTEGER, server_id INTEGER, "
                "sequence INTEGER, sender_id INTEGER, conversation_id TEXT, "
                "content_type INTEGER, send_time INTEGER, flag INTEGER, content BLOB)"
            )
            connection.executemany(
                "INSERT INTO message_table VALUES (?, ?, ?, 22, ?, ?, ?, 0, ?)",
                [
                    (1, 11, 1, "R:voice", 7, 100, b""),
                    (2, 12, 2, "R:forward", 36, 101, b"a long forwarded chat payload"),
                    (3, 13, 3, "R:app", 38, 102, b"a long application payload"),
                ],
            )
            connection.commit()
            connection.close()

            previews = get_latest_message_preview_map(message_db)

        self.assertEqual(previews["R:voice"]["content"], "[语音]")
        self.assertEqual(previews["R:forward"]["content"], "[转发消息]")
        self.assertEqual(previews["R:app"]["content"], "[应用]")


if __name__ == "__main__":
    unittest.main()
