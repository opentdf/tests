"""Offline tests for the streaming harness primitives and runner (DSPX-5108).

No platform, no SDK: a short Python script stands in for ``cli.sh``. Its
"encrypt" writes a STORED ZIP shaped like a TDF (12-byte IV and 16-byte tag
around each 1000-byte segment) through a non-seekable stream, the way a
streaming SDK does, and its "decrypt" inverts that. ``FAKE`` selects a fault.
"""

import gc
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
import warnings
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

import pytest

import streamharness as sh
import zipinspect
from fixtures import streaming as streaming_plugin
from perf.measure import MeasurementError, Reading
from rangeserve import (
    ExtentStore,
    ManifestTooLarge,
    SparseSink,
    TailView,
    payload_start,
)
from streamharness import (
    Attempt,
    Budget,
    ChildFailed,
    CountedSink,
    EarlyEOF,
    FileSink,
    Plaintext,
    Route,
    Run,
    StreamError,
    StreamTimeout,
    Validator,
    parse_bytes,
)

FAKE_CLI = r"""
import io, json, os, shutil, stat, sys, time, zipfile

op, src, dst = sys.argv[1:4]
fake = os.environ.get("FAKE", "ok")
regular = stat.S_ISREG(os.stat(src).st_mode)
if fake == "hang":
    time.sleep(3600)
if fake == "fail":
    sys.exit("fake cli: boom")
if fake == "write-then-hang":
    with open(os.environ["FAKE_PIDFILE"], "w") as f:
        f.write(f"{os.getpid()}\n")
    with open(dst, "wb") as f:
        f.write(b"x" * 100)
        f.flush()
        if os.environ.get("FAKE_HSPERF") == "1":
            perf_dir = os.path.join(os.environ["TMPDIR"], "hsperfdata_test")
            os.makedirs(perf_dir, exist_ok=True)
            for i in range(1000):
                with open(os.path.join(perf_dir, "1"), "wb") as p:
                    p.write(b"p" * (i + 1))
                time.sleep(0.02)
        time.sleep(3600)
if fake == "regular-only" and not regular:
    sys.exit(f"not a regular file [{src}]")
with open(src, "rb") as f:
    data = f.read(int(os.environ["FAKE_READ"])) if fake == "early-eof" else f.read()
if fake == "spool-fifo" and not regular:
    spool = os.path.join(os.environ["TMPDIR"], "spool")
    with open(spool, "wb") as s:
        s.write(data)
    time.sleep(0.6)
    os.unlink(spool)

if op == "decrypt":
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        manifest = json.loads(z.read("0.manifest.json"))
        payload = z.read("0.payload")
    out, pos = bytearray(), 0
    for s in manifest["encryptionInformation"]["integrityInformation"]["segments"]:
        out += payload[pos + 12 : pos + s["encryptedSegmentSize"] - 16]
        pos += s["encryptedSegmentSize"]
    if fake == "short-write":
        out = out[:-1]
    if fake == "corrupt-fifo" and not regular:
        out[0] ^= 1
    with open(dst, "wb") as f:
        f.write(out)
    sys.exit(0)

if fake == "short-write":
    data = data[:-1]
segs = [data[i : i + 1000] for i in range(0, len(data), 1000)]
manifest = {
    "schemaVersion": "4.3.0",
    "encryptionInformation": {
        "method": {"algorithm": "AES-256-GCM"},
        "keyAccess": [{"type": "wrapped"}],
        "integrityInformation": {
            "segmentHashAlg": "GMAC",
            "rootSignature": {"alg": "HS256"},
            "segmentSizeDefault": 1000,
            "encryptedSegmentSizeDefault": 1028,
            "segments": [
                {"segmentSize": len(s), "encryptedSegmentSize": len(s) + 28}
                for s in segs
            ],
        },
    },
}
with open(dst, "wb") as out, zipfile.ZipFile(out, "w") as z:
    with z.open("0.payload", "w", force_zip64=True) as p:
        for s in segs:
            p.write(bytes(12) + s + bytes(16))
            if fake == "slow-stream":
                p.flush()
                out.flush()
                time.sleep(0.01)
    z.writestr("0.manifest.json", json.dumps(manifest))
"""

N = 50_000


