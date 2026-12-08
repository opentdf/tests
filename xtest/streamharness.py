"""Stream an SDK CLI's input and output instead of storing them (DSPX-5108).

A 100 GiB-50 TiB test cannot keep a plaintext, a ciphertext and a decrypted
copy on the runner. Here the plaintext is generated on demand and fed to the
CLI through a FIFO, and the CLI's output is drained from another FIFO into a
consumer that counts it and keeps only bounded evidence:

- :class:`Plaintext` is an AES-128-CTR keystream: any ``(offset, length)`` is
  computable directly at GB/s, and it is a :class:`rangeserve.Source` so it can
  be served over HTTP or mounted as a file.
- :class:`CountedSink` counts a TDF as it passes, keeps its last
  ``tail_ceiling`` bytes, and at close parses the central directory and
  manifest out of them, optionally forwarding chunks to a downstream consumer
  such as :class:`rangeserve.SparseSink`.
- :class:`Validator` checks decrypted output against the generator by position.
- :func:`run` runs one CLI invocation under a :class:`Budget`, recording wall
  time, CPU time, peak RSS and peak scratch use.
- :func:`probe` finds which of a FIFO and a regular file each CLI accepts as
  input and as output, falling back until a route streams.
"""

from __future__ import annotations

import errno
import hashlib
import io
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import IO, Any, Literal, Protocol

import ijson
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import zipinspect
from perf.measure import (
    DEFAULT_TIMEOUT_S,
    LAUNCHER_GRACE_S,
    STARTUP_TIMEOUT_S,
    TERM_GRACE_S,
    MeasurementError,
    launcher_command,
    read_reading,
    stop_launcher,
    timeout_for_size,
    validate_timeout,
)
from rangeserve import (
    HEAD_MAX,
    PAYLOAD_GCM_OVERHEAD,
    ExtentStore,
    FullFile,
    ManifestTooLarge,
    Source,
    SourceReader,
    SparseSink,
    TailView,
)

_CHUNK = 1 << 20
_POLL_S = 0.01
_SCRATCH_SAMPLE_S = 0.05
#: Head and tail bytes kept when quoting a failing CLI's stderr.
_CAPTURE_BYTES = 16 << 10
#: How long an I/O thread may outlive the CLI. Only a descendant still holding
#: a FIFO open after the CLI exits can use it up.
_JOIN_S = 30.0

#: Holds the manifest of a 100 GiB TDF with 2 MiB segments (~5 MB) many times
#: over. At 50 TiB the manifest is ~2.6 GB; size the ceiling to the run.
DEFAULT_TAIL_CEILING = 64 << 20


class StreamError(Exception):
    """A streamed run or consumer did not do what was asked."""


class EarlyEOF(StreamError):
    """The CLI stopped reading its input before the end."""


class ChildFailed(StreamError):
    """The CLI could not start, exited non-zero, or wrote no output."""


class StreamTimeout(StreamError):
    """The CLI stalled or ran past the budget's timeout and was killed."""


# --- input ------------------------------------------------------------------


