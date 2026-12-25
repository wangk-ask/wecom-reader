import struct
import unittest

from wecom_reader.crypto.decrypt import (
    PAGE_SZ,
    _parse_wal_committed_frames,
    _wal_checksum,
)


class WalSnapshotTests(unittest.TestCase):
    def test_parser_keeps_only_valid_frames_through_last_commit(self):
        magic = 0x377F0682
        salt1, salt2 = 1234, 5678
        header_prefix = struct.pack(">6I", magic, 3007000, PAGE_SZ, 1, salt1, salt2)
        state = _wal_checksum(header_prefix, (0, 0), "little")
        wal = bytearray(header_prefix + struct.pack(">2I", *state))

        expected_pages = [bytes([1]) * PAGE_SZ, bytes([2]) * PAGE_SZ]
        for page_no, db_size, page in (
            (1, 0, expected_pages[0]),
            (2, 2, expected_pages[1]),
            (3, 0, bytes([3]) * PAGE_SZ),  # valid but uncommitted
        ):
            frame_prefix = struct.pack(">4I", page_no, db_size, salt1, salt2)
            state = _wal_checksum(frame_prefix[:8] + page, state, "little")
            wal.extend(frame_prefix + struct.pack(">2I", *state) + page)

        frames, committed_db_size = _parse_wal_committed_frames(bytes(wal))

        self.assertEqual(committed_db_size, 2)
        self.assertEqual(frames, [(1, expected_pages[0]), (2, expected_pages[1])])

    def test_invalid_frame_checksum_stops_snapshot_at_prior_commit(self):
        magic = 0x377F0682
        salt1, salt2 = 1234, 5678
        header_prefix = struct.pack(">6I", magic, 3007000, PAGE_SZ, 1, salt1, salt2)
        state = _wal_checksum(header_prefix, (0, 0), "little")
        wal = bytearray(header_prefix + struct.pack(">2I", *state))
        page = bytes([7]) * PAGE_SZ
        frame_prefix = struct.pack(">4I", 1, 1, salt1, salt2)
        state = _wal_checksum(frame_prefix[:8] + page, state, "little")
        wal.extend(frame_prefix + struct.pack(">2I", *state) + page)
        invalid_prefix = struct.pack(">4I", 2, 2, salt1, salt2)
        wal.extend(invalid_prefix + struct.pack(">2I", 0, 0) + bytes([8]) * PAGE_SZ)

        frames, committed_db_size = _parse_wal_committed_frames(bytes(wal))

        self.assertEqual(committed_db_size, 1)
        self.assertEqual(frames, [(1, page)])


if __name__ == "__main__":
    unittest.main()