def fake(op: str, **env: str) -> sh.Command:
    def command(src: Path, dst: Path) -> tuple[list[str], dict[str, str]]:
        return [sys.executable, "-c", FAKE_CLI, op, str(src), str(dst)], env

    return command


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


# --- primitives -------------------------------------------------------------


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
    big = Plaintext(2_000_000)  # 2000 segments: a manifest over 64 KiB
    with pytest.raises(ManifestTooLarge):
        sh.run(
            fake("encrypt"),
            src=big,
            dst=CountedSink(tail_ceiling=0),
            scratch=tmp_path,
        )

    kept = tmp_path / "ct.tdf"
    enc = sh.run(
        fake("encrypt"),
        src=Plaintext(N),
        dst=CountedSink(downstream=FileSink(kept), plaintext_length=N),
        scratch=tmp_path,
    )
    start = payload_start(kept)
    assert enc.result.payload_start == start

    store = tmp_path / "store"
    store.mkdir()
    sparse = SparseSink(
        store,
        [(0, start)],
        tail_ceiling=1 << 20,
        payload_start=start,
        plaintext_length=big.length,
        segment_size=1000,
    )
    sink = CountedSink(tail_ceiling=0, downstream=sparse, plaintext_length=big.length)
    r = sh.run(fake("encrypt"), src=big, dst=sink, scratch=tmp_path)
    assert r.result.manifest.segment_count == 2000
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


# --- runner & fault handling ------------------------------------------------


def test_short_input_fails(tmp_path: Path):
    real = Plaintext(N - 10)

    class Lying:
        length = N

        def check(self, start: int, end: int) -> None:
            pass

        def read(self, start: int, end: int) -> bytes:
            return real.read(start, min(end, real.length))

    with pytest.raises(StreamError, match="short of its declared"):
        sh.run(
            fake("encrypt"),
            src=Lying(),
            dst=CountedSink(plaintext_length=N),
            scratch=tmp_path,
        )


def test_cli_that_stops_reading_fails(tmp_path: Path):
    pt = Plaintext(4 << 20)
    with pytest.raises(EarlyEOF):
        sh.run(
            fake("encrypt", FAKE="early-eof", FAKE_READ="1000"),
            src=pt,
            dst=CountedSink(),
            scratch=tmp_path,
        )


def test_sink_failure_fails_and_stops_the_cli(tmp_path: Path):
    class Full:
        def write(self, data: bytes) -> None:
            raise OSError("disk full")

        def close(self) -> None:
            pass

    pidfile = tmp_path.parent / f"{tmp_path.name}.pid"
    started = time.monotonic()
    with pytest.raises(StreamError, match="disk full"):
        sh.run(
            fake("encrypt", FAKE="write-then-hang", FAKE_PIDFILE=str(pidfile)),
            src=Plaintext(N),
            dst=Full(),
            scratch=tmp_path,
            budget=Budget(timeout_s=60),
        )
    assert time.monotonic() - started < 30
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


def test_interrupted_run_stops_the_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pidfile = tmp_path.parent / f"{tmp_path.name}.pid"

    def interrupted(*_: object) -> bool:
        while not (pidfile.exists() and pidfile.read_text().endswith("\n")):
            time.sleep(0.01)
        raise KeyboardInterrupt

    monkeypatch.setattr(sh, "_wait", interrupted)
    gc.collect()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        with pytest.raises(KeyboardInterrupt):
            sh.run(
                fake("encrypt", FAKE="write-then-hang", FAKE_PIDFILE=str(pidfile)),
                src=Plaintext(N),
                dst=CountedSink(),
                scratch=tmp_path,
            )
        gc.collect()
    assert not [w for w in caught if issubclass(w.category, ResourceWarning)]
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


def test_child_failure_fails(tmp_path: Path):
    with pytest.raises(ChildFailed, match="boom"):
        sh.run(
            fake("decrypt", FAKE="fail"),
            src=Plaintext(N),
            dst=Validator(Plaintext(N), N),
            scratch=tmp_path,
        )


