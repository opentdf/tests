"""Offline tests for the memoized encryption fixture."""

from pathlib import Path
from typing import Any, cast

import tdfs
from fixtures.encryption import EncryptFactory


class RecordingSDK:
    """Small duck-typed SDK that records which plaintexts were encrypted."""

    def __init__(self) -> None:
        self.inputs: list[Path] = []

    def __str__(self) -> str:
        return "fake@main"

    def encrypt(self, pt_file: Path, ct_file: Path, **_: Any) -> None:
        self.inputs.append(pt_file)
        ct_file.write_bytes(pt_file.read_bytes())


def test_cache_distinguishes_plaintexts(tmp_path: Path):
    small = tmp_path / "test-plain-small.txt"
    medium = tmp_path / "test-plain-medium.txt"
    small.write_bytes(b"small")
    medium.write_bytes(b"medium")
    cache: dict[tuple, Path] = {}
    sdk_impl = RecordingSDK()
    sdk = cast(tdfs.SDK, sdk_impl)

    small_ct = EncryptFactory("roundtrip", small, tmp_path, cache)(sdk)
    medium_ct = EncryptFactory("roundtrip", medium, tmp_path, cache)(sdk)

    assert sdk_impl.inputs == [small, medium]
    assert small_ct != medium_ct
    assert "test-plain-small" in small_ct.name
    assert "test-plain-medium" in medium_ct.name
    assert small_ct.read_bytes() == b"small"
    assert medium_ct.read_bytes() == b"medium"


def test_cache_still_shares_identical_plaintext_and_parameters(tmp_path: Path):
    plaintext = tmp_path / "test-plain-small.txt"
    plaintext.write_bytes(b"same input")
    cache: dict[tuple, Path] = {}
    sdk_impl = RecordingSDK()
    sdk = cast(tdfs.SDK, sdk_impl)

    first = EncryptFactory("first-test", plaintext, tmp_path, cache)(sdk)
    second = EncryptFactory("second-test", plaintext, tmp_path, cache)(sdk)

    assert first == second
    assert sdk_impl.inputs == [plaintext]


def test_long_branch_refs_stay_bounded_and_distinct(tmp_path: Path):
    class NamedSDK(RecordingSDK):
        def __init__(self, label: str) -> None:
            super().__init__()
            self._sdk_label = label

        def __str__(self) -> str:
            return self._sdk_label

    plaintext = tmp_path / "test-plain-chunky.txt"
    plaintext.write_bytes(b"payload")
    cache: dict[tuple, Path] = {}
    branch = "DSPX-5816-pqc-session-encryption-mechanism-defaults"
    enc_sdk = cast(tdfs.SDK, NamedSDK(f"java@{branch}"))
    dec_go = cast(tdfs.SDK, NamedSDK(f"go@{branch}"))
    dec_js = cast(tdfs.SDK, NamedSDK(f"js@{branch}"))
    factory = EncryptFactory(
        "test_root_signature_control_rewrite_roundtrips", plaintext, tmp_path, cache
    )

    ct_file = factory(enc_sdk)
    mutated = ct_file.with_name(
        f"{ct_file.stem}-identity_payload-identity_manifest.tdf"
    )
    rt_go = factory.rt_file(mutated, dec_go, variant="identity")
    rt_js = factory.rt_file(mutated, dec_js, variant="identity")
    rt_go_alt = factory.rt_file(mutated, dec_go, variant="untouched")

    assert ct_file.suffix == ".tdf"
    assert len(ct_file.name.encode("utf-8")) <= 140
    assert len(mutated.name.encode("utf-8")) <= 200
    for rt in (rt_go, rt_js, rt_go_alt):
        assert rt.suffix == ".untdf"
        assert len(rt.name.encode("utf-8")) <= 180
        # Headroom for otdfctl's .<name>.tmp-<16hex> atomic temp file
        assert len(f".{rt.name}.tmp-0123456789abcdef".encode()) < 255
    assert len({rt_go, rt_js, rt_go_alt}) == 3
