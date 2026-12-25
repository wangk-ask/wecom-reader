"""wxSQLite3 AES-128-CBC database decryption for WeCom (企业微信).

Encryption parameters (from wechat-decrypt wxwork_crypto.py):
- Algorithm: AES-128-CBC per page
- Key derivation: MD5(raw_key + page_no_le32 + "sAlT")
- IV derivation: MD5 of pseudo-random initkey based on page_no
- No HMAC, no reserve area (unlike SQLCipher)
"""

import hashlib
import os
import struct
import time

from Cryptodome.Cipher import AES

PAGE_SZ = 4096
SQLITE_HDR = b"SQLite format 3\x00"
WXSQLITE3_SALT = b"sAlT"


def _modmult(a: int, b: int, c: int, m: int, s: int) -> int:
    """Modular multiplication matching SQLite3MultipleCiphers."""
    q = s // a
    s = b * (s - a * q) - c * q
    if s < 0:
        s += m
    return s


def generate_initial_vector(page_no: int) -> bytes:
    """Generate per-page IV matching sqlite3mcGenerateInitialVector()."""
    z = page_no + 1
    initkey = bytearray(16)
    for idx in range(4):
        z = _modmult(52774, 40692, 3791, 2147483399, z)
        initkey[idx * 4 : idx * 4 + 4] = struct.pack("<I", z & 0xFFFFFFFF)
    return hashlib.md5(initkey).digest()


def derive_page_key(raw_key: bytes, page_no: int) -> bytes:
    """Derive per-page AES-128 key from raw_key and page number."""
    if len(raw_key) != 16:
        raise ValueError("wxSQLite3 AES-128 raw key must be 16 bytes")
    material = raw_key + struct.pack("<I", page_no) + WXSQLITE3_SALT
    return hashlib.md5(material).digest()


def is_plain_sqlite(page: bytes) -> bool:
    """Check if page starts with SQLite header (unencrypted)."""
    return page[: len(SQLITE_HDR)] == SQLITE_HDR


def has_wxsqlite3_plain_header_fragment(page: bytes) -> bool:
    """Check for wxSQLite3 AES mode: header bytes 16..23 kept in plaintext."""
    if len(page) < 24:
        return False
    header = page[16:24]
    page_size = (header[0] << 8) | header[1]
    if page_size == 1:
        page_size = 65536
    return (
        512 <= page_size <= 65536
        and (page_size & (page_size - 1)) == 0
        and header[5] == 0x40
        and header[6] == 0x20
        and header[7] == 0x20
    )


def is_wxsqlite3_aes128_page1(page: bytes) -> bool:
    """Check if page 1 is wxSQLite3 AES-128 encrypted."""
    return not is_plain_sqlite(page) and has_wxsqlite3_plain_header_fragment(page)


def _decrypt_aes128_cbc(raw_key: bytes, page_no: int, data: bytes) -> bytes:
    page_key = derive_page_key(raw_key, page_no)
    iv = generate_initial_vector(page_no)
    return AES.new(page_key, AES.MODE_CBC, iv).decrypt(data)


def decrypt_page(raw_key: bytes, page_data: bytes, page_no: int) -> bytes:
    """Decrypt one wxSQLite3 AES-128-CBC page."""
    if len(page_data) != PAGE_SZ:
        raise ValueError(f"page must be exactly {PAGE_SZ} bytes")

    data = bytearray(page_data)
    if page_no == 1 and has_wxsqlite3_plain_header_fragment(data):
        db_header_fragment = bytes(data[16:24])
        data[16:24] = data[8:16]
        decrypted_tail = _decrypt_aes128_cbc(raw_key, page_no, bytes(data[16:]))
        data[16:] = decrypted_tail
        if bytes(data[16:24]) != db_header_fragment:
            raise ValueError("wxSQLite3 AES-128 key validation failed")
        data[:16] = SQLITE_HDR
        return bytes(data)

    return _decrypt_aes128_cbc(raw_key, page_no, bytes(data))


def looks_like_sqlite_page1(page: bytes) -> bool:
    """Verify decrypted page looks like a valid SQLite page 1."""
    if page[: len(SQLITE_HDR)] != SQLITE_HDR:
        return False
    if len(page) < 108:
        return False
    btree_page_type = page[100]
    return btree_page_type in (0x02, 0x05, 0x0A, 0x0D)


def verify_key(raw_key: bytes, page1: bytes) -> bool:
    """Verify raw_key can decrypt page 1."""
    if len(raw_key) != 16 or len(page1) < PAGE_SZ:
        return False
    try:
        decrypted = decrypt_page(raw_key, page1[:PAGE_SZ], 1)
    except (ValueError, KeyError):
        return False
    return looks_like_sqlite_page1(decrypted)