def test_timeout_kills_the_cli(tmp_path: Path):
    started = time.monotonic()
    with pytest.raises(StreamTimeout, match="killed after 1s"):
        sh.run(
            fake("encrypt", FAKE="hang"),
            src=Plaintext(N),
            dst=CountedSink(),
            scratch=tmp_path,
            budget=Budget(timeout_s=1),
        )
    assert time.monotonic() - started < 15
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("hsperf", ["0", "1"])
def test_stall_watchdog_kills_mid_stream_hang_before_outer_timeout(
    tmp_path: Path, hsperf: str
):
    pidfile = tmp_path.parent / f"{tmp_path.name}-{hsperf}.pid"
    started = time.monotonic()
    with pytest.raises(StreamTimeout, match="stalled for 0.25s"):
        sh.run(
            fake(
                "encrypt",
                FAKE="write-then-hang",
                FAKE_PIDFILE=str(pidfile),
                FAKE_HSPERF=hsperf,
            ),
            src=Plaintext(N),
            dst=CountedSink(),
            scratch=tmp_path,
            budget=Budget(timeout_s=60, stall_s=0.25),
        )
    assert time.monotonic() - started < 10
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


def test_steady_progress_outlives_stall_window(tmp_path: Path):
    pt = Plaintext(N)
    enc = sh.run(
        fake("encrypt", FAKE="slow-stream"),
        src=pt,
        dst=CountedSink(plaintext_length=N),
        route=Route("file", "fifo"),
        scratch=tmp_path,
        budget=Budget(timeout_s=30, stall_s=0.25),
    )
    assert enc.result.manifest.plaintext_length == N


def test_parse_bytes_and_budget_validation(monkeypatch: pytest.MonkeyPatch):
    assert parse_bytes("0") == 0
    assert parse_bytes("2GiB") == 2 << 30
    assert parse_bytes("2gib") == 2 << 30
    assert parse_bytes("2.5MiB") == int(2.5 * (1 << 20))
    assert parse_bytes("50000000000000001B") == 50_000_000_000_000_001
    for bad in ("", "2GB", "500MB", "-1GiB", "-5", "1.5", "1.5B", "nanGiB", "infB"):
        with pytest.raises(ValueError):
            parse_bytes(bad)

    for bad_t in (0.0, -1.0, float("inf"), float("nan")):
        with pytest.raises(ValueError, match="timeout_s"):
            Budget(timeout_s=bad_t)
        with pytest.raises(ValueError, match="stall_s"):
            Budget(stall_s=bad_t)
    with pytest.raises(ValueError, match="max_rss_bytes"):
        Budget(max_rss_bytes=-1)
    with pytest.raises(ValueError, match="max_scratch_bytes"):
        Budget(max_scratch_bytes=-1)

    monkeypatch.delenv("XT_STREAM_MAX_RSS", raising=False)
    monkeypatch.delenv("XT_STREAM_MAX_SCRATCH", raising=False)
    probe_b = Budget.from_env(5 << 20)
    medium_b = Budget.from_env(2_254_857_830)
    huge_b = Budget.for_size(100 << 30)
    assert probe_b.timeout_s < medium_b.timeout_s < 600.0 < huge_b.timeout_s
    assert probe_b.stall_s == sh.DEFAULT_STALL_S
    assert probe_b.max_rss_bytes is None and probe_b.max_scratch_bytes is None
    assert Budget(stall_s=None).stall_s is None


def test_child_env_quotes_java_tmpdir_with_spaces(tmp_path: Path):
    spaced = tmp_path / "dir with spaces"
    env = sh._child_env({"JAVA_TOOL_OPTIONS": "-Xmx1g"}, spaced)
    assert env["JAVA_TOOL_OPTIONS"] == f"-Xmx1g '-Djava.io.tmpdir={spaced}'"


