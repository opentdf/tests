"""Offline tests for the streaming harness primitives (DSPX-5108)."""

import io
import json
import zipfile
from pathlib import Path

import pytest

import zipinspect
from rangeserve import (
    ExtentStore,
    ManifestTooLarge,
    SparseSink,
    TailView,
    payload_start,
)
from streamharness import (
    CountedSink,
    FileSink,
    Plaintext,
    StreamError,
    Validator,
)


def _make_tdf(
    plaintext: bytes,
    *,
    seg_size: int = 1000,
    elide_default_sizes: bool = False,
) -> bytes:
    segs = [plaintext[i : i + seg_size] for i in range(0, len(plaintext), seg_size)]
    entries = []
    for s in segs:
        if elide_default_sizes and len(s) == seg_size:
            entries.append({})
        else:
            entries.append({"segmentSize": len(s), "encryptedSegmentSize": len(s) + 28})
    manifest = {
        "schemaVersion": "4.3.0",
        "encryptionInformation": {
            "method": {"algorithm": "AES-256-GCM"},
            "keyAccess": [{"type": "wrapped"}],
            "integrityInformation": {
                "segmentHashAlg": "GMAC",
                "rootSignature": {"alg": "HS256"},
                "segmentSizeDefault": seg_size,
                "encryptedSegmentSizeDefault": seg_size + 28,
                "segments": entries,
            },
        },
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        with z.open("0.payload", "w", force_zip64=True) as p:
            for s in segs:
                p.write(bytes(12) + s + bytes(16))
        z.writestr("0.manifest.json", json.dumps(manifest))
    return buf.getvalue()


def test_plaintext_is_position_derivable():
    pt = Plaintext(10_000)
    whole = pt(0, 10_000)
    assert pt(4093, 1000) == whole[4093:5093]
    assert pt.read(17, 33) == whole[17:33]
    assert Plaintext(10_000)(0, 64) == whole[:64]
    assert Plaintext(10_000, seed=b"other")(0, 64) != whole[:64]
    far = Plaintext(50 << 40)
    assert far(far.length - 5, 5) == far(far.length - 21, 21)[16:]
    with pytest.raises(ValueError):
        Plaintext(-1)
    with pytest.raises(ValueError):
        pt(9_999, 2)


def test_validator_checks_position_and_exact_length():
    pt = Plaintext(2500)
    v = Validator(pt, 2500)
    v.write(pt(0, 1000))
    v.write(pt(1000, 1500))
    assert v.close() == 2500

    short = Validator(pt, 2500)
    short.write(pt(0, 2499))
    with pytest.raises(StreamError, match="ended at 2499 of 2500"):
        short.close()

    over = Validator(pt, 100)
    with pytest.raises(StreamError, match="runs past 100 bytes"):
        over.write(pt(0, 101))

    corrupt = bytearray(pt(0, 500))
    corrupt[321] ^= 1
    bad = Validator(pt, 500)
    with pytest.raises(StreamError, match="differs from the plaintext at byte 321"):
        bad.write(bytes(corrupt))


def test_counted_sink_checks_manifest_and_forwards_to_file_sink(tmp_path: Path):
    pt = Plaintext(2500)(0, 2500)
    tdf = _make_tdf(pt, seg_size=1000, elide_default_sizes=True)
    kept = tmp_path / "ct.tdf"
    sink = CountedSink(downstream=FileSink(kept), plaintext_length=2500)
    for i in range(0, len(tdf), 400):
        sink.write(tdf[i : i + 400])
    ev = sink.close()

    assert sink.downstream_result == kept
    assert ev.byte_count == kept.stat().st_size == len(tdf)
    assert ev.payload_start == payload_start(kept)
    assert ev.manifest.segment_count == 3
    assert ev.manifest.segment_size_default == 1000
    assert ev.manifest.elided_sizes == 2
    assert ev.manifest.plaintext_length == 2500
    assert ev.payload_length == 2500 + 3 * 28

    # Wrong expected length aborts downstream FileSink and leaves no partial file.
    rejected = tmp_path / "rejected.tdf"
    bad_sink = CountedSink(downstream=FileSink(rejected), plaintext_length=2501)
    bad_sink.write(tdf)
    with pytest.raises(StreamError, match="2500 plaintext bytes; 2501 were sent"):
        bad_sink.close()
    assert not rejected.exists()


@pytest.mark.parametrize("manifest_first", [False, True])
def test_counted_sink_reads_wrapped_tail_and_leading_manifest(manifest_first: bool):
    plaintext = Plaintext(2_000_000)(0, 2_000_000)
    tdf = _make_tdf(plaintext, seg_size=1000)
    if manifest_first:
        with zipfile.ZipFile(io.BytesIO(tdf)) as source:
            payload = source.read("0.payload")
            manifest = source.read("0.manifest.json")
        assert len(manifest) > 70_000  # Beyond the head kept for payload offsets.
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as target:
            target.writestr("0.manifest.json", manifest)
            target.writestr("0.payload", payload)
        tdf = out.getvalue()

    sink = CountedSink(tail_ceiling=1 << 20, plaintext_length=len(plaintext))
    for pos in range(0, len(tdf), 4093):
        sink.write(tdf[pos : pos + 4093])
    assert sink._tail_pos > 0
    evidence = sink.close()
    assert evidence.manifest.plaintext_length == len(plaintext)
    assert evidence.manifest.segment_count == 2000
    assert evidence.payload_length == len(plaintext) + 2000 * 28


def test_counted_sink_ceiling_and_sparse_sink_chaining(tmp_path: Path):
    big = Plaintext(2_000_000)(0, 2_000_000)  # 2000 segments: manifest > 64 KiB
    big_tdf = _make_tdf(big, seg_size=1000)

    too_small = CountedSink(tail_ceiling=0)
    too_small.write(big_tdf)
    with pytest.raises(ManifestTooLarge):
        too_small.close()

    kept = tmp_path / "small.tdf"
    kept.write_bytes(_make_tdf(b"x" * 1000, seg_size=1000))
    start = payload_start(kept)

    # Parse the manifest from SparseSink's ExtentStore rather than keeping a
    # second tail buffer: CountedSink's own ceiling=0 could not hold it.
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    sparse = SparseSink(
        store_dir,
        [(0, start)],
        tail_ceiling=1 << 20,
        payload_start=start,
        plaintext_length=len(big),
        segment_size=1000,
    )
    sink = CountedSink(tail_ceiling=0, downstream=sparse, plaintext_length=len(big))
    for i in range(0, len(big_tdf), 65_536):
        sink.write(big_tdf[i : i + 65_536])
    ev = sink.close()
    assert ev.manifest.segment_count == 2000
    assert isinstance(sink.downstream_result, ExtentStore)
    assert sink.downstream_result.length == sink.count
    sink.downstream_result.close()


def test_manifest_summary_streams_and_resolves_late_defaults(
    monkeypatch: pytest.MonkeyPatch,
):
    tdf = _make_tdf(bytes(2_000_000), seg_size=1000, elide_default_sizes=True)
    with zipfile.ZipFile(io.BytesIO(tdf)) as z:
        payload = z.read("0.payload")
        manifest = json.loads(z.read("0.manifest.json"))
    integrity = manifest["encryptionInformation"]["integrityInformation"]
    segments = integrity.pop("segments")
    for segment in segments:
        segment["hash"] = "x" * 44
    integrity.clear()
    integrity.update(
        segments=segments,
        segmentSizeDefault=1000,
        encryptedSegmentSizeDefault=1028,
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("0.payload", payload)
        z.writestr("0.manifest.json", json.dumps(manifest))

    largest_read = 0
    original_read = TailView.read

    def tracked_read(view: TailView, n: int) -> bytes:
        nonlocal largest_read
        largest_read = max(largest_read, n)
        return original_read(view, n)

    monkeypatch.setattr(TailView, "read", tracked_read)
    sink = CountedSink(plaintext_length=2_000_000)
    sink.write(out.getvalue())
    assert sink.close().manifest.elided_sizes == 2000
    assert largest_read <= zipinspect.MAX_EOCD_SEARCH


def test_counted_sink_rejects_compensating_segment_size_errors():
    tdf = _make_tdf(bytes(2000), seg_size=1000)
    with zipfile.ZipFile(io.BytesIO(tdf)) as z:
        payload = z.read("0.payload")
        manifest = json.loads(z.read("0.manifest.json"))
    segments = manifest["encryptionInformation"]["integrityInformation"]["segments"]
    segments[0]["encryptedSegmentSize"] += 1
    segments[1]["encryptedSegmentSize"] -= 1
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("0.payload", payload)
        z.writestr("0.manifest.json", json.dumps(manifest))

    sink = CountedSink(plaintext_length=2000)
    sink.write(out.getvalue())
    with pytest.raises(StreamError, match="manifest segment 0.*expected 28 bytes"):
        sink.close()
