"""Unit tests for fixtures/sparse.py (DSPX-5545)."""

import argparse

import pytest

import test_partial_decrypt
from fixtures import sparse


class TestSizeParsing:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("2MiB", 2 << 20),
            ("100GiB+112KiB", (100 << 30) + (112 << 10)),
            ("4.5GiB+112KiB", int(4.5 * (1 << 30)) + (112 << 10)),
        ],
    )
    def test_valid_sizes(self, text: str, expected: int) -> None:
        assert sparse._size(text) == expected

    @pytest.mark.parametrize("text", ["", "0", "-1MiB", "10GB", "1GiB+"])
    def test_invalid_sizes_raise(self, text: str) -> None:
        with pytest.raises(argparse.ArgumentTypeError):
            sparse._size(text)


class TestPlanRanges:
    def test_small_size_omits_wide_boundaries(self) -> None:
        n = 10 << 20
        seg = 2 << 20
        names = sparse.range_names(n)
        assert "crosses-4GiB" not in names
        assert "crosses-64GiB" not in names
        ranges = sparse.plan_ranges(n, seg, seed=42)
        assert list(ranges) == names
        assert ranges["first-segment"] == (0, seg)
        assert ranges["last-segment"] == (n - seg, n)

    def test_short_last_segment_and_wide_boundaries(self) -> None:
        n = (100 << 30) + (112 << 10)
        seg = 2 << 20
        ranges = sparse.plan_ranges(n, seg, seed=7)
        assert list(ranges) == sparse.range_names(n)
        assert ranges["last-segment"] == (100 << 30, n)
        assert ranges["crosses-4GiB"] == (2**32 - sparse.NEAR, 2**32 + sparse.NEAR)
        assert ranges["crosses-64GiB"] == (2**36 - sparse.NEAR, 2**36 + sparse.NEAR)
        for start, end in ranges.values():
            assert 0 <= start < end <= n

    def test_deterministic_for_seed(self) -> None:
        n = (5 << 30) + (112 << 10)
        seg = 2 << 20
        assert sparse.plan_ranges(n, seg, seed=123) == sparse.plan_ranges(
            n, seg, seed=123
        )

    def test_rejects_fewer_than_two_segments(self) -> None:
        with pytest.raises(ValueError, match="less than two"):
            sparse.plan_ranges(3 << 20, 2 << 20, seed=0)


class TestGateAndMarkdown:
    def test_gate_requires_encrypt_and_decrypt_pass(self) -> None:
        enc = {"op": "encrypt", "outcome": "passed"}
        dec = {"op": "decrypt", "outcome": "passed"}
        skip_enc = {"op": "encrypt", "outcome": "skipped"}
        skip_dec = {"op": "decrypt", "outcome": "skipped"}

        assert sparse._gate([enc, dec]) is None
        assert "encrypt" in (sparse._gate([skip_enc, dec]) or "")
        assert "decrypt" in (sparse._gate([enc, skip_dec]) or "")
        assert sparse._gate([skip_enc, skip_dec]) is not None

    def test_markdown_formats_tables_and_escapes_pipes(self) -> None:
        s = sparse.Settings(
            size=(100 << 30) + (112 << 10), seed=99, segment_size=None, timeout_s=7200.0
        )
        rows = [
            {
                "op": "encrypt",
                "sdk": "go@main",
                "outcome": "passed",
                "route": "fifo->fifo",
                "payload_start": 47,
                "segment_size": 2 << 20,
                "segment_count": 51201,
                "manifest_bytes": 4 << 20,
                "wall_s": 200.0,
                "throughput_bps": 500 << 20,
                "peak_rss_bytes": 80 << 20,
                "retained_bytes": 60 << 20,
                "peak_disk_bytes": 60 << 20,
                "disk_bound_bytes": 76 << 20,
            },
            {
                "op": "decrypt",
                "encrypt": "go@main",
                "decrypt": "js@main",
                "range": "first-segment",
                "start": 0,
                "end": 2 << 20,
                "outcome": "skipped",
                "reason": "a|b\nc",
            },
        ]
        md = sparse.markdown(s, rows)
        assert "Seed 99" in md
        assert "go@main" in md
        assert "skipped: a\\|b c" in md

    @pytest.mark.parametrize(
        "output",
        [
            b"gcm.Open failed: cipher: message authentication failed",
            b"javax.crypto.AEADBadTagException: Tag mismatch!",
            b"Error: Cipher job failed",
        ],
    )
    def test_segment_rejected_matches_sdk_gcm_errors(self, output: bytes) -> None:
        assert test_partial_decrypt.SEGMENT_REJECTED.search(output) is not None