def test_launcher_errors_map_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def reading_with(
        status: int, *, timed_out: int = 0, exec_errno: int = 0
    ) -> Reading:
        return Reading(status, 1_000_000, 0, 0, 1024, 1024, timed_out, exec_errno)

    def missing_report(*_: object) -> object:
        raise MeasurementError("launcher vanished")

    monkeypatch.setattr(sh, "read_reading", missing_report)
    with pytest.raises(StreamError, match="launcher vanished"):
        sh.run(
            fake("encrypt"), src=Plaintext(1024), dst=CountedSink(), scratch=tmp_path
        )

    monkeypatch.setattr(sh, "read_reading", lambda *_: reading_with(-1, exec_errno=2))
    with pytest.raises(ChildFailed, match="could not start"):
        sh.run(
            fake("encrypt"), src=Plaintext(1024), dst=CountedSink(), scratch=tmp_path
        )

    monkeypatch.setattr(sh, "read_reading", lambda *_: reading_with(-1, timed_out=1))
    with pytest.raises(StreamTimeout, match="killed after"):
        sh.run(
            fake("encrypt"), src=Plaintext(1024), dst=CountedSink(), scratch=tmp_path
        )

    for bad_status, msg in ((-1, "could not determine"), (0x7F, "invalid wait status")):
        monkeypatch.setattr(
            sh, "read_reading", lambda *_, s=bad_status: reading_with(s)
        )
        with pytest.raises(StreamError, match=msg) as exc:
            sh.run(
                fake("encrypt"),
                src=Plaintext(1024),
                dst=CountedSink(),
                scratch=tmp_path,
            )
        assert type(exc.value) is StreamError


def test_rss_budget_exceeded_aborts_dst(tmp_path: Path):
    kept = tmp_path / "out.tdf"
    with pytest.raises(StreamError, match="peak RSS .* over the budget's 0"):
        sh.run(
            fake("encrypt"),
            src=Plaintext(1024),
            dst=FileSink(kept),
            scratch=tmp_path / "scratch",
            budget=Budget(max_rss_bytes=0),
        )
    assert not kept.exists()


def test_wait_escalates_to_sigkill_after_term_grace_when_aborted(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(sh, "TERM_GRACE_S", 0.1)
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('ready', flush=True); time.sleep(60)",
        ],
        stdout=subprocess.PIPE,
    ) as proc:
        assert proc.stdout is not None
        assert proc.stdout.readline() == b"ready\n"
        pump = sh._Pump()
        pump.abort.set()
        started = time.monotonic()
        assert sh._wait(proc, pump, timeout_s=3600.0) is True
        assert time.monotonic() - started < 5.0
        assert proc.returncode == -signal.SIGKILL


def test_stderr_capture_bounds_memory_and_elides_middle(tmp_path: Path):
    cap = sh._StderrCapture(limit=8)
    cap.feed(b"01234567")
    assert cap.text() == "01234567"
    cap.feed(b"89abcdef")
    assert cap.text() == "0123456789abcdef"
    cap.feed(b"XYZ")
    assert cap.text() == "01234567\n[... 3 bytes elided ...]\nbcdefXYZ"

    # End-to-end: a noisy CLI emits far more than 2 * _CAPTURE_BYTES on stderr
    # and exits non-zero; run() keeps head + elision marker + tail without
    # touching scratch.
    noisy_script = (
        "import sys; "
        "sys.stderr.write('HEAD:' + 'a' * 65536 + ':TAIL\\n'); "
        "sys.stderr.flush(); sys.exit(1)"
    )

    def noisy_cmd(_src: Path, _dst: Path) -> tuple[list[str], dict[str, str]]:
        return [sys.executable, "-c", noisy_script], {}

    with pytest.raises(ChildFailed) as exc:
        sh.run(
            noisy_cmd,
            src=Plaintext(1024),
            dst=CountedSink(),
            scratch=tmp_path,
        )
    msg = str(exc.value)
    assert "HEAD:" in msg
    assert "bytes elided" in msg
    assert ":TAIL" in msg
    assert list(tmp_path.iterdir()) == []


def test_file_input_materialization_enforces_scratch_budget(tmp_path: Path):
    real = Plaintext(10 << 20)
    bytes_read = 0

    class CountingSource:
        length = real.length

        def check(self, start: int, end: int) -> None:
            real.check(start, end)

        def read(self, start: int, end: int) -> bytes:
            nonlocal bytes_read
            data = real.read(start, end)
            bytes_read += len(data)
            return data

    cli_called = False

    def should_not_run(src: Path, dst: Path) -> tuple[list[str], dict[str, str]]:
        nonlocal cli_called
        cli_called = True
        return fake("encrypt")(src, dst)

    with pytest.raises(StreamError, match="scratch reached .* over the budget's"):
        sh.run(
            should_not_run,
            src=CountingSource(),
            dst=CountedSink(),
            route=Route("file", "fifo"),
            scratch=tmp_path,
            budget=Budget(max_scratch_bytes=2 << 20),
        )
    assert not cli_called
    assert bytes_read < real.length
    assert list(tmp_path.iterdir()) == []

    # An input within the scratch limit still materializes and reaches the CLI.
    enc = sh.run(
        fake("encrypt"),
        src=Plaintext(N),
        dst=CountedSink(plaintext_length=N),
        route=Route("file", "fifo"),
        scratch=tmp_path,
        budget=Budget(max_scratch_bytes=2 << 20),
    )
    assert enc.result.manifest.plaintext_length == N


