"""Main WeComReader class — unified interface for WeCom chat data access."""

import os
import hashlib
import queue
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import wave
from io import BytesIO
from pathlib import Path
from typing import Optional

from .crypto.decrypt import (
    decrypt_database_with_wal,
    is_plain_sqlite,
    is_wxsqlite3_aes128_page1,
    snapshot_plain_database_with_wal,
    verify_key,
)
from .crypto.key_extract import extract_key
from .db.contact import (
    build_contact_name_map,
    build_customer_user_id_set,
    build_external_user_id_set,
    build_user_map,
    get_group_members,
    list_contacts,
)
from .db.message import (
    get_latest_message_map,
    get_latest_message_preview_map,
    get_message_count,
    get_messages,
    search_messages,
)
from .db.session import get_session_count, list_sessions


class WeComReader:
    """Agent-reusable WeCom (企业微信) local chat reader.

    Usage:
        reader = WeComReader()           # auto-detect
        reader = WeComReader(db_dir=...) # explicit path

        # One-step init + decrypt
        reader.init()

        # Query
        sessions = reader.list_sessions()
        msgs = reader.get_messages("R:12345")
        results = reader.search_messages("keyword")
        contacts = reader.contacts()
    """

    def __init__(
        self,
        db_dir: Optional[str] = None,
        decrypted_dir: Optional[str] = None,
        key_map: Optional[dict] = None,
        media_dir: Optional[str] = None,
        media_archive_dir: Optional[str] = None,
        asr_model: Optional[str] = None,
    ):
        """Initialize reader.

        Args:
            db_dir: Path to WeCom Data directory (auto-detected if None).
            decrypted_dir: Path for decrypted DB output (default: ./wxwork_decrypted).
            key_map: Pre-extracted key map from extract_key(). If None, init() will extract.
            media_dir: Path to the local WXWork Cache directory for media lookup.
            media_archive_dir: Writable path for media files and locally generated transcripts.
            asr_model: Optional faster-whisper model name, for example ``base``.
        """
        self._db_dir = db_dir
        self._decrypted_dir = decrypted_dir or os.path.join(os.getcwd(), "wxwork_decrypted")
        self._key_map = key_map
        self._media_dir = media_dir
        self._media_archive_dir = media_archive_dir or os.environ.get(
            "WECOM_MEDIA_ARCHIVE_DIR",
            os.path.join(self._decrypted_dir, "media_archive"),
        )
        self._asr_model = asr_model if asr_model is not None else os.environ.get("WECOM_ASR_MODEL", "")
        self._asr_device = os.environ.get("WECOM_ASR_DEVICE", "cpu")
        self._asr_compute_type = os.environ.get("WECOM_ASR_COMPUTE_TYPE", "int8")
        self._media_index: Optional[dict] = None
        self._media_index_built_at = 0.0
        self._user_map: Optional[dict] = None
        self._external_user_ids: Optional[set[int]] = None
        self._customer_user_ids: Optional[set[int]] = None
        self._latest_message_map: Optional[dict] = None
        self._latest_message_preview_map: Optional[dict] = None
        self._latest_message_signature = None
        self._source_signatures: dict[str, tuple[int, int]] = {}
        self._asr_queue: queue.Queue = queue.Queue()
        self._asr_thread: Optional[threading.Thread] = None
        self._asr_lock = threading.Lock()
        self._queued_asr_ids: set[int] = set()

    @property
    def db_dir(self) -> Optional[str]:
        return self._db_dir

    @property
    def decrypted_dir(self) -> str:
        return self._decrypted_dir

    @property
    def media_dir(self) -> Optional[str]:
        return self._media_dir

    def status(self) -> dict:
        """Check current status of decrypted data."""
        result = {
            "db_dir": self._db_dir,
            "decrypted_dir": self._decrypted_dir,
            "decrypted": os.path.isdir(self._decrypted_dir),
            "databases": {},
        }

        if os.path.isdir(self._decrypted_dir):
            for name in os.listdir(self._decrypted_dir):
                path = os.path.join(self._decrypted_dir, name)
                if name.endswith(".db") and os.path.isfile(path):
                    sz = os.path.getsize(path)
                    try:
                        conn = sqlite3.connect(path)
                        tables = [
                            r[0]
                            for r in conn.execute(
                                "SELECT name FROM sqlite_master WHERE type='table'"
                            ).fetchall()
                        ]
                        conn.close()
                    except Exception:
                        tables = []
                    result["databases"][name] = {
                        "size_mb": round(sz / 1024 / 1024, 1),
                        "tables": tables,
                    }

        return result

    def init(
        self,
        timeout: int = 120,
        verbose: bool = False,
    ) -> dict:
        """Extract keys from WXWork.exe and decrypt all databases.

        Args:
            timeout: Max seconds for memory scan per process.
            verbose: Print progress.

        Returns:
            Dict with success status, key count, db count, etc.
        """
        # The decrypted files can be replaced by a host-side watcher while
        # this reader stays alive.  Drop caches before the next query.
        self._user_map = None
        self._external_user_ids = None
        self._customer_user_ids = None
        self._media_index = None
        self._media_index_built_at = 0.0
        self._latest_message_map = None
        self._latest_message_preview_map = None
        self._latest_message_signature = None

        # Extract keys
        if self._key_map is None:
            if verbose:
                print("[*] Extracting keys from WXWork.exe memory...")
            try:
                self._key_map = extract_key(
                    db_dir=self._db_dir, timeout=timeout, verbose=verbose
                )
            except RuntimeError:
                # Linux containers cannot inspect WXWork.exe memory. They can
                # still copy plain SQLite databases from the mounted input
                # directory and keep using already-decrypted databases.
                if os.name != "nt" and self._db_dir and os.path.isdir(self._db_dir):
                    self._key_map = {"_db_dir": self._db_dir}
                else:
                    raise

        self._db_dir = self._key_map.get("_db_dir", self._db_dir)
        if not self._db_dir:
            raise RuntimeError("No db_dir found in key map")

        # Decrypt databases
        os.makedirs(self._decrypted_dir, exist_ok=True)
        success = 0
        copied = 0
        failed = 0
        unchanged = 0
        wal_frames_applied = 0

        for root, dirs, files in os.walk(self._db_dir):
            dirs[:] = [d for d in dirs if d not in ("-journal",)]
            for name in files:
                if not name.endswith(".db") or name.endswith("-wal") or name.endswith("-shm"):
                    continue
                path = os.path.join(root, name)
                rel = os.path.relpath(path, self._db_dir)
                out_path = os.path.join(self._decrypted_dir, rel)
                try:
                    stat = os.stat(path)
                    wal_path = path + "-wal"
                    try:
                        wal_stat = os.stat(wal_path)
                        wal_signature = (
                            wal_stat.st_mtime_ns,
                            wal_stat.st_ctime_ns,
                            wal_stat.st_size,
                        )
                    except FileNotFoundError:
                        wal_signature = (0, 0, 0)
                    source_signature = (
                        stat.st_mtime_ns,
                        stat.st_ctime_ns,
                        stat.st_size,
                        *wal_signature,
                    )
                except OSError:
                    failed += 1
                    continue

                if (
                    self._source_signatures.get(rel) == source_signature
                    and os.path.isfile(out_path)
                ):
                    unchanged += 1
                    continue

                with open(path, "rb") as f:
                    page1 = f.read(4096)

                if is_plain_sqlite(page1):
                    try:
                        wal_frames_applied += snapshot_plain_database_with_wal(
                            path, wal_path, out_path
                        )
                    except Exception:
                        failed += 1
                        continue
                    self._source_signatures[rel] = source_signature
                    copied += 1
                    continue

                if not is_wxsqlite3_aes128_page1(page1):
                    failed += 1
                    continue

                # Find key for this DB
                salt_hex = page1[:16].hex()
                key_hex = self._key_map.get(salt_hex)
                if not key_hex:
                    # Try all keys
                    for k, v in self._key_map.items():
                        if k.startswith("_"):
                            continue
                        if verify_key(bytes.fromhex(v), page1):
                            key_hex = v
                            break

                if not key_hex:
                    failed += 1
                    continue

                try:
                    wal_frames_applied += decrypt_database_with_wal(
                        path, wal_path, out_path, bytes.fromhex(key_hex)
                    )
                    self._source_signatures[rel] = source_signature
                    success += 1
                except Exception:
                    failed += 1

        existing_decrypted = any(
            name.endswith(".db")
            for root, _, files in os.walk(self._decrypted_dir)
            for name in files
        )

        return {
            # In a Linux container, an existing decrypted dataset is a valid
            # refresh result even though WXWork.exe cannot be scanned there.
            "success": success > 0 or copied > 0 or unchanged > 0 or existing_decrypted,
            "decrypted": success,
            "copied": copied,
            "unchanged": unchanged,
            "wal_frames_applied": wal_frames_applied,
            "failed": failed,
            "decrypted_dir": self._decrypted_dir,
        }

    def _get_db_path(self, name: str) -> Optional[str]:
        """Get path to a decrypted database file."""
        if not os.path.isdir(self._decrypted_dir):
            return None
        path = os.path.join(self._decrypted_dir, name)
        return path if os.path.isfile(path) else None

    @staticmethod
    def _retry_sqlite_read(operation, *args, **kwargs):
        """Retry transient open/lock errors while the host replaces DB snapshots."""
        for attempt in range(3):
            try:
                return operation(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                transient = any(
                    phrase in str(exc).casefold()
                    for phrase in ("unable to open database file", "database is locked", "disk i/o error")
                )
                if not transient or attempt == 2:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def _ensure_user_map(self):
        """Lazy-load user map for sender name resolution."""
        if self._user_map is not None:
            return
        user_db = self._get_db_path("user.db")
        if user_db:
            self._user_map = self._retry_sqlite_read(build_user_map, user_db)
        else:
            self._user_map = {}

    def _ensure_external_user_ids(self):
        if self._external_user_ids is not None:
            return
        user_db = self._get_db_path("user.db")
        self._external_user_ids = (
            self._retry_sqlite_read(build_external_user_id_set, user_db)
            if user_db
            else set()
        )
        self._customer_user_ids = (
            self._retry_sqlite_read(build_customer_user_id_set, user_db)
            if user_db
            else set()
        )

    def _ensure_media_index(self):
        """Index locally cached media files by name and size."""
        if self._media_index is not None and time.monotonic() - self._media_index_built_at < 15:
            return
        by_name: dict[str, list[dict]] = {}
        by_stem: dict[str, list[dict]] = {}
        by_size: dict[int, list[dict]] = {}
        if self._media_dir and os.path.isdir(self._media_dir):
            for root, _, files in os.walk(self._media_dir):
                for name in files:
                    path = os.path.join(root, name)
                    try:
                        size = os.path.getsize(path)
                    except OSError:
                        continue
                    rel = os.path.relpath(path, self._media_dir).replace(os.sep, "/")
                    item = {"path": rel, "name": name.casefold(), "size": size}
                    by_name.setdefault(item["name"], []).append(item)
                    by_stem.setdefault(Path(item["name"]).stem.casefold(), []).append(item)
                    by_size.setdefault(size, []).append(item)
        self._media_index = {"name": by_name, "stem": by_stem, "size": by_size}
        self._media_index_built_at = time.monotonic()

    def _ensure_latest_message_map(self):
        """Refresh newest-message timestamps and previews from local DBs."""
        path = self._get_db_path("message.db")
        if not path:
            self._latest_message_map = {}
            self._latest_message_preview_map = {}
            return
        try:
            stat = os.stat(path)
            file_db = self._get_db_path("file.db")
            if file_db:
                file_stat = os.stat(file_db)
                file_signature = (file_stat.st_mtime_ns, file_stat.st_size)
            else:
                file_signature = (0, 0)
            signature = (stat.st_mtime_ns, stat.st_size, *file_signature)
        except OSError:
            self._latest_message_map = {}
            self._latest_message_preview_map = {}
            return
        if signature != self._latest_message_signature:
            self._latest_message_map = self._retry_sqlite_read(get_latest_message_map, path)
            self._latest_message_preview_map = self._retry_sqlite_read(
                get_latest_message_preview_map, path, file_db
            )
            self._latest_message_signature = signature

    @staticmethod
    def _media_kind(row: sqlite3.Row) -> str:
        name = (row["name"] or "").casefold()
        message_type = row["message_type"]
        if message_type == 3 or name.endswith((".mp4", ".mov", ".avi", ".mkv", ".webm")):
            return "video"
        if message_type == 2 or name.endswith((".silk", ".wav", ".amr", ".mp3", ".m4a")):
            return "voice"
        if message_type == 1 or name.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")):
            return "image"
        return "file"

    def _resolve_media_path(self, row: sqlite3.Row) -> Optional[str]:
        self._ensure_media_index()
        index = self._media_index or {}
        kind = self._media_kind(row)
        kind_dir = {"image": "image", "video": "video", "voice": "voice", "file": "file"}[kind]

        def only_kind(items):
            return [item for item in items if item["path"].split("/", 1)[0].casefold() == kind_dir]

        # A generic name such as video.mp4 is shared by many cache entries.
        # The recorded byte size is the reliable discriminator when available.
        candidates = only_kind(index.get("size", {}).get(int(row["size"] or 0), []))
        if not candidates:
            candidates = only_kind(index.get("name", {}).get((row["name"] or "").casefold(), []))
        if not candidates and row["name"]:
            stem = Path(row["name"]).stem.casefold()
            candidates = only_kind(index.get("stem", {}).get(stem, []))
        if not candidates:
            return None

        target_size = int(row["size"] or 0)
        candidates.sort(key=lambda item: abs(item["size"] - target_size))
        return candidates[0]["path"]

    def _archive_relative_path(self, row: sqlite3.Row) -> str:
        """Return a stable, safe archive path for a file-table row."""
        conversation_id = str(row["conversation_id"] or "")
        conversation_key = hashlib.sha1(conversation_id.encode("utf-8")).hexdigest()[:16]
        kind = self._media_kind(row)
        fallback_name = {"image": "image.jpg", "video": "video.mp4", "voice": "voice.silk", "file": "attachment.bin"}[kind]
        original_name = os.path.basename(str(row["name"] or fallback_name).replace("\\", "/"))
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", original_name).strip(" .")
        if not safe_name:
            safe_name = fallback_name
        safe_name = safe_name[:120]
        return os.path.join(
            conversation_key,
            f"{int(row['message_id'])}_{int(row['file_index'])}_{safe_name}",
        ).replace(os.sep, "/")

    def _archive_cached_media(self, row: sqlite3.Row, source_rel: Optional[str]) -> tuple[Optional[str], str]:
        """Copy one cached file into the persistent archive, returning path and storage."""
        archive_rel = self._archive_relative_path(row)
        archive_path = os.path.join(self._media_archive_dir, *archive_rel.split("/"))
        expected_size = int(row["size"] or 0)
        try:
            if os.path.isfile(archive_path) and (not expected_size or os.path.getsize(archive_path) == expected_size):
                return archive_rel, "archive"
        except OSError:
            pass

        if not source_rel or not self._media_dir:
            return None, "archive"
        source_path = os.path.join(self._media_dir, *source_rel.split("/"))
        try:
            if not os.path.isfile(source_path):
                return None, "cache"
            os.makedirs(os.path.dirname(archive_path), exist_ok=True)
            temp_path = f"{archive_path}.tmp-{os.getpid()}-{threading.get_ident()}"
            try:
                shutil.copy2(source_path, temp_path)
                os.replace(temp_path, archive_path)
            finally:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            return archive_rel, "archive"
        except OSError:
            # The UI can still stream directly from the read-only WXWork cache.
            return source_rel, "cache"

    def _ensure_voice_playback(self, archive_rel: str) -> Optional[str]:
        """Create a browser-playable WAV copy while retaining the original Silk."""
        source_path = os.path.join(self._media_archive_dir, *archive_rel.split("/"))
        stem, extension = os.path.splitext(source_path)
        if extension.casefold() not in {"", ".silk"}:
            return None
        wav_path = stem + ".wav"
        try:
            if os.path.isfile(wav_path) and os.path.getmtime(wav_path) >= os.path.getmtime(source_path):
                return os.path.relpath(wav_path, self._media_archive_dir).replace(os.sep, "/")
            import pysilk

            pcm = BytesIO()
            with open(source_path, "rb") as silk_file:
                pysilk.decode(silk_file, pcm, 24000)
            temp_path = f"{wav_path}.tmp-{os.getpid()}-{threading.get_ident()}"
            try:
                with wave.open(temp_path, "wb") as wav_file:
                    wav_file.setnchannels(1)
                    wav_file.setsampwidth(2)
                    wav_file.setframerate(24000)
                    wav_file.writeframes(pcm.getvalue())
                os.replace(temp_path, wav_path)
            finally:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            return os.path.relpath(wav_path, self._media_archive_dir).replace(os.sep, "/")
        except Exception:
            return None

    def sync_cached_media(self, lookback_hours: int = 48, batch_size: int = 500) -> int:
        """Archive locally cached attachments received recently.

        This picks up new files when WXWork writes them into Cache, without
        copying the entire historical cache during startup.
        """
        file_db = self._get_db_path("file.db")
        if not file_db or not self._media_dir or not os.path.isdir(self._media_dir):
            return 0
        cutoff = int(time.time()) - max(1, int(lookback_hours)) * 3600
        conn = sqlite3.connect(file_db)
        try:
            ids = [row[0] for row in conn.execute(
                "SELECT DISTINCT message_id FROM file_table4 "
                "WHERE receive_time >= ? OR message_type = 2 ORDER BY message_id",
                (cutoff,),
            )]
        finally:
            conn.close()
        copied_or_present = 0
        message_db = self._get_db_path("message.db")
        message_conn = sqlite3.connect(message_db) if message_db else None
        try:
            tables = []
            if message_conn:
                tables = [
                    row[0] for row in message_conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                        "('message_table','message_small_table','kf_message_tableV1')"
                    )
                ]
            for start in range(0, len(ids), max(1, batch_size)):
                batch = ids[start : start + batch_size]
                attachments_by_message = self.media_for_messages(batch)
                server_ids_by_message = {}
                if message_conn and tables:
                    placeholders = ",".join("?" for _ in batch)
                    for table in tables:
                        for message_id, server_id in message_conn.execute(
                            f'SELECT message_id, server_id FROM "{table}" WHERE message_id IN ({placeholders})',
                            batch,
                        ):
                            server_ids_by_message[int(message_id)] = int(server_id)
                voice_server_ids = [
                    server_ids_by_message[message_id]
                    for message_id, attachments in attachments_by_message.items()
                    if message_id in server_ids_by_message
                    and any(a.get("kind") == "voice" and a.get("available") and a.get("storage") == "archive" for a in attachments)
                ]
                wecom_transcripts = self._wecom_voice_transcripts(voice_server_ids)
                if wecom_transcripts is not None:
                    self._forget_local_voice_jobs(list(wecom_transcripts))
                for message_id, attachments in attachments_by_message.items():
                    copied_or_present += sum(1 for attachment in attachments if attachment["available"])
                    server_id = server_ids_by_message.get(message_id)
                    if server_id is None or wecom_transcripts is None or server_id in wecom_transcripts:
                        continue
                    voice_attachment = next(
                        (a for a in attachments if a.get("kind") == "voice" and a.get("available") and a.get("storage") == "archive"),
                        None,
                    )
                    if voice_attachment:
                        self._queue_voice_transcription(server_id, voice_attachment["path"])
        finally:
            if message_conn:
                message_conn.close()
        return copied_or_present

    def _transcript_db_path(self) -> str:
        os.makedirs(self._media_archive_dir, exist_ok=True)
        return os.path.join(self._media_archive_dir, "voice_transcripts.sqlite3")

    def _local_voice_transcripts(self, server_ids: list[int]) -> dict[int, dict]:
        if not server_ids:
            return {}
        path = os.path.join(self._media_archive_dir, "voice_transcripts.sqlite3")
        if not os.path.isfile(path):
            return {}
        conn = sqlite3.connect(path)
        try:
            placeholders = ",".join("?" for _ in server_ids)
            return {
                int(row[0]): {"text": row[1] or "", "status": row[2], "error": row[3] or ""}
                for row in conn.execute(
                    f"SELECT server_id, text, status, error FROM voice_transcripts WHERE server_id IN ({placeholders})",
                    server_ids,
                )
            }
        except sqlite3.Error:
            return {}
        finally:
            conn.close()

    def _forget_local_voice_jobs(self, server_ids: list[int]) -> None:
        """Discard stale local jobs when WeCom already has the transcript."""
        ids = [int(value) for value in server_ids if value is not None]
        if not ids:
            return
        path = os.path.join(self._media_archive_dir, "voice_transcripts.sqlite3")
        if not os.path.isfile(path):
            return
        conn = sqlite3.connect(path, timeout=10)
        try:
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"DELETE FROM voice_transcripts WHERE server_id IN ({placeholders})",
                ids,
            )
            conn.commit()
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    def _write_local_voice_transcript(
        self, server_id: int, text: str, status: str, error: str = ""
    ) -> None:
        conn = sqlite3.connect(self._transcript_db_path(), timeout=10)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS voice_transcripts ("
                "server_id INTEGER PRIMARY KEY, text TEXT NOT NULL DEFAULT '', "
                "status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', updated_at INTEGER NOT NULL)"
            )
            conn.execute(
                "INSERT INTO voice_transcripts(server_id,text,status,error,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(server_id) DO UPDATE SET text=excluded.text, status=excluded.status, "
                "error=excluded.error, updated_at=excluded.updated_at",
                (int(server_id), text, status, error[:500], int(time.time())),
            )
            conn.commit()
        finally:
            conn.close()

    def _queue_voice_transcription(self, server_id: int, media_path: str) -> dict:
        if not self._asr_model:
            return {"text": "", "status": "disabled", "error": ""}
        server_id = int(server_id)
        with self._asr_lock:
            existing = self._local_voice_transcripts([server_id]).get(server_id)
            if existing and existing["status"] in {"done", "error"}:
                return existing
            if server_id in self._queued_asr_ids:
                return existing or {"text": "", "status": "pending", "error": ""}
            self._write_local_voice_transcript(server_id, "", "pending")
            self._queued_asr_ids.add(server_id)
            self._asr_queue.put((server_id, media_path))
            if not self._asr_thread or not self._asr_thread.is_alive():
                self._asr_thread = threading.Thread(
                    target=self._asr_worker, name="wecom-voice-asr", daemon=True
                )
                self._asr_thread.start()
        return {"text": "", "status": "pending", "error": ""}

    def _asr_worker(self) -> None:
        model = None
        while True:
            server_id, media_path = self._asr_queue.get()
            temp_wav = None
            try:
                self._write_local_voice_transcript(server_id, "", "processing")
                if model is None:
                    from faster_whisper import WhisperModel

                    model = WhisperModel(
                        self._asr_model,
                        device=self._asr_device,
                        compute_type=self._asr_compute_type,
                    )

                import pysilk

                absolute_media_path = os.path.join(self._media_archive_dir, *media_path.split("/"))
                pcm = BytesIO()
                with open(absolute_media_path, "rb") as silk_file:
                    pysilk.decode(silk_file, pcm, 24000)
                pcm.seek(0)
                with tempfile.NamedTemporaryFile(
                    prefix="wecom-voice-", suffix=".wav", dir=self._media_archive_dir, delete=False
                ) as output:
                    temp_wav = output.name
                    with wave.open(output, "wb") as wav_file:
                        wav_file.setnchannels(1)
                        wav_file.setsampwidth(2)
                        wav_file.setframerate(24000)
                        wav_file.writeframes(pcm.read())

                segments, _ = model.transcribe(
                    temp_wav,
                    language="zh",
                    beam_size=1,
                    vad_filter=True,
                    condition_on_previous_text=False,
                )
                text = "".join(segment.text for segment in segments).strip()
                self._write_local_voice_transcript(server_id, text, "done")
            except Exception as exc:
                self._write_local_voice_transcript(server_id, "", "error", str(exc))
            finally:
                if temp_wav and os.path.exists(temp_wav):
                    try:
                        os.remove(temp_wav)
                    except OSError:
                        pass
                with self._asr_lock:
                    self._queued_asr_ids.discard(server_id)
                self._asr_queue.task_done()

    def _wecom_voice_transcripts(self, server_ids: list[int]) -> Optional[dict[int, str]]:
        message_db = self._get_db_path("message.db")
        ids = [int(value) for value in server_ids if value is not None]
        if not message_db or not ids:
            return {}
        conn = sqlite3.connect(message_db)
        try:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='msg_voice2text'"
            ).fetchone()
            if not table:
                return {}
            placeholders = ",".join("?" for _ in ids)
            return {
                int(row[0]): row[1] or ""
                for row in conn.execute(
                    f"SELECT message_id, text FROM msg_voice2text WHERE message_id IN ({placeholders})",
                    ids,
                )
                if row[1]
            }
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def media_for_message(
        self, message_id: int, conversation_id: Optional[str] = None
    ) -> list[dict]:
        """Return file metadata and local cache paths for one message."""
        return self.media_for_messages([message_id], conversation_id).get(message_id, [])

    def media_for_messages(
        self, message_ids: list[int], conversation_id: Optional[str] = None
    ) -> dict[int, list[dict]]:
        """Return attachments for multiple messages using one DB connection."""
        file_db = self._get_db_path("file.db")
        ids = [int(message_id) for message_id in message_ids if message_id is not None]
        if not file_db or not ids:
            return {}
        conn = sqlite3.connect(file_db)
        conn.row_factory = sqlite3.Row
        try:
            placeholders = ",".join("?" for _ in ids)
            query = (
                "SELECT message_id, file_index, message_type, extension_type, "
                "name, size, receive_time, md5, conversation_id "
                f"FROM file_table4 WHERE message_id IN ({placeholders})"
            )
            params: list = ids
            if conversation_id:
                query += " AND (conversation_id = ? OR conversation_id = '')"
                params.append(conversation_id)
            query += " ORDER BY message_id, file_index"
            result: dict[int, list[dict]] = {}
            for row in conn.execute(query, params):
                source_path = self._resolve_media_path(row)
                path, storage = self._archive_cached_media(row, source_path)
                kind = self._media_kind(row)
                playback_path = (
                    self._ensure_voice_playback(path)
                    if kind == "voice" and path and storage == "archive"
                    else None
                )
                item = {
                    "file_index": row["file_index"],
                    "kind": kind,
                    "name": row["name"] or "",
                    "size": row["size"] or 0,
                    "receive_time": row["receive_time"],
                    "md5": row["md5"] or "",
                    "path": path,
                    "playback_path": playback_path,
                    "storage": storage,
                    "available": path is not None,
                }
                result.setdefault(int(row["message_id"]), []).append(item)
            return result
        finally:
            conn.close()

    def list_sessions(
        self,
        limit: int = 50,
        offset: int = 0,
        keyword: Optional[str] = None,
        session_type: Optional[str] = None,
        session_category: Optional[str] = None,
    ) -> list[dict]:
        """List WeCom sessions/conversations."""
        session_db = self._get_db_path("session.db")
        if not session_db:
            return []
        user_db = self._get_db_path("user.db")
        contact_names = build_contact_name_map(user_db) if user_db else {}
        self._ensure_external_user_ids()
        self._ensure_latest_message_map()
        return self._retry_sqlite_read(
            list_sessions,
            session_db,
            limit=limit,
            offset=offset,
            keyword=keyword,
            session_type=session_type,
            contact_names=contact_names,
            latest_messages=self._latest_message_map,
            latest_message_previews=self._latest_message_preview_map,
            external_user_ids=self._external_user_ids,
            customer_user_ids=self._customer_user_ids,
            session_category=session_category,
        )

    def get_messages(
        self,
        conversation_id: str,
        limit: int = 50,
        offset: int = 0,
        since: Optional[int] = None,
        until: Optional[int] = None,
    ) -> list[dict]:
        """Get messages for a conversation."""
        msg_db = self._get_db_path("message.db")
        if not msg_db:
            return []

        self._ensure_user_map()
        messages = self._retry_sqlite_read(
            get_messages,
            msg_db,
            conversation_id,
            limit=limit,
            offset=offset,
            since=since,
            until=until,
        )

        # Resolve all attachments in one file.db query. Opening file.db once
        # per message made live polling unnecessarily slow.
        attachments_by_message = self.media_for_messages(
            [msg.get("message_id") for msg in messages], conversation_id
        )
        voice_messages = [
            msg for msg in messages
            if any(a.get("kind") == "voice" for a in attachments_by_message.get(msg.get("message_id"), []))
        ]
        server_ids = []
        for msg in voice_messages:
            try:
                server_ids.append(int(msg.get("server_id")))
            except (TypeError, ValueError):
                pass
        wecom_transcripts = self._wecom_voice_transcripts(server_ids)
        transcript_table_readable = wecom_transcripts is not None
        wecom_transcripts = wecom_transcripts or {}
        local_transcripts = self._local_voice_transcripts(server_ids)

        # Enrich with sender names
        for msg in messages:
            sender_id = msg.get("sender_id")
            if sender_id and isinstance(sender_id, int) and sender_id in self._user_map:
                msg["sender_name"] = self._user_map[sender_id]
            attachments = attachments_by_message.get(msg.get("message_id"), [])
            if attachments:
                msg["attachments"] = attachments
                attachment_kinds = {a["kind"] for a in attachments}
                if msg.get("type_name", "").startswith("type_") and len(attachment_kinds) == 1:
                    kind = next(iter(attachment_kinds))
                    msg["type_name"] = "image/file" if kind == "file" else kind
                if (
                    attachment_kinds
                    and not msg.get("merged_forward")
                    and msg.get("content_type") not in (0, 2)
                ):
                    label = "图片" if "image" in attachment_kinds else (
                        "视频" if "video" in attachment_kinds else (
                            "语音" if "voice" in attachment_kinds else "文件"
                        )
                    )
                    msg["content"] = f"[{label}]"

            if any(a.get("kind") == "voice" for a in attachments):
                try:
                    voice_server_id = int(msg.get("server_id"))
                except (TypeError, ValueError):
                    voice_server_id = None
                if voice_server_id is not None and wecom_transcripts.get(voice_server_id):
                    msg["voice_transcript"] = wecom_transcripts[voice_server_id]
                    msg["voice_transcript_source"] = "企微转写"
                    msg["voice_transcript_status"] = "done"
                elif voice_server_id is not None:
                    local = local_transcripts.get(voice_server_id)
                    if not local:
                        voice_attachment = next(a for a in attachments if a.get("kind") == "voice")
                        if transcript_table_readable and voice_attachment.get("available") and voice_attachment.get("storage") == "archive":
                            local = self._queue_voice_transcription(voice_server_id, voice_attachment["path"])
                    if local:
                        msg["voice_transcript"] = local.get("text", "")
                        msg["voice_transcript_status"] = local.get("status", "")
                        msg["voice_transcript_source"] = "本机 Whisper"
                        if local.get("error"):
                            msg["voice_transcript_error"] = local["error"]

        return messages

    def search_messages(
        self,
        keyword: str,
        conversation_id: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict]:
        """Search messages by keyword."""
        msg_db = self._get_db_path("message.db")
        if not msg_db:
            return []

        self._ensure_user_map()
        results = search_messages(msg_db, keyword, conversation_id=conversation_id, limit=limit)

        for msg in results:
            sender_id = msg.get("sender_id")
            if sender_id and isinstance(sender_id, int) and sender_id in self._user_map:
                msg["sender_name"] = self._user_map[sender_id]

        return results

    def contacts(
        self,
        keyword: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict]:
        """List contacts."""
        user_db = self._get_db_path("user.db")
        if not user_db:
            return []
        return list_contacts(user_db, keyword=keyword, limit=limit, offset=offset)

    def group_members(self, conversation_id: str) -> dict[int, str]:
        """Get group members with nicknames."""
        session_db = self._get_db_path("session.db")
        if not session_db:
            return {}
        return get_group_members(session_db, conversation_id)

    def session_count(self) -> int:
        """Get total session count."""
        session_db = self._get_db_path("session.db")
        if not session_db:
            return 0
        return get_session_count(session_db)

    def message_count(self, conversation_id: str) -> int:
        """Get message count for a conversation."""
        msg_db = self._get_db_path("message.db")
        if not msg_db:
            return 0
        return get_message_count(msg_db, conversation_id)