class Plaintext:
    """Deterministic bytes, computable at any offset: an AES-128-CTR keystream.

    Block ``i`` is ``AES(key, i)``, so ``self(offset, n)`` starts the counter
    at ``offset // 16`` and never generates what precedes it. A 128-bit
    counter reaches far past 50 TiB. Not the line format ``pt_file`` writes,
    which breaks at ~931 GiB (DSPX-4735).

    Call it as ``(offset, length) -> bytes``, or use it as a
    :class:`rangeserve.Source`.
    """

    def __init__(self, length: int, *, seed: bytes = b"DSPX-5108"):
        if length < 0:
            raise ValueError(f"length must be non-negative, got {length}")
        self.length = length
        self._key = hashlib.sha256(seed).digest()[:16]

    def __call__(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > self.length:
            raise ValueError(
                f"bytes {offset}-{offset + length} are outside 0-{self.length}"
            )
        block, skip = divmod(offset, 16)
        ctr = modes.CTR(block.to_bytes(16, "big"))
        enc = Cipher(algorithms.AES(self._key), ctr).encryptor()
        return enc.update(bytes(skip + length))[skip:]

    def check(self, start: int, end: int) -> None:
        pass

    def read(self, start: int, end: int) -> bytes:
        return self(start, end - start)


# --- output -----------------------------------------------------------------


class Consumer[T](Protocol):
    """Anything fed with ``write`` in stream order and finished with ``close``.

    An optional ``abort()`` is called instead of ``close`` when the run fails.
    """

    def write(self, data: bytes, /) -> object: ...

    def close(self) -> T: ...


def _abort(consumer: object) -> None:
    abort = getattr(consumer, "abort", None)
    if callable(abort):
        abort()


class FileSink:
    """Keep a full copy, for a control small enough to store. Abort removes it."""

    def __init__(self, path: Path):
        self.path = path
        self._f = path.open("wb")

    def write(self, data: bytes) -> None:
        self._f.write(data)

    def close(self) -> Path:
        self._f.close()
        return self.path

    def abort(self) -> None:
        self._f.close()
        self.path.unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class ManifestSummary:
    """A TDF manifest with its per-segment array reduced to totals and counts.

    A segment with no explicit size counts at the manifest-level default, as
    readers resolve it.
    """

    size: int
    segment_count: int
    segment_size_default: int
    #: Segments that left a size to the manifest-level default.
    elided_sizes: int
    plaintext_length: int
    encrypted_length: int

    @classmethod
    def parse(
        cls, f: zipinspect.Seekable, entry: zipinspect.CentralDirectoryEntry
    ) -> ManifestSummary:
        """Reduce the manifest from bounded reads without retaining its segments."""

        def reader() -> _EntryReader:
            _, start = zipinspect.read_local_file_header(f, entry.local_header_offset)
            return _EntryReader(f, start, entry.compressed_size)

        # Defaults may follow the segments in JSON. Find them first so the
        # segment pass never needs to retain unresolved entries.
        seg_default = enc_default = 0
        found: set[str] = set()
        prefix = "encryptionInformation.integrityInformation."
        for path, event, value in ijson.parse(reader()):
            if path == prefix + "segmentSizeDefault" and event in ("number", "null"):
                seg_default = int(value or 0)
                found.add("segmentSizeDefault")
            elif path == prefix + "encryptedSegmentSizeDefault" and event in (
                "number",
                "null",
            ):
                enc_default = int(value or 0)
                found.add("encryptedSegmentSizeDefault")
            if len(found) == 2:
                break

        elided = plaintext = encrypted = segment_count = 0
        for s in ijson.items(
            reader(), "encryptionInformation.integrityInformation.segments.item"
        ):
            pt, ct = s.get("segmentSize"), s.get("encryptedSegmentSize")
            pt_size = seg_default if pt is None else int(pt)
            ct_size = enc_default if ct is None else int(ct)
            if ct_size - pt_size != PAYLOAD_GCM_OVERHEAD:
                raise StreamError(
                    f"manifest segment {segment_count} has {pt_size} plaintext "
                    f"bytes and {ct_size} ciphertext bytes; expected "
                    f"{PAYLOAD_GCM_OVERHEAD} bytes of AES-GCM overhead"
                )
            elided += pt is None or ct is None
            plaintext += pt_size
            encrypted += ct_size
            segment_count += 1
        return cls(
            size=entry.compressed_size,
            segment_count=segment_count,
            segment_size_default=seg_default,
            elided_sizes=elided,
            plaintext_length=plaintext,
            encrypted_length=encrypted,
        )


@dataclass(frozen=True, slots=True)
class TdfEvidence:
    """What a :class:`CountedSink` keeps of a TDF: sizes and structure, no data."""

    byte_count: int
    central_directory: zipinspect.CentralDirectory
    payload_length: int
    #: Where ``0.payload``'s data starts: the ``payload_start`` a
    #: :class:`rangeserve.SparseSink` plan for this route needs. None if the
    #: payload's local header lies past the kept head.
    payload_start: int | None
    manifest: ManifestSummary

    def check(self, plaintext_length: int) -> None:
        """Raise unless this is a consistent TDF of ``plaintext_length`` bytes."""
        m = self.manifest
        if m.plaintext_length != plaintext_length:
            raise StreamError(
                f"manifest segments hold {m.plaintext_length} plaintext bytes; "
                f"{plaintext_length} were sent"
            )
        if m.encrypted_length != self.payload_length:
            raise StreamError(
                f"manifest segments hold {m.encrypted_length} ciphertext bytes, "
                f"but 0.payload is {self.payload_length}"
            )
        overhead = self.payload_length - plaintext_length
        if overhead != PAYLOAD_GCM_OVERHEAD * m.segment_count:
            raise StreamError(
                f"0.payload is {overhead} bytes longer than the plaintext; "
                f"{m.segment_count} AES-GCM segments account for "
                f"{PAYLOAD_GCM_OVERHEAD * m.segment_count}"
            )
        try:
            zipinspect.assert_offsets_are_consistent(self.central_directory)
        except AssertionError as e:
            raise StreamError(str(e)) from e


class _EntryReader:
    """A bounded file-like view of one ZIP entry for ijson."""

    def __init__(self, f: zipinspect.Seekable, start: int, length: int):
        self._f, self._remaining = f, length
        f.seek(start)

    def read(self, n: int = -1) -> bytes:
        size = min(self._remaining, 64 << 10, n if n >= 0 else 64 << 10)
        data = self._f.read(size)
        if len(data) != size:
            raise zipinspect.MalformedZipError(
                f"manifest entry ends {size - len(data)} bytes early"
            )
        self._remaining -= size
        return data


def _evidence(
    f: zipinspect.Seekable, total: int, head: bytes | bytearray
) -> TdfEvidence:
    cd = zipinspect.read_central_directory(f, total)
    by_name = {e.name: e for e in cd.entries}
    payload = by_name.get("0.payload")
    manifest = by_name.get("0.manifest.json")
    if payload is None or manifest is None:
        raise zipinspect.MalformedZipError(
            f"no 0.payload and 0.manifest.json among {sorted(by_name)}"
        )
    start = None
    at = payload.local_header_offset
    if at + zipinspect.LOCAL_FILE_HEADER_FIXED_SIZE <= len(head):
        _, start = zipinspect.read_local_file_header(io.BytesIO(head), at)
    return TdfEvidence(
        byte_count=total,
        central_directory=cd,
        payload_length=payload.compressed_size,
        payload_start=start,
        manifest=ManifestSummary.parse(f, manifest),
    )


class CountedSink:
    """Count a TDF as it streams past, and keep bounded evidence of it.

    The last ``tail_ceiling`` bytes are held in a ring buffer. If the manifest
    is the first ZIP entry, an equally bounded prefix keeps it instead.
    :meth:`close` parses them into a :class:`TdfEvidence`, or raises
    :class:`ManifestTooLarge` rather than summarising part of a manifest. With
    ``plaintext_length`` it also checks the TDF holds exactly that many bytes.

    Each chunk is passed to ``downstream`` before ``write`` returns, so a slow
    downstream backpressures the producer rather than buffering here. A
    :class:`rangeserve.SparseSink` downstream keeps the tail itself, so this
    holds none and parses its store instead.
    """

    def __init__(
        self,
        *,
        tail_ceiling: int = DEFAULT_TAIL_CEILING,
        downstream: Consumer[Any] | None = None,
        plaintext_length: int | None = None,
    ):
        self._ceiling = max(tail_ceiling, zipinspect.MAX_EOCD_SEARCH)
        self._head = bytearray()
        self._tail = bytearray()
        self._tail_pos = 0
        self._leading_manifest: bytearray | None = None
        self._first_entry_known = False
        self._downstream = downstream
        self._sparse = downstream if isinstance(downstream, SparseSink) else None
        self._plaintext_length = plaintext_length
        self.count = 0
        #: What ``downstream.close()`` returned, once closed.
        self.downstream_result: object = None

    def write(self, data: bytes) -> None:
        self.count += len(data)
        old_head_len = len(self._head)
        if len(self._head) < HEAD_MAX:
            self._head += data[: HEAD_MAX - len(self._head)]
        if self._sparse is None:
            self._capture_leading_manifest(data, len(self._head) - old_head_len)
            self._append_tail(data)
        if self._downstream is not None:
            self._downstream.write(data)

    def _capture_leading_manifest(self, data: bytes, added_to_head: int) -> None:
        activated = False
        if not self._first_entry_known and len(self._head) >= 30:
            name_len = int.from_bytes(self._head[26:28], "little")
            if len(self._head) >= 30 + name_len:
                self._first_entry_known = True
                if self._head[:4] == zipinspect.LOCAL_FILE_HEADER_SIG and (
                    self._head[30 : 30 + name_len] == b"0.manifest.json"
                ):
                    self._leading_manifest = bytearray(self._head)
                    activated = True
        if self._leading_manifest is not None:
            more = data[added_to_head:] if activated else data
            remaining = self._ceiling + HEAD_MAX - len(self._leading_manifest)
            self._leading_manifest += more[:remaining]

    def _append_tail(self, data: bytes) -> None:
        if len(data) >= self._ceiling:
            self._tail[:] = data[-self._ceiling :]
            self._tail_pos = 0
            return
        if len(self._tail) < self._ceiling:
            n = min(len(data), self._ceiling - len(self._tail))
            self._tail.extend(data[:n])
            data = data[n:]
        if data:
            first = min(len(data), self._ceiling - self._tail_pos)
            self._tail[self._tail_pos : self._tail_pos + first] = data[:first]
            self._tail[: len(data) - first] = data[first:]
            self._tail_pos = (self._tail_pos + len(data)) % self._ceiling

    def close(self) -> TdfEvidence:
        store: ExtentStore | None = None
        try:
            if self._sparse is not None:
                store = self._sparse.close()
                f: zipinspect.Seekable = SourceReader(store)
            else:
                f = TailView(
                    self._tail,
                    self.count,
                    ring_start=self._tail_pos,
                    head=self._leading_manifest,
                )
            evidence = _evidence(f, self.count, self._head)
            if self._plaintext_length is not None:
                evidence.check(self._plaintext_length)
        except (zipinspect.MalformedZipError, ValueError) as e:
            self._discard(store)
            raise StreamError(f"TDF rejected: {e}") from e
        except BaseException:
            self._discard(store)
            raise
        self._tail = bytearray()
        if store is not None:
            self.downstream_result = store
        elif self._downstream is not None:
            self.downstream_result = self._downstream.close()
        return evidence

    def _discard(self, store: ExtentStore | None) -> None:
        if store is None:
            self.abort()
        else:
            store.close()
            store.data_path.unlink(missing_ok=True)

    def abort(self) -> None:
        if self._downstream is not None:
            _abort(self._downstream)


class Validator:
    """Compare a stream with ``expected`` by position, and demand its exact length."""

    def __init__(self, expected: Callable[[int, int], bytes], length: int):
        self._expected = expected
        self.length = length
        self.count = 0

    def write(self, data: bytes) -> None:
        end = self.count + len(data)
        if end > self.length:
            raise StreamError(f"output runs past {self.length} bytes, to {end}")
        want = self._expected(self.count, len(data))
        if data != want:
            i = next(
                i for i, (a, b) in enumerate(zip(data, want, strict=True)) if a != b
            )
            raise StreamError(
                f"output differs from the plaintext at byte {self.count + i}"
            )
        self.count = end

    def close(self) -> int:
        if self.count != self.length:
            raise StreamError(f"output ended at {self.count} of {self.length} bytes")
        return self.count


# --- running a CLI ----------------------------------------------------------


#: ``(src, dst) -> (argv, env overrides)``, e.g. ``tdfs.SDK.encrypt_command``.
Command = Callable[[Path, Path], tuple[list[str], dict[str, str]]]

type Adapter = Literal["fifo", "file"]


@dataclass(frozen=True, slots=True)
class Route:
    """How the CLI's ``src`` and ``dst`` paths are provided."""

    src: Adapter
    dst: Adapter

    def __str__(self) -> str:
        return f"{self.src}->{self.dst}"


DEFAULT_ROUTE = Route("fifo", "fifo")

_BYTE_UNITS = {
    "tib": 1 << 40,
    "gib": 1 << 30,
    "mib": 1 << 20,
    "kib": 1 << 10,
    "b": 1,
}
_BYTE_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*([a-zA-Z]*)\s*$")


def parse_bytes(text: str) -> int:
    """``"2GiB"`` -> 2147483648. Binary units only, so there is no ambiguity."""
    m = _BYTE_RE.match(text)
    if m is None:
        raise ValueError(
            f"invalid byte count {text!r}; expected a non-negative number with "
            "an optional binary unit (B, KiB, MiB, GiB, TiB)"
        )
    num_s, unit = m.group(1), m.group(2)
    scale = _BYTE_UNITS.get(unit.lower(), 0) if unit else 1
    if scale == 0:
        raise ValueError(
            f"unsupported unit {unit!r} in {text!r}; use binary units "
            "(B, KiB, MiB, GiB, TiB)"
        )
    value = Decimal(num_s) * scale
    if value < 0 or (scale == 1 and "." in num_s):
        raise ValueError(f"byte count must be a non-negative size, got {text!r}")
    return int(value)


#: How long a streamed CLI may go without observable FIFO or rundir byte
#: progress before being killed as wedged. Covers cold JVM/npx startup, OIDC +
#: KAS key round trips, and reading a multi-GiB central directory before byte 1.
DEFAULT_STALL_S = STARTUP_TIMEOUT_S


@dataclass(frozen=True, slots=True)
class Budget:
    """Resource and liveness limits for one CLI invocation.

    ``None`` disables an optional limit (recording RSS and scratch without
    failing on them, or turning off the stall watchdog). Scratch and stall
    limits are enforced while the CLI runs, before a full disk or a job
    timeout does.
    """

    timeout_s: float = DEFAULT_TIMEOUT_S
    stall_s: float | None = DEFAULT_STALL_S
    max_rss_bytes: int | None = None
    max_scratch_bytes: int | None = None

    def __post_init__(self) -> None:
        validate_timeout(self.timeout_s, "timeout_s")
        if self.stall_s is not None:
            validate_timeout(self.stall_s, "stall_s")
        if self.max_rss_bytes is not None and self.max_rss_bytes < 0:
            raise ValueError(
                f"max_rss_bytes must be non-negative, got {self.max_rss_bytes}"
            )
        if self.max_scratch_bytes is not None and self.max_scratch_bytes < 0:
            raise ValueError(
                f"max_scratch_bytes must be non-negative, got {self.max_scratch_bytes}"
            )

    @classmethod
    def for_size(
        cls,
        n_bytes: int,
        *,
        stall_s: float | None = DEFAULT_STALL_S,
        max_rss_bytes: int | None = None,
        max_scratch_bytes: int | None = None,
    ) -> Budget:
        """A budget whose wall-clock backstop scales with ``n_bytes``."""
        return cls(
            timeout_s=timeout_for_size(n_bytes),
            stall_s=stall_s,
            max_rss_bytes=max_rss_bytes,
            max_scratch_bytes=max_scratch_bytes,
        )

    @classmethod
    def from_env(
        cls,
        n_bytes: int | None = None,
        *,
        timeout_s: float | None = None,
        stall_s: float | None = DEFAULT_STALL_S,
    ) -> Budget:
        """Read ``XT_STREAM_MAX_RSS`` and ``XT_STREAM_MAX_SCRATCH``.

        When ``n_bytes`` is given (and ``timeout_s`` is not), ``timeout_s``
        scales with the payload via :func:`perf.measure.timeout_for_size`.
        """
        rss = os.environ.get("XT_STREAM_MAX_RSS")
        scratch = os.environ.get("XT_STREAM_MAX_SCRATCH")
        if timeout_s is not None:
            resolved_timeout = timeout_s
        elif n_bytes is not None:
            resolved_timeout = timeout_for_size(n_bytes)
        else:
            resolved_timeout = DEFAULT_TIMEOUT_S
        return cls(
            timeout_s=resolved_timeout,
            stall_s=stall_s,
            max_rss_bytes=parse_bytes(rss) if rss else None,
            max_scratch_bytes=parse_bytes(scratch) if scratch else None,
        )


@dataclass(frozen=True, slots=True)
class Run[T]:
    """One CLI invocation and what it cost."""

    argv: tuple[str, ...]
    #: What the output consumer's ``close()`` returned.
    result: T
    bytes_in: int
    bytes_out: int
    wall_s: float
    cpu_s: float
    #: Largest single process in the CLI's tree, as :mod:`perf.measure` reports.
    peak_rss_bytes: int
    #: The launcher's own RSS; a reading at or below it is censored.
    rss_floor_bytes: int
    #: The whole scratch root, including files kept from earlier runs.
    peak_scratch_bytes: int
    #: The CLI's ``TMPDIR``. Near ``bytes_in`` means it spooled its input.
    peak_tmp_bytes: int
    stderr: str
    #: Result of a downstream consumer wrapped by encrypt's CountedSink.
    downstream_result: object = None


class _Pump:
    """State shared between the run loop and its I/O threads."""

    def __init__(self) -> None:
        self.child_done = threading.Event()
        self.abort = threading.Event()
        self._lock = threading.Lock()
        self.cause: BaseException | None = None
        self.bytes_in = 0
        self.bytes_out = 0
        self.input_opened = False
        self.input_closed_early = False

    def fail(self, e: BaseException) -> None:
        with self._lock:
            if self.cause is None:
                self.cause = e
        self.abort.set()

    def thread(self, target: Callable[[], None]) -> threading.Thread:
        def body() -> None:
            try:
                target()
            except Exception as e:
                self.fail(e)

        t = threading.Thread(target=body, daemon=True)
        t.start()
        return t


def _chunks(source: Source) -> Iterator[bytes]:
    for pos in range(0, source.length, _CHUNK):
        n = min(_CHUNK, source.length - pos)
        data = source.read(pos, pos + n)
        if len(data) != n:
            raise StreamError(
                f"source gave {len(data)} of {n} bytes at {pos}, "
                f"short of its declared {source.length}"
            )
        yield data


def _feed(path: Path, source: Source, pump: _Pump) -> None:
    """Write ``source`` into the FIFO once the CLI opens it."""
    fd = None
    while fd is None:
        try:
            # Non-blocking so a CLI that never opens its input cannot hang us:
            # ENXIO until a reader exists.
            fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as e:
            if e.errno != errno.ENXIO:
                raise
            if pump.child_done.wait(_POLL_S) or pump.abort.is_set():
                return
    os.set_blocking(fd, True)
    pump.input_opened = True
    try:
        for data in _chunks(source):
            if pump.abort.is_set():
                return
            view = memoryview(data)
            while view:
                try:
                    written = os.write(fd, view)
                except BrokenPipeError:
                    pump.input_closed_early = True
                    return
                pump.bytes_in += written
                view = view[written:]
    finally:
        os.close(fd)


def _deliver(data: bytes, consumer: Consumer[object], pump: _Pump) -> None:
    pump.bytes_out += len(data)
    try:
        consumer.write(data)
    except StreamError:
        raise
    except Exception as e:
        raise StreamError(
            f"output consumer failed at byte {pump.bytes_out}: {e!r}"
        ) from e


def _drain(path: Path, consumer: Consumer[object], pump: _Pump) -> None:
    """Read the FIFO into ``consumer`` until the CLI closes it."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        # Until a writer appears, read() returns b"" -- the same as EOF after
        # the writer leaves. EAGAIN or non-empty data marks the writer's arrival.
        while True:
            done = pump.child_done.is_set()
            try:
                data = os.read(fd, _CHUNK)
            except BlockingIOError:
                break
            if data:
                _deliver(data, consumer, pump)
                break
            if done or pump.abort.is_set():
                return
            time.sleep(_POLL_S)
        os.set_blocking(fd, True)
        while not pump.abort.is_set() and (data := os.read(fd, _CHUNK)):
            _deliver(data, consumer, pump)
    finally:
        os.close(fd)


class _StderrCapture:
    """Drain a CLI's stderr pipe while keeping at most ``2 * _CAPTURE_BYTES``."""

    def __init__(self, limit: int = _CAPTURE_BYTES) -> None:
        self._limit = limit
        self._head = bytearray()
        self._tail = bytearray()
        self._total = 0
        self._lock = threading.Lock()

    def feed(self, chunk: bytes) -> None:
        with self._lock:
            self._total += len(chunk)
            head_room = self._limit - len(self._head)
            if head_room > 0:
                self._head.extend(chunk[:head_room])
                chunk = chunk[head_room:]
            if chunk:
                if len(chunk) >= self._limit:
                    self._tail = bytearray(chunk[-self._limit :])
                else:
                    self._tail.extend(chunk)
                    excess = len(self._tail) - self._limit
                    if excess > 0:
                        del self._tail[:excess]

    def drain(self, stream: IO[bytes]) -> None:
        fd = stream.fileno()
        try:
            while data := os.read(fd, _CHUNK):
                self.feed(data)
        except OSError:
            pass
        finally:
            stream.close()

    def text(self) -> str:
        with self._lock:
            elided = self._total - len(self._head) - len(self._tail)
            if elided <= 0:
                return (self._head + self._tail).decode(errors="replace")
            gap = f"\n[... {elided} bytes elided ...]\n".encode()
            return (self._head + gap + self._tail).decode(errors="replace")


def _kill_pgid(pgid: int) -> None:
    """Terminate a CLI process group that outlived its leader."""
    if pgid <= 0 or pgid == os.getpgrp():
        return
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def _du(root: Path, *, ignore_prefix: str | None = None) -> int:
    """Apparent size of the regular files under ``root``; nothing here is sparse."""
    total = 0
    for dirpath, dirnames, files in os.walk(root):
        if ignore_prefix is not None:
            dirnames[:] = [d for d in dirnames if not d.startswith(ignore_prefix)]
        for name in files:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total


class _ScratchMeter:
    def __init__(
        self, root: Path, rundir: Path, tmp: Path, budget: Budget, pump: _Pump
    ):
        self._root, self._rundir, self._tmp = root, rundir, tmp
        self._limit, self._stall_s, self._pump = (
            budget.max_scratch_bytes,
            budget.stall_s,
            pump,
        )
        self.peak = self.peak_tmp = 0
        self._last_progress: tuple[int, int, int] | None = None
        self._last_progress_at = time.monotonic()

    def _progress(self) -> tuple[int, int, int]:
        # Exclude hsperfdata_* perf-counter mmaps under java.io.tmpdir so
        # background JVM telemetry does not look like payload I/O.
        return (
            self._pump.bytes_in,
            self._pump.bytes_out,
            _du(self._rundir, ignore_prefix="hsperfdata_"),
        )

    def sample(self, *, check_stall: bool = False) -> None:
        total = _du(self._root)
        self.peak = max(self.peak, total)
        self.peak_tmp = max(self.peak_tmp, _du(self._tmp))
        if self._limit is not None and total > self._limit:
            raise StreamError(
                f"scratch reached {total} bytes, over the budget's {self._limit}"
            )
        if not check_stall or self._stall_s is None:
            return
        progress = self._progress()
        now = time.monotonic()
        if progress != self._last_progress:
            self._last_progress = progress
            self._last_progress_at = now
        elif now - self._last_progress_at >= self._stall_s:
            raise StreamTimeout(
                f"stalled for {self._stall_s:g}s without I/O progress "
                f"(in={progress[0]}, out={progress[1]} bytes)"
            )

    def start(self) -> threading.Thread:
        self._last_progress = self._progress()
        self._last_progress_at = time.monotonic()
        interval = (
            min(_SCRATCH_SAMPLE_S, self._stall_s / 4)
            if self._stall_s is not None
            else _SCRATCH_SAMPLE_S
        )

        def loop() -> None:
            while not self._pump.child_done.wait(interval):
                self.sample(check_stall=True)

        return self._pump.thread(loop)


def _child_env(overrides: Mapping[str, str], tmp: Path) -> dict[str, str]:
    """The CLI's environment, with every temp-file default pointed at ``tmp``."""
    env = dict(os.environ) | dict(overrides)
    env.setdefault("GOTMPDIR", tempfile.gettempdir())
    env["TMPDIR"] = str(tmp)
    java = env.get("JAVA_TOOL_OPTIONS", "")
    tmpdir_opt = shlex.quote(f"-Djava.io.tmpdir={tmp}")
    env["JAVA_TOOL_OPTIONS"] = f"{java} {tmpdir_opt}".strip()
    return env


def _last_line(text: str) -> str:
    """The last stderr line worth quoting: not a Java or Node stack frame."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    said = [ln for ln in lines if not ln.startswith(("at ", "..."))] or lines
    return said[-1][:300] if said else "(no stderr)"


def _wait(proc: subprocess.Popen[bytes], pump: _Pump, timeout_s: float) -> bool:
    """Wait for the launcher; True if an abort made us stop it."""
    backstop = time.monotonic() + timeout_s + LAUNCHER_GRACE_S
    terminated = False
    while True:
        try:
            proc.wait(timeout=0.05)
            return terminated
        except subprocess.TimeoutExpired:
            pass
        if pump.abort.is_set() and not terminated:
            proc.terminate()
            terminated = True
            backstop = min(backstop, time.monotonic() + TERM_GRACE_S)
        if time.monotonic() > backstop:
            if terminated:
                proc.kill()
                proc.wait()
            else:
                stop_launcher(proc)


def run[T](
    command: Command,
    *,
    src: Source | Path,
    dst: Consumer[T],
    route: Route = DEFAULT_ROUTE,
    scratch: Path,
    budget: Budget = Budget(),
    src_name: str = "input",
    dst_name: str = "output",
) -> Run[T]:
    """Run ``command(src_path, dst_path)`` once along ``route``.

    FIFOs, materialised inputs, file outputs and the CLI's ``TMPDIR`` live in
    a fresh directory under ``scratch``, removed on every path. ``dst`` is
    closed only on success, and aborted otherwise.

    Raises:
        StreamError: naming the first thing that went wrong.
    """
    pump = _Pump()
    rundir: Path | None = None
    proc: subprocess.Popen[bytes] | None = None
    argv: list[str] | None = None
    result_path: Path | None = None
    stored: FullFile | None = None
    threads: list[threading.Thread] = []
    stuck = 0
    succeeded = False
    orig: BaseException | None = None
    stderr_capture = _StderrCapture()
    try:
        try:
            scratch.mkdir(parents=True, exist_ok=True)
            rundir = Path(tempfile.mkdtemp(prefix="run-", dir=scratch))
            tmp = rundir / "tmp"
            tmp.mkdir()
            meter = _ScratchMeter(scratch, rundir, tmp, budget, pump)
            meter.sample()
            source: Source | None = None
            if route.src == "fifo":
                if isinstance(src, Path):
                    stored = FullFile(src)
                    source = stored
                else:
                    source = src
                src_path = rundir / src_name
                os.mkfifo(src_path)
            elif isinstance(src, Path):
                src_path = src.absolute()
            else:
                src_path = rundir / src_name
                base_scratch = meter.peak
                written = 0
                next_sample = time.monotonic() + _SCRATCH_SAMPLE_S
                with src_path.open("wb") as f:
                    for chunk in _chunks(src):
                        f.write(chunk)
                        written += len(chunk)
                        if budget.max_scratch_bytes is not None and (
                            base_scratch + written > budget.max_scratch_bytes
                            or time.monotonic() >= next_sample
                        ):
                            f.flush()
                            meter.sample()
                            next_sample = time.monotonic() + _SCRATCH_SAMPLE_S
                meter.sample()
            dst_path = rundir / dst_name
            if route.dst == "fifo":
                os.mkfifo(dst_path)

            argv, overrides = command(src_path, dst_path)

            result_path = rundir / "rusage"
            proc = subprocess.Popen(
                launcher_command(result_path, budget.timeout_s, argv),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=_child_env(overrides, tmp),
            )
            err_stream = proc.stderr
            assert err_stream is not None
            err_thread = pump.thread(lambda: stderr_capture.drain(err_stream))
            threads.append(err_thread)
            threads.append(meter.start())
            if source is not None:
                fed = source
                threads.append(pump.thread(lambda: _feed(src_path, fed, pump)))
            if route.dst == "fifo":
                threads.append(pump.thread(lambda: _drain(dst_path, dst, pump)))

            terminated = _wait(proc, pump, budget.timeout_s)
            pump.child_done.set()
            deadline = time.monotonic() + _JOIN_S
            for t in threads:
                t.join(max(0.0, deadline - time.monotonic()))
            io_stuck = sum(t.is_alive() for t in threads if t is not err_thread)
            err_stuck = err_thread.is_alive()
            stuck = io_stuck + int(err_stuck)
            stderr = stderr_capture.text()

            if pump.cause is not None:
                if isinstance(pump.cause, StreamTimeout):
                    raise StreamTimeout(
                        f"{pump.cause}; stderr ends: {_last_line(stderr)}"
                    ) from None
                pump.cause.add_note(f"CLI stderr ends: {_last_line(stderr)}")
                raise pump.cause
            if terminated:
                raise StreamError("run aborted without a recorded cause")
            meter.sample()
            try:
                reading = read_reading(result_path, argv)
                if reading.exec_errno:
                    raise ChildFailed(
                        f"could not start {argv[0]!r}: {os.strerror(reading.exec_errno)}"
                    )
                if reading.timed_out:
                    raise StreamTimeout(
                        f"killed after {budget.timeout_s:g}s; "
                        f"stderr ends: {_last_line(stderr)}"
                    )
                exit_code = reading.exit_code(argv)
            except MeasurementError as e:
                raise StreamError(str(e)) from e
            if exit_code != 0:
                raise ChildFailed(
                    f"exited {exit_code}: {_last_line(stderr)}\n--- stderr ---\n{stderr}"
                )
            if stuck:
                held = "a FIFO" if io_stuck else "the CLI's stderr"
                raise StreamError(
                    f"{stuck} I/O thread(s) still blocked {_JOIN_S:g}s after the CLI "
                    f"exited; a descendant is holding {held} open"
                )

            if source is not None:
                if not pump.input_opened:
                    raise EarlyEOF("the CLI exited 0 without opening its input")
                if pump.input_closed_early or pump.bytes_in != source.length:
                    raise EarlyEOF(
                        f"the CLI stopped reading after {pump.bytes_in} of "
                        f"{source.length} bytes"
                    )
                bytes_in = pump.bytes_in
            else:
                bytes_in = src_path.stat().st_size

            if route.dst == "fifo":
                try:
                    still_fifo = stat.S_ISFIFO(os.lstat(dst_path).st_mode)
                except FileNotFoundError:
                    still_fifo = False
                if not still_fifo:
                    raise ChildFailed(
                        "the CLI replaced or removed its output FIFO, so its "
                        "output cannot be streamed"
                    )
            else:
                if not dst_path.is_file():
                    raise ChildFailed("the CLI exited 0 but wrote no output file")
                next_sample = 0.0
                with dst_path.open("rb") as f:
                    while data := f.read(_CHUNK):
                        _deliver(data, dst, pump)
                        if time.monotonic() >= next_sample:
                            meter.sample()
                            next_sample = time.monotonic() + _SCRATCH_SAMPLE_S
                meter.sample()
                dst_path.unlink()
            peak_rss = reading.max_rss_bytes
            if budget.max_rss_bytes is not None and peak_rss > budget.max_rss_bytes:
                raise StreamError(
                    f"peak RSS {peak_rss} bytes, over the budget's "
                    f"{budget.max_rss_bytes}"
                )
            try:
                result = dst.close()
            except StreamError, ManifestTooLarge:
                raise
            except Exception as e:
                raise StreamError(f"output rejected at close: {e!r}") from e
            succeeded = True
            return Run(
                argv=tuple(argv),
                result=result,
                bytes_in=bytes_in,
                bytes_out=pump.bytes_out,
                wall_s=reading.wall_ns / 1e9,
                cpu_s=reading.cpu_s,
                peak_rss_bytes=peak_rss,
                rss_floor_bytes=reading.floor_bytes,
                peak_scratch_bytes=meter.peak,
                peak_tmp_bytes=meter.peak_tmp,
                stderr=stderr,
            )
        except BaseException as e:
            orig = e
            raise
        finally:
            pump.abort.set()
            pump.child_done.set()
            if proc is not None and proc.poll() is None:
                stop_launcher(proc)
            if (
                (stuck or any(t.is_alive() for t in threads))
                and result_path is not None
                and argv is not None
            ):
                try:
                    pgid = read_reading(result_path, argv).pgid
                except MeasurementError:
                    pgid = 0
                _kill_pgid(pgid)
            for t in threads:
                t.join(timeout=1.0)
            if (
                proc is not None
                and proc.stderr is not None
                and not proc.stderr.closed
                and not any(t.is_alive() for t in threads)
            ):
                proc.stderr.close()
            if stored is not None and not any(t.is_alive() for t in threads):
                stored.close()
            if not succeeded:
                try:
                    _abort(dst)
                except Exception as abort_err:
                    if orig is None:
                        raise
                    orig.add_note(f"consumer abort also failed: {abort_err!r}")
    finally:
        if rundir is not None:
            shutil.rmtree(rundir, ignore_errors=True)


# --- encrypt, decrypt, probe ------------------------------------------------


#: A seekable local view of a source, e.g. the DSPX-5543 NFS mount.
Mount = Callable[[Source], AbstractContextManager[Path]]


def encrypt(
    command: Command,
    plaintext: Source,
    *,
    route: Route,
    scratch: Path,
    budget: Budget | None = None,
    downstream: Consumer[Any] | None = None,
    tail_ceiling: int = DEFAULT_TAIL_CEILING,
    mount: Mount | None = None,
) -> Run[TdfEvidence]:
    """Encrypt ``plaintext`` and check the TDF holds exactly its length.

    A ``file`` input uses ``mount(plaintext)`` when given, else a materialised
    copy in scratch. Pass ``downstream`` to keep the ciphertext -- a
    :class:`FileSink`, or a :class:`rangeserve.SparseSink`. Its close result
    is available as ``run.downstream_result``; callers of a SparseSink must
    close the returned ExtentStore.
    """
    sink = CountedSink(
        tail_ceiling=tail_ceiling,
        downstream=downstream,
        plaintext_length=plaintext.length,
    )
    run_started = run_completed = False
    try:
        with ExitStack() as stack:
            src: Source | Path = (
                stack.enter_context(mount(plaintext))
                if route.src == "file" and mount is not None
                else plaintext
            )
            run_started = True
            result = run(
                command,
                src=src,
                dst=sink,
                route=route,
                scratch=scratch,
                budget=budget
                if budget is not None
                else Budget.for_size(plaintext.length),
                src_name="plaintext",
                dst_name="output.tdf",
            )
            run_completed = True
    except BaseException as e:
        # run() aborts its consumer on failure. Mount setup and teardown happen
        # outside run(), so their failures need cleanup here.
        if not run_started or run_completed:
            try:
                store = sink.downstream_result
                if isinstance(store, ExtentStore):
                    store.close()
                    store.data_path.unlink(missing_ok=True)
                else:
                    _abort(sink)
            except Exception as abort_err:
                e.add_note(f"consumer abort also failed: {abort_err!r}")
        raise
    return replace(result, downstream_result=sink.downstream_result)


def decrypt(
    command: Command,
    ciphertext: Path,
    expected: Callable[[int, int], bytes],
    length: int,
    *,
    route: Route,
    scratch: Path,
    budget: Budget | None = None,
) -> Run[int]:
    """Decrypt ``ciphertext`` and validate the output against ``expected``."""
    return run(
        command,
        src=ciphertext,
        dst=Validator(expected, length),
        route=route,
        scratch=scratch,
        budget=budget if budget is not None else Budget.for_size(length),
        src_name="input.tdf",
        dst_name="output.bin",
    )


#: Most streaming first. Each rung after the first keeps one end proven by an
#: earlier rung, so the first that works also says which end failed.
LADDER = (
    Route("fifo", "fifo"),
    Route("file", "fifo"),
    Route("fifo", "file"),
    Route("file", "file"),
)

#: Above tiny shim metadata (e.g. java/cli.sh's ~3 KiB help cache in TMPDIR)
#: so small-payload probes do not misread fixed wrapper files as input spooling.
_SPOOL_MIN_BYTES = 16 << 10


@dataclass(frozen=True, slots=True)
class Attempt:
    """One rung of a probe: a route, and how the CLI got on with it."""

    op: Literal["encrypt", "decrypt"]
    route: Route
    run: Run[Any] | None
    #: Why the route is unsupported; None if the run succeeded.
    error: str | None = None

    @property
    def spooled(self) -> bool:
        """Succeeded, but only by copying at least half its input to TMPDIR."""
        r = self.run
        return (
            r is not None
            and r.bytes_in > 0
            and r.peak_tmp_bytes >= _SPOOL_MIN_BYTES
            and 2 * r.peak_tmp_bytes >= r.bytes_in
        )

    @property
    def streams(self) -> bool:
        return self.error is None and not self.spooled


#: How a CLI refuses a route. Anything else -- a wrong length, corrupt output,
#: a failing sink, a blown budget -- is a defect, and fails the probe rather
#: than being reported as an unsupported route.
REFUSALS: tuple[type[StreamError], ...] = (ChildFailed, EarlyEOF, StreamTimeout)


@dataclass(frozen=True, slots=True)
class Probe:
    attempts: tuple[Attempt, ...]
    #: The chosen routes: the first that streams, else the first that worked.
    encrypt: Attempt
    decrypt: Attempt


def _climb(
    op: str, attempt: Callable[[Route], Attempt]
) -> tuple[list[Attempt], Attempt]:
    """Try :data:`LADDER` until a route streams; return every rung and the choice."""
    tried: list[Attempt] = []
    for route in LADDER:
        tried.append(attempt(route))
        if tried[-1].streams:
            return tried, tried[-1]
    worked = [a for a in tried if a.error is None]
    if not worked:
        raise StreamError(
            f"{op} failed on every route:\n"
            + "\n".join(f"  {a.route}: {a.error}" for a in tried)
        )
    return tried, worked[0]


def _brief(e: StreamError) -> str:
    first = str(e).splitlines()[0] if str(e) else ""
    return f"{type(e).__name__}: {first}"


def probe(
    encrypt_command: Command,
    decrypt_command: Command,
    plaintext: Plaintext,
    *,
    scratch: Path,
    budget: Budget | None = None,
) -> Probe:
    """Find the most streaming route each of encrypt and decrypt accepts.

    A route is recorded as unsupported only when the CLI refuses it (see
    :data:`REFUSALS`) and a later one works: a CLI that cannot encrypt at all
    or one that accepts a route and gets the output wrong raises
    :class:`StreamError`. The chosen runs are full controls with exact byte
    counts and position-validated output.
    """
    resolved_budget = (
        budget if budget is not None else Budget.for_size(plaintext.length)
    )
    ciphertext = scratch / "probe.tdf"

    def enc(route: Route, *, keep: bool = False) -> Attempt:
        try:
            r = encrypt(
                encrypt_command,
                plaintext,
                route=route,
                scratch=scratch,
                budget=resolved_budget,
                downstream=FileSink(ciphertext),
            )
        except REFUSALS as e:
            return Attempt("encrypt", route, None, _brief(e))
        a = Attempt("encrypt", route, r)
        if not (a.streams or keep):
            ciphertext.unlink()
        return a

    try:
        encrypts, chosen_enc = _climb("encrypt", enc)
        if not chosen_enc.streams:
            chosen_enc = enc(chosen_enc.route, keep=True)
            encrypts.append(chosen_enc)
            if chosen_enc.error:
                raise StreamError(
                    f"encrypt {chosen_enc.route} failed on rerun: {chosen_enc.error}"
                )

        def dec(route: Route) -> Attempt:
            try:
                r = decrypt(
                    decrypt_command,
                    ciphertext,
                    plaintext,
                    plaintext.length,
                    route=route,
                    scratch=scratch,
                    budget=resolved_budget,
                )
            except REFUSALS as e:
                return Attempt("decrypt", route, None, _brief(e))
            return Attempt("decrypt", route, r)

        decrypts, chosen_dec = _climb("decrypt", dec)
    finally:
        ciphertext.unlink(missing_ok=True)
    return Probe(tuple(encrypts + decrypts), chosen_enc, chosen_dec)