def test_surviving_descendant_holding_fifo_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(sh, "_JOIN_S", 0.2)
    pidfile = tmp_path.parent / f"{tmp_path.name}-descendant.pid"
    script = (
        "import os, subprocess, sys; "
        "src, dst = sys.argv[1], sys.argv[2]; "
        "open(src, 'rb').read(); "
        "fd = os.open(dst, os.O_WRONLY); "
        "child = subprocess.Popen("
        "[sys.executable, '-c', 'import time; time.sleep(60)'], "
        "pass_fds=(fd,)); "
        "os.close(fd); "
        f"open({str(pidfile)!r}, 'w').write(f'{{child.pid}}\\n')"
    )

    def leak_cmd(src: Path, dst: Path) -> tuple[list[str], dict[str, str]]:
        return [sys.executable, "-c", script, str(src), str(dst)], {}

    with pytest.raises(StreamError, match="descendant is holding a FIFO open"):
        sh.run(
            leak_cmd,
            src=Plaintext(1024),
            dst=CountedSink(),
            scratch=tmp_path,
        )

    descendant_pid = int(pidfile.read_text())
    deadline = time.monotonic() + 2.0
    while True:
        try:
            os.kill(descendant_pid, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < deadline, (
            f"descendant {descendant_pid} survived run()"
        )
        time.sleep(0.02)
    assert list(tmp_path.iterdir()) == []


def test_rundir_removed_and_original_error_preserved_when_abort_fails(tmp_path: Path):
    class BrokenAbort:
        def write(self, data: bytes) -> None:
            pass

        def close(self) -> None:
            pass

        def abort(self) -> None:
            raise OSError("flush failed during abort")

    with pytest.raises(ChildFailed, match="boom") as exc:
        sh.run(
            fake("decrypt", FAKE="fail"),
            src=Plaintext(N),
            dst=BrokenAbort(),
            scratch=tmp_path,
        )
    assert any("consumer abort also failed" in n for n in exc.value.__notes__)
    assert list(tmp_path.iterdir()) == []


def test_surviving_descendant_holding_stderr_on_file_route_is_diagnosed_and_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(sh, "_JOIN_S", 0.2)
    pidfile = tmp_path.parent / f"{tmp_path.name}-stderr-descendant.pid"
    script = (
        "import subprocess, sys; "
        "src, dst = sys.argv[1], sys.argv[2]; "
        "open(dst, 'wb').write(open(src, 'rb').read()); "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pidfile)!r}, 'w').write(f'{{child.pid}}\\n')"
    )

    def leak_stderr(src: Path, dst: Path) -> tuple[list[str], dict[str, str]]:
        return [sys.executable, "-c", script, str(src), str(dst)], {}

    with pytest.raises(
        StreamError, match="descendant is holding the CLI's stderr open"
    ):
        sh.run(
            leak_stderr,
            src=Plaintext(1024),
            dst=CountedSink(),
            route=Route("file", "file"),
            scratch=tmp_path,
        )

    descendant_pid = int(pidfile.read_text())
    deadline = time.monotonic() + 2.0
    while True:
        try:
            os.kill(descendant_pid, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < deadline, (
            f"descendant {descendant_pid} survived run()"
        )
        time.sleep(0.02)
    assert list(tmp_path.iterdir()) == []


def test_recorded_stuck_reader_kills_descendant_after_reader_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(sh, "_JOIN_S", 0.1)
    pidfile = tmp_path.parent / f"{tmp_path.name}-late-close.pid"
    marker = tmp_path.parent / f"{tmp_path.name}-close-stderr"
    child_script = (
        "import os, pathlib, sys, time\n"
        "marker = pathlib.Path(sys.argv[1])\n"
        "while not marker.exists():\n"
        "    time.sleep(0.01)\n"
        "os.close(2)\n"
        "time.sleep(60)\n"
    )
    script = (
        "import subprocess, sys; "
        "src, dst = sys.argv[1], sys.argv[2]; "
        "open(dst, 'wb').write(open(src, 'rb').read()); "
        f"child = subprocess.Popen([sys.executable, '-c', {child_script!r}, {str(marker)!r}]); "
        f"open({str(pidfile)!r}, 'w').write(f'{{child.pid}}\\n')"
    )

    def leak_stderr(src: Path, dst: Path) -> tuple[list[str], dict[str, str]]:
        return [sys.executable, "-c", script, str(src), str(dst)], {}

    reader_done = threading.Event()
    reader_threads: list[threading.Thread] = []
    original_drain = sh._StderrCapture.drain
    original_text = sh._StderrCapture.text

    def drain(self: sh._StderrCapture, stream: sh.IO[bytes]) -> None:
        reader_threads.append(threading.current_thread())
        try:
            original_drain(self, stream)
        finally:
            reader_done.set()

    def text(self: sh._StderrCapture) -> str:
        marker.touch()
        assert reader_done.wait(2.0)
        reader_threads[0].join(2.0)
        assert not reader_threads[0].is_alive()
        return original_text(self)

    monkeypatch.setattr(sh._StderrCapture, "drain", drain)
    monkeypatch.setattr(sh._StderrCapture, "text", text)
    with pytest.raises(StreamError, match="descendant is holding the CLI's stderr"):
        sh.run(
            leak_stderr,
            src=Plaintext(1024),
            dst=CountedSink(),
            route=Route("file", "file"),
            scratch=tmp_path,
        )

    descendant_pid = int(pidfile.read_text())
    deadline = time.monotonic() + 2.0
    while True:
        try:
            os.kill(descendant_pid, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < deadline, (
            f"descendant {descendant_pid} survived run()"
        )
        time.sleep(0.02)
    assert list(tmp_path.iterdir()) == []


def test_interrupted_join_kills_descendant_holding_stderr_and_normal_run_skips_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pidfile = tmp_path.parent / f"{tmp_path.name}-interrupted-stderr.pid"
    script = (
        "import subprocess, sys; "
        "src, dst = sys.argv[1], sys.argv[2]; "
        "open(dst, 'wb').write(open(src, 'rb').read()); "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pidfile)!r}, 'w').write(f'{{child.pid}}\\n')"
    )

    def leak_stderr(src: Path, dst: Path) -> tuple[list[str], dict[str, str]]:
        return [sys.executable, "-c", script, str(src), str(dst)], {}

    orig_join = threading.Thread.join
    interrupted = False

    def interrupt_once(self: threading.Thread, timeout: float | None = None) -> None:
        nonlocal interrupted
        if not interrupted and timeout is not None and timeout > 5.0:
            interrupted = True
            raise KeyboardInterrupt
        orig_join(self, timeout)

    monkeypatch.setattr(threading.Thread, "join", interrupt_once)
    gc.collect()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        with pytest.raises(KeyboardInterrupt):
            sh.run(
                leak_stderr,
                src=Plaintext(1024),
                dst=CountedSink(),
                route=Route("file", "file"),
                scratch=tmp_path,
            )
        gc.collect()

    assert interrupted
    assert not [w for w in caught if issubclass(w.category, ResourceWarning)]
    descendant_pid = int(pidfile.read_text())
    deadline = time.monotonic() + 2.0
    while True:
        try:
            os.kill(descendant_pid, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < deadline, (
            f"descendant {descendant_pid} survived interrupted run()"
        )
        time.sleep(0.02)
    assert list(tmp_path.iterdir()) == []

    # Normal completed runs leave no live threads for finally and do not signal the group.
    monkeypatch.setattr(threading.Thread, "join", orig_join)
    killed: list[int] = []
    monkeypatch.setattr(sh, "_kill_pgid", killed.append)
    sh.run(
        fake("encrypt"),
        src=Plaintext(N),
        dst=CountedSink(plaintext_length=N),
        route=Route("file", "file"),
        scratch=tmp_path,
    )
    assert killed == []


# --- encrypt, decrypt, probe & pytest plugin --------------------------------


def test_roundtrip_counts_and_validates(tmp_path: Path):
    pt = Plaintext(N)
    kept = tmp_path / "ct.tdf"
    enc = sh.encrypt(
        fake("encrypt"),
        pt,
        route=Route("fifo", "fifo"),
        scratch=tmp_path,
        downstream=FileSink(kept),
    )
    ev = enc.result
    assert enc.bytes_in == N
    assert enc.bytes_out == ev.byte_count == kept.stat().st_size
    assert enc.downstream_result == kept
    assert ev.manifest.segment_count == 50
    assert ev.payload_length == N + 50 * 28

    dec = sh.decrypt(
        fake("decrypt"), kept, pt, N, route=Route("fifo", "fifo"), scratch=tmp_path
    )
    assert dec.result == dec.bytes_out == N
    assert [p.name for p in tmp_path.iterdir()] == ["ct.tdf"]


def test_encrypt_returns_sparse_downstream_store(tmp_path: Path):
    pt = Plaintext(2_000_000)
    reference = tmp_path / "reference.tdf"
    sh.encrypt(
        fake("encrypt"),
        pt,
        route=Route("fifo", "fifo"),
        scratch=tmp_path,
        downstream=FileSink(reference),
    )
    start = payload_start(reference)
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    sparse = SparseSink(
        store_dir,
        [(0, start)],
        tail_ceiling=1 << 20,
        payload_start=start,
        plaintext_length=pt.length,
        segment_size=1000,
    )

    enc = sh.encrypt(
        fake("encrypt"),
        pt,
        route=Route("fifo", "fifo"),
        scratch=tmp_path,
        downstream=sparse,
        tail_ceiling=0,
    )
    store = enc.downstream_result
    assert isinstance(store, ExtentStore)
    assert store.length == enc.bytes_out
    assert store.read(0, start) == reference.read_bytes()[:start]
    store.close()
    assert store._data.closed


@pytest.mark.parametrize("stage", ["factory", "enter", "exit"])
def test_encrypt_aborts_downstream_when_mount_fails(tmp_path: Path, stage: str):
    output = tmp_path / "partial.tdf"
    downstream = FileSink(output)
    downstream.write(b"partial")

    @contextmanager
    def broken_context() -> Iterator[Path]:
        if stage == "enter":
            raise RuntimeError("mount entry failed")
        mounted = tmp_path / "mounted"
        mounted.write_bytes(Plaintext(N)(0, N))
        yield mounted
        raise RuntimeError("mount exit failed")

    def mount(_source: sh.Source):
        if stage == "factory":
            raise RuntimeError("mount factory failed")
        return broken_context()

    with pytest.raises(RuntimeError, match="mount (factory|entry|exit) failed"):
        sh.encrypt(
            fake("encrypt"),
            Plaintext(N),
            route=Route("file", "fifo"),
            scratch=tmp_path,
            downstream=downstream,
            mount=mount,
        )
    assert downstream._f.closed
    assert not output.exists()


@pytest.mark.parametrize("op", ["encrypt", "decrypt"])
def test_wrong_byte_count_fails(tmp_path: Path, op: str):
    pt = Plaintext(N)
    kept = tmp_path / "ct.tdf"
    if op == "decrypt":
        sh.encrypt(
            fake("encrypt"),
            pt,
            route=Route("fifo", "fifo"),
            scratch=tmp_path,
            downstream=FileSink(kept),
        )
    with pytest.raises(StreamError):
        if op == "encrypt":
            sh.encrypt(
                fake("encrypt", FAKE="short-write"),
                pt,
                route=Route("fifo", "fifo"),
                scratch=tmp_path,
                downstream=FileSink(kept),
            )
        else:
            sh.decrypt(
                fake("decrypt", FAKE="short-write"),
                kept,
                pt,
                N,
                route=Route("fifo", "fifo"),
                scratch=tmp_path,
            )
    assert kept.exists() == (op == "decrypt")


def test_probe_falls_back_and_says_why(tmp_path: Path):
    p = sh.probe(
        fake("encrypt", FAKE="regular-only"),
        fake("decrypt", FAKE="spool-fifo"),
        Plaintext(N),
        scratch=tmp_path,
    )
    first_enc, first_dec = p.attempts[0], p.attempts[2]
    assert first_enc.route == Route("fifo", "fifo")
    assert first_enc.error and "not a regular file" in first_enc.error
    assert p.encrypt.route == Route("file", "fifo") and p.encrypt.streams
    assert first_dec.error is None and first_dec.spooled
    assert p.decrypt.route == Route("file", "fifo") and p.decrypt.streams


def test_probe_fails_a_route_that_corrupts_rather_than_refuses(tmp_path: Path):
    with pytest.raises(StreamError, match="differs from the plaintext") as exc:
        sh.probe(
            fake("encrypt"),
            fake("decrypt", FAKE="corrupt-fifo"),
            Plaintext(N),
            scratch=tmp_path,
        )
    assert not isinstance(exc.value, sh.REFUSALS)
    assert list(tmp_path.iterdir()) == []


def test_small_wrapper_tmp_files_do_not_count_as_spooled():
    def run_with(bytes_in: int, peak_tmp: int) -> Attempt:
        r = Run(
            argv=("cli",),
            result=None,
            bytes_in=bytes_in,
            bytes_out=bytes_in,
            wall_s=0.1,
            cpu_s=0.1,
            peak_rss_bytes=1 << 20,
            rss_floor_bytes=1 << 20,
            peak_scratch_bytes=peak_tmp,
            peak_tmp_bytes=peak_tmp,
            stderr="",
        )
        return Attempt("encrypt", Route("fifo", "fifo"), r)

    assert not run_with(4096, 3500).spooled
    assert run_with(50_000, 30_000).spooled


def test_stream_plugin_rejects_xdist_and_bad_env(monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace

    class FakeConfig:
        def __init__(self, *, numprocesses: int | None = None, worker: bool = False):
            self._opts = {"numprocesses": numprocesses}
            if worker:
                self.workerinput = {"workerid": "gw0"}

        def getoption(self, name: str, default: object = None) -> object:
            return self._opts.get(name, default)

    stream_item = cast(pytest.Item, SimpleNamespace(fixturenames=["stream_probe"]))
    core_item = cast(pytest.Item, SimpleNamespace(fixturenames=["encrypted_tdf"]))

    streaming_plugin.pytest_collection_modifyitems(
        cast(pytest.Config, FakeConfig(numprocesses=2)), [core_item]
    )

    with pytest.raises(pytest.UsageError, match="pytest-xdist"):
        streaming_plugin.pytest_collection_modifyitems(
            cast(pytest.Config, FakeConfig(numprocesses=2)), [stream_item]
        )
    with pytest.raises(pytest.UsageError, match="pytest-xdist"):
        streaming_plugin.pytest_collection_modifyitems(
            cast(pytest.Config, FakeConfig(worker=True)), [stream_item]
        )

    monkeypatch.setenv("XT_STREAM_MAX_RSS", "2GB")
    with pytest.raises(pytest.UsageError, match="invalid streaming budget"):
        streaming_plugin.pytest_configure(cast(pytest.Config, FakeConfig()))


def test_stream_probe_summarizes_and_caches_unhashable_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import tdfs

    summaries: list[str] = []
    step_summaries: list[str] = []
    monkeypatch.setattr(streaming_plugin, "PROBE_BYTES", N)
    monkeypatch.setattr(streaming_plugin, "_summaries", summaries)
    monkeypatch.setattr(
        streaming_plugin.report, "append_step_summary", step_summaries.append
    )
    monkeypatch.setattr(
        streaming_plugin,
        "encrypt_command",
        lambda _sdk: fake("encrypt", FAKE="regular-only"),
    )
    monkeypatch.setattr(
        streaming_plugin,
        "decrypt_command",
        lambda _sdk: fake("decrypt", FAKE="spool-fifo"),
    )

    cli = tmp_path / "sdk" / "go" / "dist" / "main" / "cli.sh"
    cli.parent.mkdir(parents=True)
    cli.write_text("#!/bin/sh\n")
    monkeypatch.chdir(tmp_path)

    get_probe = streaming_plugin.make_stream_probe(tmp_path)
    sdk = tdfs.SDK("go", "main")
    first = get_probe(sdk)
    second = get_probe(sdk)

    assert first is second
    assert len(summaries) == len(step_summaries) == 1
    assert "| encrypt (chosen) | file | fifo | **streams** |" in summaries[0]
    assert "| decrypt (chosen) | file | fifo | **streams** |" in summaries[0]
    assert "payload_start" in summaries[0]
    assert not (tmp_path / "stream" / "go-main" / "probe").exists()