def decrypt_database(db_path: str, out_path: str, raw_key: bytes) -> None:
    """Decrypt an entire wxSQLite3 AES-128-CBC database file."""
    size = os.path.getsize(db_path)
    total_pages = (size + PAGE_SZ - 1) // PAGE_SZ
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    # Replace the previous snapshot atomically.  The web reader may open the
    # decrypted database while a host-side watcher is refreshing it.  Writing
    # directly to out_path would expose a partially decrypted SQLite file and
    # produce transient "malformed database" errors.
    temp_path = f"{out_path}.tmp-{os.getpid()}"
    try:
        with open(db_path, "rb") as fin, open(temp_path, "wb") as fout:
            for page_no in range(1, total_pages + 1):
                page = fin.read(PAGE_SZ)
                if not page:
                    break
                if len(page) < PAGE_SZ:
                    page += b"\x00" * (PAGE_SZ - len(page))
                fout.write(decrypt_page(raw_key, page, page_no))
        os.replace(temp_path, out_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def _wal_checksum(data: bytes, state: tuple[int, int], byte_order: str) -> tuple[int, int]:
    """Compute SQLite's rolling WAL checksum for an 8-byte-aligned buffer."""
    if len(data) % 8:
        raise ValueError("WAL checksum input must be a multiple of 8 bytes")
    s0, s1 = state
    for offset in range(0, len(data), 8):
        x0 = int.from_bytes(data[offset : offset + 4], byte_order)
        x1 = int.from_bytes(data[offset + 4 : offset + 8], byte_order)
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


def _parse_wal_committed_frames(wal: bytes):
    """Return validated encrypted page frames up to the last WAL commit.

    SQLite leaves the 32-byte WAL header and 24-byte frame headers readable.
    Each committed frame's page payload remains encrypted and can be decrypted
    with the same wxSQLite3 page number cipher as a main-database page.
    """
    if len(wal) < 32:
        return [], 0
    magic, version, page_size, _, salt1, salt2, header_c1, header_c2 = struct.unpack(
        ">8I", wal[:32]
    )
    if magic not in (0x377F0682, 0x377F0683) or version != 3007000:
        return [], 0
    if page_size == 1:
        page_size = 65536
    if page_size != PAGE_SZ:
        return [], 0

    byte_order = "little" if magic == 0x377F0682 else "big"
    checksum = _wal_checksum(wal[:24], (0, 0), byte_order)
    if checksum != (header_c1, header_c2):
        return [], 0

    frame_size = 24 + page_size
    complete_frames = (len(wal) - 32) // frame_size
    frames = []
    commit_end = 0
    committed_db_size = 0
    offset = 32
    for _ in range(complete_frames):
        frame_header = wal[offset : offset + 24]
        page_data = wal[offset + 24 : offset + frame_size]
        page_no, db_size, frame_salt1, frame_salt2, frame_c1, frame_c2 = struct.unpack(
            ">6I", frame_header
        )
        if page_no == 0 or (frame_salt1, frame_salt2) != (salt1, salt2):
            break
        checksum = _wal_checksum(frame_header[:8] + page_data, checksum, byte_order)
        if checksum != (frame_c1, frame_c2):
            break
        frames.append((page_no, page_data))
        if db_size:
            commit_end = len(frames)
            committed_db_size = db_size
        offset += frame_size

    if not commit_end:
        return [], 0
    return frames[:commit_end], committed_db_size


def _stat_signature(path: str):
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def _read_stable_db_and_wal(db_path: str, wal_path: str, attempts: int = 5):
    """Read a pair of source files only when neither changed during the copy."""
    for attempt in range(attempts):
        before_db = _stat_signature(db_path)
        before_wal = _stat_signature(wal_path)
        if before_db is None:
            raise FileNotFoundError(db_path)
        try:
            with open(db_path, "rb") as handle:
                db_data = handle.read()
            wal_data = b""
            if before_wal is not None:
                with open(wal_path, "rb") as handle:
                    wal_data = handle.read()
        except OSError:
            if attempt + 1 == attempts:
                raise
            time.sleep(0.02)
            continue
        if before_db == _stat_signature(db_path) and before_wal == _stat_signature(wal_path):
            return db_data, wal_data
        time.sleep(0.02)
    raise RuntimeError("WeCom database changed continuously while taking a WAL snapshot")


def decrypt_database_with_wal(
    db_path: str, wal_path: str, out_path: str, raw_key: bytes
) -> int:
    """Decrypt an encrypted database and overlay its latest committed WAL pages.

    Returns the number of WAL frames applied. The source database and WAL are
    read-only. The resulting plaintext database is replaced atomically.
    """
    db_data, wal_data = _read_stable_db_and_wal(db_path, wal_path)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    temp_path = f"{out_path}.tmp-{os.getpid()}"
    applied = 0
    try:
        with open(temp_path, "wb") as output:
            total_pages = (len(db_data) + PAGE_SZ - 1) // PAGE_SZ
            for page_no in range(1, total_pages + 1):
                page = db_data[(page_no - 1) * PAGE_SZ : page_no * PAGE_SZ]
                if len(page) < PAGE_SZ:
                    page += b"\x00" * (PAGE_SZ - len(page))
                output.write(decrypt_page(raw_key, page, page_no))

        frames, committed_db_size = _parse_wal_committed_frames(wal_data)
        if frames:
            with open(temp_path, "r+b") as output:
                for page_no, encrypted_page in frames:
                    if page_no > committed_db_size:
                        continue
                    output.seek((page_no - 1) * PAGE_SZ)
                    output.write(decrypt_page(raw_key, encrypted_page, page_no))
                    applied += 1
                output.truncate(committed_db_size * PAGE_SZ)
        os.replace(temp_path, out_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
    return applied


def snapshot_plain_database_with_wal(db_path: str, wal_path: str, out_path: str) -> int:
    """Copy a plaintext SQLite database with its latest committed WAL pages."""
    db_data, wal_data = _read_stable_db_and_wal(db_path, wal_path)
    frames, committed_db_size = _parse_wal_committed_frames(wal_data)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    temp_path = f"{out_path}.tmp-{os.getpid()}"
    applied = 0
    try:
        with open(temp_path, "wb") as output:
            output.write(db_data)
        if frames:
            with open(temp_path, "r+b") as output:
                for page_no, page_data in frames:
                    if page_no > committed_db_size:
                        continue
                    output.seek((page_no - 1) * PAGE_SZ)
                    output.write(page_data)
                    applied += 1
                output.truncate(committed_db_size * PAGE_SZ)
        os.replace(temp_path, out_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
    return applied
