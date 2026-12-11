import base64
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, NoReturn, TypeIs, cast, get_args

import jsonschema
import pytest
from pydantic import BaseModel

import assertions as tdfassertions

logger = logging.getLogger("xtest")
logging.basicConfig()
logging.getLogger().setLevel(logging.DEBUG)


@contextmanager
def cli_log(env: dict[str, str]) -> Iterator[None]:
    """Point ``cli.sh`` diagnostics at a temp file, then log it.

    Keeps the echoed command line, file paths included, out of the output
    that tests search for error text.
    """
    fd, path = tempfile.mkstemp(prefix="xt-cli-", suffix=".log")
    os.close(fd)
    env["XT_CLI_LOG"] = path
    try:
        yield
    finally:
        log = Path(path)
        if text := log.read_text(errors="replace").strip():
            logger.debug("cli: %s", text)
        log.unlink()


def _km1_log_path() -> Path | None:
    """Return km1's log file path from env or auto-discovery, or None if absent."""
    if p := os.getenv("KAS_KM1_LOG_FILE"):
        return Path(p)
    platform_dir = os.getenv("PLATFORM_DIR", "../../platform")
    candidate = Path(platform_dir) / "logs" / "kas-km1.log"
    return candidate if candidate.exists() else None


def _algs_from_km1_log() -> set[str]:
    """Scan km1's startup log to extract the set of configured key algorithms.

    Prefers the INFO 'kas trust mechanisms initialized' summary; falls back to
    the DEBUG 'kas config loaded' keyring dump.
    """
    log = _km1_log_path()
    if not log or not log.exists():
        logger.debug("km1 log not found (path=%s); no algs from log", log)
        return set()
    algs: set[str] = set()
    try:
        with log.open() as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (
                    entry.get("msg") == "kas trust mechanisms initialized"
                    and "mechanisms" in entry
                ):
                    return set(entry["mechanisms"])
                if entry.get("msg") == "kas config loaded" and "config" in entry:
                    for k in entry["config"].get("keyring", []):
                        if alg := k.get("alg"):
                            algs.add(alg)
    except Exception:
        logger.debug("failed reading km1 log %s", log, exc_info=True)
    return algs


def _platform_log_path() -> Path | None:
    """Return the main platform's log file path from env or auto-discovery."""
    if p := os.getenv("PLATFORM_LOG_FILE"):
        return Path(p)
    platform_dir = os.getenv("PLATFORM_DIR", "../../platform")
    candidate = Path(platform_dir) / "logs" / "kas-main.log"
    return candidate if candidate.exists() else None


def _dpop_htu_strict_from_log(log: Path | None) -> bool | None:
    """Read the effective DPoP htu strict mode from the platform's startup log.

    The well-known configuration publishes the origins but not the mode, so
    this reads the `dpop htu matching` line opentdf/platform#4326 logs at
    startup. The last one wins: watch.sh restarts the server when its config
    changes. None when the log is missing or has no such line.
    """
    if not log or not log.exists():
        return None
    strict: bool | None = None
    with log.open() as f:
        for line in f:
            if "dpop htu matching" not in line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("msg") == "dpop htu matching":
                strict = entry.get("strict") is True
    return strict


def _fetch_well_known() -> dict[str, Any] | None:
    """Fetch the platform's /.well-known/opentdf-configuration. Returns None on error."""
    base = os.getenv("PLATFORMURL", "http://localhost:8080")
    url = f"{base.rstrip('/')}/.well-known/opentdf-configuration"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read())
    except Exception:
        logger.exception("Failed to fetch well-known configuration", exc_info=True)
        return None


def _kas_supports_algorithm(algorithm: str) -> bool:
    """HTTP fallback: probe km1 KAS for a specific algorithm when log is unavailable."""
    # PQ managed keys live on km1, not the main platform KAS (KASURL/PLATFORMURL).
    kasurl = os.getenv(
        "KASURL5",
        os.getenv("KASURL", os.getenv("PLATFORMURL", "http://localhost:8585")),
    )
    parsed = urllib.parse.urlparse(kasurl)
    base = f"{parsed.scheme}://{parsed.netloc}"
    url = f"{base}/kas.AccessService/PublicKey"
    data = json.dumps({"algorithm": algorithm}).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status == 200
    except Exception as e:
        logger.debug("KAS algorithm probe for %s at %s failed: %s", algorithm, url, e)
        return False


sdk_type = Literal["go", "java", "js"]


def is_sdk_type(val: str) -> TypeIs[sdk_type]:
    return val in get_args(sdk_type)


focus_type = Literal[sdk_type, "all"]

container_type = Literal["ztdf"]

feature_type = Literal[
    "assertions",
    "assertion_verification",
    # DSPX-4686: the reader-selected key alone verifies an assertion binding.
    # The cli.sh gates require this on every release after the latest unfixed
    # release (go sdk > 0.36.0, java > 0.20.0, js > 0.23.0) to prevent
    # regressions. Force it for unreleased branch builds that still report the
    # prior release version: XT_FORCE_SUPPORTS=assertion_selected_key_only.
    "assertion_selected_key_only",
    "attribute_traversal",
    "audit_logging",
    # Platform: rewrap audit events record the parsed client session-key type
    # as eventMetaData.sessionKeyType (opentdf/platform#3814, service v0.29.0).
    "audit-session-key-type",
    "autoconfigure",
    "better-messages-2024",
    "bulk_rewrap",
    # Reader-side: default a segment's absent ``segmentSize`` /
    # ``encryptedSegmentSize`` from the manifest-level
    # ``segmentSizeDefault`` / ``encryptedSegmentSizeDefault``.
    #
    # Those per-segment fields are optional overrides -- ``segments/items`` in
    # manifest.schema.json has no ``required`` list, while the two defaults are
    # required on ``integrityInformation`` -- and web-sdk omits them whenever a
    # segment is exactly default-sized. go and java deserialize them into
    # primitive integers, so absent reads as 0, and the reader then hashes an
    # empty buffer and dies inside the GMAC check. See DSPX-4589 finding 4 and
    # DSPX-4590 finding 7.
    #
    # Only observable above one default segment; hence sizes.CHUNKY_BYTES.
    "chunky",
    "connectrpc",
    # DPoP (RFC 9449): sender-constrained access tokens. SDK signs a DPoP proof
    # JWT per request; KAS validates the proof and binds the access token to
    # the proof's JWK thumbprint (cnf.jkt).
    "dpop",
    # Server-issued DPoP-Nonce challenge flow (RFC 9449 §8). Gated separately
    # because SDKs can support `dpop` without yet implementing the 401-retry
    # required by nonce mode (e.g. java-sdk's deferred 401-retry).
    "dpop_nonce_challenge",
    # Platform: validates DPoP proofs for cnf-bound access tokens and skips
    # the check for unbound ones, from service v0.2.0. Before v0.18.0 (where
    # `dpop` starts) Connect routes accept only a path-only htu.
    "dpop_bound_tokens",
    # SDK: signs Connect/gRPC proofs with a path-only htu
    # (/kas.AccessService/Rewrap) rather than the full URL: the pre-RFC 9449
    # clients, otdfctl before v0.37.0 and java-sdk before v0.8.0. They attach
    # proofs whenever they can, so they bind tokens on any client that allows
    # DPoP, not only one that requires it.
    "dpop_path_htu",
    # SDK: signs every Connect proof with htm POST, even for the GETs
    # connect-kotlin sends for idempotent RPCs: java-sdk v0.8.0 to v0.17.x,
    # before its RFC 9449 rewrite (java-sdk#374). Platforms that check the
    # request's real method, from v0.18.0, reject those calls.
    "dpop_post_htm",
    # Platform: a configured allowlist of public origins for full-URL DPoP
    # `htu` claims, `server.auth.dpop.htu.origins`, plus `htu.strict`, which
    # rejects path-only proofs (opentdf/platform#4326, DSPX-4707). Detected
    # from the well-known `auth.dpop.htu_origins` key (or legacy
    # `dpop.htu_origins` on service/v0.32.0); see
    # PlatformFeatureSet.dpop_htu_origins for the configured values.
    "dpop_htu_origins",
    "ecwrap",
    # Encrypt more than 64 GB (64e9 bytes) of plaintext. web-sdk refuses past
    # GLOBAL_BYTE_LIMIT, 64e9 (WS-9363); java-sdk refused past 2**36 until
    # java-sdk#393 (0.19.0); go sdk refused past 2**36 until platform#3945
    # (sdk v0.33.0, checked in go/cli.sh).
    "encrypt_over_64gb",
    # DSPX-4703: does this build refuse a manifest whose ``rootSignature.alg``
    # has been downgraded to GMAC? Force-only -- every shim answers no, because
    # there is nothing to ask. The check lives in root-signature validation,
    # which needs the unwrapped payload key and so runs after the KAS rewrap;
    # it adds no flag, subcommand or version field.
    #
    # A GMAC root is not a MAC. The GMAC branch returns the trailing 16 bytes
    # of its input; over a segment's ciphertext that is the tag AES-GCM just
    # produced under the DEK, but over the aggregate hash -- which AES-GCM
    # never processed -- it is a copy of the last segment hash, i.e. manifest
    # data the attacker already controls. Since ``alg`` is read from the
    # unauthenticated manifest, any HS256-rooted TDF can be downgraded onto
    # that branch with no key at all.
    #
    # ``skip_unless_gmac_root_rejected`` therefore forges a root and watches
    # what the reader does, and consults this only as the escape hatch: set
    # ``XT_FORCE_SUPPORTS=gmac_root_rejected`` to run the exploit cases
    # unconditionally, which is how you get a red repro out of a build that is
    # still vulnerable rather than a skip.
    "gmac_root_rejected",
    "hexless",
    "hexaflexible",
    # Load a TDF from an http(s) URL with Range requests, fetching only the
    # bytes a read needs rather than the whole object. DSPX-5112/5113.
    "http_range_source",
    "kasallowlist",
    # Platform: resolve managed keys using the KAS URI from the KAO. Force-only
    # until the first supported release is known -- via XT_FORCE_PLATFORM_SUPPORTS,
    # since it is listed in PLATFORM_ONLY_FEATURES below. KAS also needs the
    # setting on.
    "kas_uri_from_kao",
    # Allow and respect assigning specific keys (kas url + key id) to attributes,
    # including splitting with multiple keys on the same kas (sdk feature),
    # and explicit management of the KAS keys through the policy service (otdfctl+service feature).
    "key_management",
    # Support for encrypting with RSA-4096 managed keys.
    "mechanism-rsa-4096",
    # Support for encrypting with EC curves secp384r1 and secp521r1 managed keys.
    "mechanism-ec-curves-384-521",
    # Support for encrypting with X-Wing hybrid post-quantum/traditional KEM.
    "mechanism-xwing",
    # Support for encrypting with hybrid post-quantum/traditional KEM with NIST Elliptic Curves.
    "mechanism-secpmlkem",
    # Support for pure (non-hybrid) ML-KEM key wrapping: mlkem:768 and mlkem:1024.
    "mechanism-mlkem",
    # Decrypt a KAO array that has two entries with the same split id and KAS
    # URI (the same KAS wrapping the same split more than once). go/java have
    # always tolerated this; web-sdk gained it in 0.20.0 (DSPX-3379).
    "multikao",
    # DSPX-1561 Phase 0: refuse a manifest whose encryptionInformation.keyAccess
    # is empty (or yields no key) when it is loaded, before any KAS call,
    # integrity check, or assertion check, with the SDK's malformed-TDF error;
    # the message contains "no key access objects". The cli.sh gates enable
    # the case for Java from the oldest confirmed passing release, and for Go
    # and JS above their tested failing releases. Force it for branch builds
    # that still report a prior release version:
    # XT_FORCE_SUPPORTS=reject_empty_key_access.
    "reject_empty_key_access",
    # Support for a client-generated ML-KEM key pair as the rewrap "session key"
    # (the ephemeral key used to wrap the KAS's rewrap response back to the
    # client), as opposed to "mechanism-mlkem" which covers ML-KEM as the
    # KAS-managed TDF/KAO wrapping key.
    "session-key-mlkem",
    "ns_grants",
    "obligations",
    # Decrypt only a plaintext byte range (``--offset``/``--length``), reading
    # just the segments that cover it. DSPX-5114/5115/5116.
    "partial_decrypt",
    # DSPX-5219: does a range read check the recorded sizes of the segments it
    # skips, rather than trusting them to place the ones it reads? Force-only,
    # like ``gmac_root_rejected``: there is no CLI surface to ask.
    "segment_layout_verified",
    # Writer-side: switch to the ZIP64 sentinel plus extra field at 2 GiB
    # rather than at 4 GiB.
    #
    # A real 32-bit value in [2**31, 2**32) is *legal* -- the central-directory
    # size and offset fields are unsigned -- so this is a cross-SDK interop
    # convention rather than a spec rule, which is why it is a feature gate and
    # not an unconditional assertion on every writer. A reader that widens
    # those fields with a signed read sees a negative number, and that
    # describes every java-sdk released to date. web-sdk always writes ZIP64;
    # java-sdk adopted the 2 GiB switch in java-sdk#393; go-sdk still switches
    # at 4 GiB. See DSPX-4590 finding 1.
    #
    # Only observable from a payload that reaches the window; hence
    # sizes.MEDIUM_BYTES.
    "zip64-at-2gib",
    # Reader-side: refuse a ZIP64 locator or central-directory offset that no
    # file position can hold before seeking to it. Without the check, java
    # reads 2**63 as a negative long and FileChannelImpl.position throws a
    # bare IllegalArgumentException -- a crash, not a ZIP diagnostic, so
    # test_zip_conformance.py fails the cell. java-sdk#398 added the check
    # after v0.19.1, and opentdf/platform#4043 added it to go-sdk 0.35.0;
    # older go builds fail with a seek error instead. java and js are
    # answered in SDK._uncached_supports (see there for why); go answers from
    # cli.sh, because otdfctl reports the SDK version it was built with.
    "zip64-offset-bounds",
]


ALL_FEATURES: frozenset[feature_type] = frozenset(get_args(feature_type))

#: Features only the platform can report, so only ``XT_FORCE_PLATFORM_SUPPORTS``
#: can force them.
#:
#: Both overrides validate against the same ``feature_type`` Literal, so without
#: this set ``XT_FORCE_SUPPORTS=kas_uri_from_kao`` parses cleanly, forces the
#: feature on for every *SDK*, and leaves the platform gate the test actually
#: consults untouched. That is the silent no-op the validation exists to prevent,
#: just reached by naming the wrong variable instead of misspelling the feature.
#:
#: Deliberately narrow. Most features are legitimately both-sided --
#: ``autoconfigure`` and ``ecwrap`` need the SDK to emit them *and* the platform
#: to honour them, so forcing either side alone is a reasonable thing to ask for.
#: Only add a name here when no ``sdk/*/cli.sh`` has a ``supports`` case for it.
PLATFORM_ONLY_FEATURES: frozenset[feature_type] = frozenset(
    {
        "audit-session-key-type",
        "dpop_bound_tokens",
        "dpop_htu_origins",
        "kas_uri_from_kao",
    }
)

SDK_FORCEABLE_FEATURES = ALL_FEATURES - PLATFORM_ONLY_FEATURES


def _parse_forced_supports(
    raw: str,
    *,
    source: str = "XT_FORCE_SUPPORTS",
    allowed: frozenset[feature_type] = SDK_FORCEABLE_FEATURES,
) -> frozenset[feature_type]:
    """Parse an SDK or platform override into validated feature names.

    An unrecognised name is a hard error rather than a no-op. The override
    exists to turn a skip into a real result, so a typo that quietly left the
    skip in place would be indistinguishable from a clean run -- which is the
    exact failure mode the override is meant to escape.

    ``allowed`` narrows that to the features this particular override can act
    on; a real feature aimed at the wrong variable is the same silent no-op as a
    typo, so it is rejected the same way. The default is the SDK-side set,
    because failing closed is what keeps a new platform-only feature from
    quietly becoming forceable from both.
    """
    names = {n.strip() for n in raw.split(",") if n.strip()}
    unknown = names - ALL_FEATURES
    if unknown:
        raise ValueError(
            f"{source} names unknown feature(s) {sorted(unknown)}; "
            f"valid features are {sorted(allowed)}"
        )
    misdirected = names - allowed
    if misdirected:
        raise ValueError(
            f"{source} cannot force {sorted(misdirected)}: platform-only "
            "feature(s) that no SDK shim reports on. Use "
            "XT_FORCE_PLATFORM_SUPPORTS instead."
        )
    return cast(frozenset[feature_type], frozenset(names))


#: Features to treat as supported no matter what the SDK reports.
#:
#: The ``supports`` case statements live in this repo (``sdk/*/cli.sh``) and
#: answer from a *released* version number, so they say "no" for precisely the
#: unreleased builds a fix needs to be evaluated against. Setting
#: ``XT_FORCE_SUPPORTS=chunky`` alongside ``otdf-sdk-mgr install tip --ref ...``
#: makes those cells run for real and report pass or fail.
#:
#: Applies to every SDK in the run. To force a feature for one side only, narrow
#: the run with ``--sdks-encrypt`` / ``--sdks-decrypt`` rather than adding
#: per-SDK syntax here. Names in :data:`PLATFORM_ONLY_FEATURES` are rejected --
#: see :data:`FORCED_PLATFORM_SUPPORTS`.
FORCED_SUPPORTS = _parse_forced_supports(os.environ.get("XT_FORCE_SUPPORTS", ""))

if FORCED_SUPPORTS:
    logger.warning(
        "XT_FORCE_SUPPORTS is set: treating %s as supported by every SDK. "
        "Results for those features reflect the build under test, not the "
        "shim's version gate.",
        ", ".join(sorted(FORCED_SUPPORTS)),
    )


# Platform overrides are independent of SDK overrides and service configuration.
FORCED_PLATFORM_SUPPORTS = _parse_forced_supports(
    os.environ.get("XT_FORCE_PLATFORM_SUPPORTS", ""),
    source="XT_FORCE_PLATFORM_SUPPORTS",
    # The platform side can force anything: a both-sided feature such as
    # ``ecwrap`` is as legitimate here as ``kas_uri_from_kao``.
    allowed=ALL_FEATURES,
)

if FORCED_PLATFORM_SUPPORTS:
    logger.warning(
        "XT_FORCE_PLATFORM_SUPPORTS is set: treating %s as supported by the "
        "platform. SDK gates and service configuration are unchanged.",
        ", ".join(sorted(FORCED_PLATFORM_SUPPORTS)),
    )


container_version = Literal["4.2.2", "4.3.0"]

policy_type = Literal["plaintext", "encrypted"]
"""How policy (data attributes) should be bound within the output container on encrypt."""


#: ``user_properties`` key conftest uses to carry a :class:`CapabilityGap` from
#: the worker that skipped a cell to the controller that summarises the run.
CAPABILITY_GAP_PROPERTY = "xt_capability_gap"
#: Attribute :meth:`CapabilityGap.skip` sets on the skip exception it raises.
_CAPABILITY_GAP_ATTR = "xt_capability_gap"


@dataclass(frozen=True)
class CapabilityGap:
    """A capability gate that answered no, and why.

    ``subject`` is whoever was asked -- ``js@v0.22.0``, or ``platform service
    0.30.0`` -- and ``detail`` is its own explanation, such as the last line
    the ``cli.sh supports`` probe printed.

    The detail is the point. "doesn't yet support [dpop]" reads the same
    whether the SDK lacks DPoP or the probe is grepping for a flag no release
    ships, and the second is how every js DPoP cell skipped unnoticed
    (DSPX-4333).
    """

    subject: str
    feature: str
    detail: str

    @property
    def reason(self) -> str:
        return f"{self.subject} doesn't yet support [{self.feature}]: {self.detail}"

    def skip(self) -> NoReturn:
        """Skip the current test, carrying this gap on the skip exception.

        A plain ``pytest.skip`` as far as pytest is concerned -- a subclass
        would print its class name where the reason goes. The gap rides along
        as an attribute so conftest's ``pytest_runtest_makereport`` can tell
        this skip from the "not in focus" kind and list it under "capability
        gaps" at the end of the run.
        """
        __tracebackhide__ = True  # report the gate's line, not this one
        exc = pytest.skip.Exception(msg=self.reason)
        setattr(exc, _CAPABILITY_GAP_ATTR, self)
        raise exc

    @staticmethod
    def carried_by(exc: BaseException) -> CapabilityGap | None:
        """The gap a :meth:`skip` exception carries, or None for any other."""
        gap = getattr(exc, _CAPABILITY_GAP_ATTR, None)
        return gap if isinstance(gap, CapabilityGap) else None

    def to_property(self) -> tuple[str, str]:
        """A ``user_properties`` entry, as JSON text so xdist can ship it."""
        return CAPABILITY_GAP_PROPERTY, json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_properties(
        cls, properties: Iterable[tuple[str, object]]
    ) -> list[CapabilityGap]:
        """The gaps recorded by :meth:`to_property`; other properties are ignored."""
        gaps: list[CapabilityGap] = []
        for name, value in properties:
            if name != CAPABILITY_GAP_PROPERTY or not isinstance(value, str):
                continue
            fields = json.loads(value)
            gaps.append(
                cls(
                    subject=str(fields["subject"]),
                    feature=str(fields["feature"]),
                    detail=str(fields["detail"]),
                )
            )
        return gaps


def _probe_detail(feature: str, returncode: int, output: str) -> str:
    """One line on why ``cli.sh supports <feature>`` said no, for a skip reason.

    The exit status plus the last non-blank line the probe printed. Every shim
    exits 2 with ``Unknown feature`` when it has no case for the name, so a
    missing case reads differently from a deliberate no.
    """
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    detail = f"`cli.sh supports {feature}` exited {returncode}"
    if not lines:
        return detail
    last = lines[-1]
    if len(last) > 200:
        last = last[:197] + "..."
    return f"{detail}: {last}"


def capability_gap_lines(gaps: Mapping[CapabilityGap, int]) -> list[str]:
    """Terminal lines for the end-of-run "capability gaps" section."""
    total = sum(gaps.values())
    lines = [
        f"{total} cell{'s' if total != 1 else ''} skipped because a capability "
        "gate said no. If one should say yes, fix the gate: the `supports` "
        "case in sdk/<sdk>/cli.sh, or SDK._uncached_supports or "
        "PlatformFeatureSet in tdfs.py. XT_FORCE_SUPPORTS and "
        "XT_FORCE_PLATFORM_SUPPORTS run the cells regardless.",
    ]
    for gap in sorted(gaps, key=lambda g: (g.subject, g.feature, g.detail)):
        n = gaps[gap]
        lines.append(
            f"  {gap.subject} [{gap.feature}] ({n} cell{'s' if n != 1 else ''}): "
            f"{gap.detail}"
        )
    return lines


def capability_gap_markdown(gaps: Mapping[CapabilityGap, int]) -> str:
    """The same summary as :func:`capability_gap_lines`, for ``$GITHUB_STEP_SUMMARY``."""

    def cell(text: str) -> str:
        return text.replace("|", "\\|")

    total = sum(gaps.values())
    rows = [
        "### Capability gaps",
        "",
        f"{total} cell{'s' if total != 1 else ''} skipped because a capability "
        "gate said no.",
        "",
        "| Subject | Feature | Cells | Why |",
        "| --- | --- | ---: | --- |",
    ]
    rows.extend(
        f"| {cell(gap.subject)} | `{gap.feature}` | {gaps[gap]} | {cell(gap.detail)} |"
        for gap in sorted(gaps, key=lambda g: (g.subject, g.feature, g.detail))
    )
    return "\n".join(rows) + "\n\n"


class PlatformFeatureSet(BaseModel):
    version: str | None = None
    semver: tuple[int, int, int] | None = None
    # `server.auth.dpop.htu.origins` as published in the well-known config:
    # None when the platform predates the setting, [] when it is unset.
    dpop_htu_origins: list[str] | None = None
    # `server.auth.dpop.htu.strict` (or the deprecated `strict_htu`), derived
    # from well-known `auth.dpop.path_only_htu_accepted` when present, falling
    # back to the startup log. None when neither says.
    dpop_htu_strict: bool | None = None
    features: set[feature_type] = {
        "assertions",
        "assertion_verification",
        "autoconfigure",
        "better-messages-2024",
    }

    def __init__(self, **kwargs: dict[str, Any]):
        super().__init__(**kwargs)
        self.features.update(FORCED_PLATFORM_SUPPORTS)
        v = os.getenv("PLATFORM_VERSION")
        if not v:
            print("PLATFORM_VERSION unset or empty; defaulting to 0.9.0")
            v = "0.9.0"

        self.version = v
        ver_match = _version_re.match(v)
        if not ver_match:
            print(f"PLATFORM_VERSION '{v}' does not match the expected format.")
            return
        major, minor, patch, _, _ = ver_match.groups()

        self.semver = (int(major), int(minor), int(patch))

        # TODO: Test bulk rewrap
        # if self.semver >= (0, 4, 40):
        #     self.features.add("bulk_rewrap")

        # While announced in 0.4.39, that version had the wrong salt
        if self.semver >= (0, 4, 40):
            self.features.add("ecwrap")

        # Included in SDK 0.3.27, service 0.4.39
        if self.semver >= (0, 4, 39):
            self.features.add("hexless")
            self.features.add("hexaflexible")

        if self.semver >= (0, 2, 0):
            self.features.add("dpop_bound_tokens")

        if self.semver >= (0, 4, 19):
            self.features.add("ns_grants")

        if self.semver >= (0, 4, 28):
            self.features.add("connectrpc")

        if self.semver >= (0, 6, 0):
            self.features.add("key_management")

        # Audit logging was added in platform v0.10.0
        # Version 0.9.0 and earlier do not emit audit logs
        if self.semver >= (0, 10, 0):
            self.features.add("audit_logging")

        # Both added by opentdf/platform#3814, released in service v0.29.0.
        session_key_fix = self.semver >= (0, 29, 0)
        if session_key_fix:
            self.features.add("audit-session-key-type")

        # Included in service v0.11.0, (Golang SDK v0.10.0, Web-SDK v0.5.0, Java SDK n/a)
        if self.semver >= (0, 11, 0):
            self.features.add("obligations")

        # Included in platform v0.12.0
        if self.semver >= (0, 12, 0):
            self.features.add("attribute_traversal")
        # In ocrypto < 0.10.0, there was a bug that hardcoded to P256 on uncompressing the EC public key,
        # even if the key was actually P384 or P521. This was fixed in ocrypto 0.10.0, so we can only support EC
        # wrapping with those curves on platforms v0.13.0 and later.
        if self.semver >= (0, 13, 0):
            self.features.add("mechanism-ec-curves-384-521")

        # PQ/T KEM support (xwing, secp+ML-KEM hybrids, pure ML-KEM): read km1's
        # startup log rather than guessing by version, since release targets shift
        # and a platform may have keys configured without a finalized version bump.
        # Falls back to HTTP probe if the log file is unavailable.
        # Only attempt on platforms new enough to plausibly have PQ support.
        if self.semver is None or self.semver >= (0, 13, 0):
            algs = _algs_from_km1_log()
            if not algs:
                algs = {
                    a
                    for a in ("hpqt:xwing", "hpqt:secp256r1-mlkem768", "mlkem:768")
                    if _kas_supports_algorithm(a)
                }
            if "hpqt:xwing" in algs:
                self.features.add("mechanism-xwing")
            if any(a.startswith("hpqt:secp") for a in algs):
                self.features.add("mechanism-secpmlkem")
            if any(a.startswith("mlkem:") for a in algs):
                self.features.add("mechanism-mlkem")
                # The rewrap session-key ML-KEM path is gated server-side by the
                # same Preview.MLKEMTDFEnabled flag as the KAS-managed mechanism,
                # but that flag predates the session-key code path, so also
                # require a release that has it.
                if session_key_fix:
                    self.features.add("session-key-mlkem")

        # DPoP capabilities via well-known. Branch builds report stale semver
        # so we probe the live endpoint instead of gating by version.
        wk = _fetch_well_known()
        if wk:
            algs = wk.get("dpop_signing_alg_values_supported")
            if isinstance(algs, list) and algs:
                self.features.update(("dpop", "dpop_bound_tokens"))
            if wk.get("dpop_nonce_required") is True:
                self.features.add("dpop_nonce_challenge")
            auth_block = wk.get("auth")
            dpop_block = (
                auth_block.get("dpop")
                if isinstance(auth_block, dict)
                and isinstance(auth_block.get("dpop"), dict)
                else wk.get("dpop")
            )
            origins = (
                dpop_block.get("htu_origins") if isinstance(dpop_block, dict) else None
            )
            if isinstance(origins, list):
                self.features.add("dpop_htu_origins")
                self.dpop_htu_origins = [str(o) for o in origins]
                path_only = (
                    dpop_block.get("path_only_htu_accepted")
                    if isinstance(dpop_block, dict)
                    else None
                )
                if isinstance(path_only, bool):
                    self.dpop_htu_strict = not path_only
                else:
                    self.dpop_htu_strict = _dpop_htu_strict_from_log(
                        _platform_log_path()
                    )

        print(f"PLATFORM_VERSION '{v}' supports [{', '.join(self.features)}]")
        if self.dpop_htu_origins is not None:
            print(
                f"DPoP htu origins {self.dpop_htu_origins}, strict={self.dpop_htu_strict}"
            )

    def dpop_htu_forms(self) -> frozenset[Literal["path", "url"]]:
        """The DPoP htu forms this platform accepts on Connect routes."""
        if "dpop" in self.features:  # RFC 9449, service v0.18.0+
            if self.dpop_htu_strict:
                return frozenset({"url"})
            return frozenset({"path", "url"})
        return frozenset({"path"})

    def skip_if_unsupported(self, *features: feature_type):
        """Skip the current test if any of the given features are unsupported."""
        for feature in features:
            if feature not in self.features:
                CapabilityGap(
                    subject=f"platform service {self.version}",
                    feature=feature,
                    detail="not among the features detected for this "
                    "platform, which the session header lists",
                ).skip()


_cached_pfs: PlatformFeatureSet | None = None


def get_platform_features() -> PlatformFeatureSet:
    """Return a cached PlatformFeatureSet singleton."""
    global _cached_pfs
    if _cached_pfs is None:
        _cached_pfs = PlatformFeatureSet()
    return _cached_pfs


class DataAttribute(BaseModel):
    attribute: str
    isDefault: bool | None = None
    displayName: str | None = None
    pubKey: str | None = None
    kasUrl: str | None = None
    schemaVersion: str | None = None


class PolicyBody(BaseModel):
    dataAttributes: list[DataAttribute] | None = None
    dissem: list[str] | None = None


class Policy(BaseModel):
    uuid: str
    body: PolicyBody


class PolicyBinding(BaseModel):
    alg: str
    hash: str


class KeyAccessObject(BaseModel):
    type: str
    url: str
    protocol: str
    wrappedKey: str
    policyBinding: str | PolicyBinding
    encryptedMetadata: str | None = None
    kid: str | None = None
    sid: str | None = None
    ephemeralPublicKey: str | None = None
    tdf_spec_version: str | None = None


class EncryptionMethod(BaseModel):
    algorithm: str
    iv: str | None = None
    isStreamable: bool | None = False


class IntegritySignature(BaseModel):
    alg: str | None = "HS256"
    sig: bytes


class IntegritySegment(BaseModel):
    hash: bytes
    segmentSize: int | None = None
    encryptedSegmentSize: int | None = None


class Integrity(BaseModel):
    rootSignature: IntegritySignature
    segmentHashAlg: str
    segmentSizeDefault: int | None = 0
    encryptedSegmentSizeDefault: int | None = 0
    segments: list[IntegritySegment] = []


class PayloadReference(BaseModel):
    type: str
    url: str
    protocol: str
    isEncrypted: bool
    mimeType: str | None = None
    tdf_spec_version: str | None = None


class EncryptionInformation(BaseModel):
    type: str
    policy: str
    keyAccess: list[KeyAccessObject]
    method: EncryptionMethod
    integrityInformation: Integrity

    @property
    def policy_object(self) -> Policy:
        b = base64.b64decode(self.policy)
        return Policy.model_validate_json(b)

    @policy_object.setter
    def policy_object(self, value: Policy):
        b = value.model_dump_json().encode()
        self.policy = base64.b64encode(b).decode()


class Manifest(BaseModel):
    encryptionInformation: EncryptionInformation
    payload: PayloadReference
    assertions: list[tdfassertions.Assertion] | None = []
    schemaVersion: str | None = None


_version_re = re.compile(
    r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9a-zA-Z.-]+))?(?:\+([0-9a-zA-Z.-]+))?$"
)
_partial_version_re = re.compile(
    r"^(\d+)(?:\.(\d+)(?:\.(\d+))?)?(?:-([0-9a-zA-Z.-]*))?(?:\+([0-9a-zA-Z.-]*))?$"
)


def manifest(tdf_file: Path) -> Manifest:
    with zipfile.ZipFile(tdf_file, "r") as tdfz:
        with tdfz.open("0.manifest.json") as manifestEntry:
            return Manifest.model_validate_json(manifestEntry.read())


def manifest_json(tdf_file: Path) -> dict[str, Any]:
    """The manifest as written, including fields not present in the Manifest type.

    This is useful for computing assertion over the JSON the writer emitted, including
    removed or experimental fields the model does not declare.
    """
    with zipfile.ZipFile(tdf_file, "r") as tdfz:
        with tdfz.open("0.manifest.json") as manifestEntry:
            return json.load(manifestEntry)


# Create a modified variant of a TDF by manipulating its manifest
def update_manifest(
    scenario_name: str, tdf_file: Path, manifest_change: Callable[[Manifest], Manifest]
) -> Path:
    # get the parent directory of the tdf file
    tmp_dir = tdf_file.parent
    fname = tdf_file.stem
    unzipped_dir = tmp_dir / f"{fname}-{scenario_name}-unzipped"
    with zipfile.ZipFile(tdf_file, "r") as zipped:
        zipped.extractall(unzipped_dir)
    with (unzipped_dir / "0.manifest.json").open("r") as manifest_file:
        manifest_data = Manifest.model_validate_json(manifest_file.read())
    new_manifest_data = manifest_change(manifest_data)
    with (unzipped_dir / "0.manifest.json").open("w") as manifest_file:
        # exclude_unset so the rewrite carries only what the original manifest
        # said plus whatever manifest_change touched. Without it every optional
        # field is re-emitted as an explicit null, and a reader that distinguishes
        # absent from null changes its mind: web-sdk omits per-segment
        # encryptedSegmentSize and falls back to encryptedSegmentSizeDefault, but
        # "encryptedSegmentSize": null makes it fail with "Failed to fetch entire
        # segment". A tamper test whose subject is mangled before the reader sees
        # it fails for the wrong reason, and reports it as tamper detected.
        manifest_file.write(
            new_manifest_data.model_dump_json(by_alias=True, exclude_unset=True)
        )
    outfile = tmp_dir / f"{fname}-{scenario_name}.tdf"
    with zipfile.ZipFile(outfile, "w") as zipped:
        for folder_name, _, filenames in os.walk(unzipped_dir):
            folder = Path(folder_name)
            for filename in filenames:
                file_path = folder / filename
                zipped.write(file_path, file_path.relative_to(unzipped_dir))
    # Cleanup the unzipped directory; its contents are now stored as outfile
    shutil.rmtree(unzipped_dir, ignore_errors=True)
    return outfile


# Create a modified variant of a TDF by manipulating its payload
def update_payload(
    scenario_name: str, tdf_file: Path, payload_change: Callable[[bytes], bytes]
) -> Path:
    tmp_dir = tdf_file.parent
    fname = tdf_file.stem
    unzipped_dir = tmp_dir / f"{fname}-{scenario_name}-unzipped"
    with zipfile.ZipFile(tdf_file, "r") as zipped:
        zipped.extractall(unzipped_dir)
    with (unzipped_dir / "0.payload").open("rb") as payload_file:
        payload_data = payload_file.read()
    new_payload_data = payload_change(payload_data)
    with (unzipped_dir / "0.payload").open("wb") as payload_file:
        payload_file.write(new_payload_data)
    outfile = tmp_dir / f"{fname}-{scenario_name}.tdf"
    with zipfile.ZipFile(outfile, "w") as zipped:
        for folder_name, _, filenames in os.walk(unzipped_dir):
            for filename in filenames:
                file_path = Path(folder_name) / filename
                zipped.write(file_path, file_path.relative_to(unzipped_dir))
    # Cleanup the unzipped directory; its contents are now stored as outfile
    shutil.rmtree(unzipped_dir, ignore_errors=True)
    return outfile


#: Length in bytes of an AES-GCM tag, and so of whatever the GMAC branch of
#: ``calculateSignature`` returns.
GMAC_TAG_BYTES = 16

#: Length in bytes of an HMAC-SHA256 digest.
HS256_DIGEST_BYTES = 32


def is_legacy_manifest(manifest: Manifest) -> bool:
    """True for a 4.2.2-shaped container, which hex-encodes before base64.

    Mirrors the readers' own test: go uses ``manifest.TDFVersion == ""`` and
    web-sdk ``isTargetSpecLegacyTDF``, both of which come down to an absent
    ``schemaVersion``.
    """
    return not manifest.schemaVersion


def decode_integrity_value(value: bytes, legacy: bool) -> bytes:
    """Decode a ``rootSignature.sig`` / ``segment.hash`` field to raw bytes.

    ``value`` is the base64 *text* as it appears in the manifest -- pydantic
    stores these ``bytes`` fields verbatim rather than decoding them, so this
    takes exactly one base64 step, plus a hex step for legacy containers.
    """
    decoded = base64.b64decode(value, validate=True)
    if legacy:
        return bytes.fromhex(decoded.decode("ascii"))
    return decoded


def aggregate_hash(manifest: Manifest) -> bytes:
    """The bytes a reader signs at the root: every segment hash, concatenated.

    Base64-decoded but *not* hex-decoded, even for a legacy container: every
    SDK builds this buffer by base64-decoding ``segment.hash`` and appending
    the result, so for a 4.2.2 file the aggregate is a run of ASCII hex.
    """
    segments = manifest.encryptionInformation.integrityInformation.segments
    return b"".join(base64.b64decode(s.hash, validate=True) for s in segments)


def forge_gmac_root_signature(manifest: Manifest, alg: str = "GMAC") -> Manifest:
    """Rewrite the root signature the way a keyless attacker can (DSPX-4703).

    Declares ``alg`` (any casing of GMAC; the readers compare case
    insensitively) and emits the trailing 16 bytes of the aggregate hash as
    the signature. Both inputs are manifest data the attacker already holds,
    which is the whole finding: the GMAC branch never touches the DEK, so
    "sign the root" degenerates into "copy the last segment hash".

    Mirrors ``forgeGMACRootSignature`` in
    ``platform/sdk/tdf_root_signature_test.go``, plus the legacy hex wrapper
    that ``calculateSignature(..., isLegacyTDF=true)`` applies.

    Mutates and returns ``manifest`` so it composes with
    :func:`update_manifest`.
    """
    aggregate = aggregate_hash(manifest)
    if len(aggregate) < GMAC_TAG_BYTES:
        raise ValueError(
            f"aggregate hash is {len(aggregate)} bytes; need at least "
            f"{GMAC_TAG_BYTES} to forge a GMAC root signature"
        )
    forged = aggregate[-GMAC_TAG_BYTES:]
    if is_legacy_manifest(manifest):
        forged = forged.hex().encode()
    root = manifest.encryptionInformation.integrityInformation.rootSignature
    root.alg = alg
    root.sig = base64.b64encode(forged)
    return manifest


def encrypted_segment_sizes(manifest: Manifest) -> list[int]:
    """Each segment's ciphertext length, defaulting an absent per-segment size.

    web-sdk omits ``encryptedSegmentSize`` whenever it equals the
    manifest-level default, so a caller slicing ``0.payload`` into segments
    cannot read the field directly.
    """
    ii = manifest.encryptionInformation.integrityInformation
    default = ii.encryptedSegmentSizeDefault or 0
    return [s.encryptedSegmentSize or default for s in ii.segments]


def validate_manifest_schema(tdf_file: Path):
    ## Get the schema file
    schema_file_path = os.getenv("SCHEMA_FILE")
    if not schema_file_path:
        raise ValueError("SCHEMA_FILE environment variable is not set or is empty.")
    elif not os.path.isfile(schema_file_path):
        raise FileNotFoundError(f"Schema file '{schema_file_path}' not found.")
    with open(schema_file_path) as schema_file:
        schema = json.load(schema_file)

    ## Load the manifest file directly from the zipfile
    with zipfile.ZipFile(tdf_file, "r") as zipped:
        with zipped.open("0.manifest.json") as manifest_file:
            manifest = json.load(manifest_file)

    ## Validate
    jsonschema.validate(instance=manifest, schema=schema)


def fmt_env(env: dict[str, str]) -> str:
    a: list[str] = []
    for k, v in env.items():
        a.append(f"{k}='{v}'")
    return " ".join(a)


class SDK:
    sdk: sdk_type
    version: str
    _supports: dict[feature_type, bool]
    #: Why the ``cli.sh supports`` probe said no, for features it was asked.
    _probe_details: dict[feature_type, str]

    def __init__(self, sdk: sdk_type, version: str = "main"):
        self.sdk = sdk
        self.path = f"sdk/{sdk}/dist/{version}/cli.sh"
        self._supports = {}
        self._probe_details = {}
        self.version = version
        if not os.path.isfile(self.path):
            raise FileNotFoundError(f"SDK executable not found at path: {self.path}")

    def __str__(self) -> str:
        return f"{self.sdk}@{self.version}"

    def __repr__(self) -> str:
        return f"SDK(sdk={self.sdk!r}, version={self.version!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SDK):
            return NotImplemented
        return self.sdk == other.sdk and self.version == other.version

    def __hash__(self) -> int:
        return hash((self.sdk, self.version))

    def is_released(self) -> bool:
        return bool(
            re.fullmatch(
                r"(?:sdk/)?v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", self.version
            )
        )

    def is_final_release(self) -> bool:
        """True only for a plain ``vX.Y.Z`` tag -- no prerelease, no build metadata.

        :meth:`is_released` accepts ``v0.29.0-rc.1``, and :meth:`semver`
        parses it to the same ``(0, 29, 0)`` as the final release, so ordering
        by semver alone leaves the two tied and directory-listing order breaks
        the tie. Callers that must not pick a release candidate by accident --
        choosing a benchmark baseline, for one -- want this instead.
        """
        return bool(re.fullmatch(r"(?:sdk/)?v?\d+\.\d+\.\d+", self.version))

    def semver(self) -> tuple[int, int, int] | None:
        """Parsed (major, minor, patch), or None for branch builds like 'main'.

        Lets callers order the installed versions -- picking the newest
        release as a benchmark baseline, for instance.
        """
        return _parse_semver(self.version.removeprefix("sdk/"))

    def encrypt_command(
        self,
        pt_file: Path,
        ct_file: Path,
        mime_type: str = "application/octet-stream",
        container: container_type = "ztdf",
        attr_values: list[str] | None = None,
        assert_value: str = "",
        policy_mode: str = "encrypted",
        target_mode: container_version | None = None,
    ) -> tuple[list[str], dict[str, str]]:
        """Build the argv and CLI-specific env vars for an encrypt invocation.

        Split out from :meth:`encrypt` so that callers which need to run the
        command themselves -- the benchmark harness measures resource usage
        around it -- share this one definition of the `XT_WITH_*` contract
        instead of keeping a second copy that drifts.

        The returned env holds only the CLI-specific overrides; merge it over
        ``os.environ`` before handing it to a subprocess.
        """
        c = [
            self.path,
            "encrypt",
            str(pt_file),
            str(ct_file),
            container,
        ]

        local_env: dict[str, str] = {}
        if mime_type:
            local_env |= {"XT_WITH_MIME_TYPE": mime_type}

        if attr_values:
            local_env |= {"XT_WITH_ATTRIBUTES": ",".join(attr_values)}

        if assert_value:
            local_env |= {"XT_WITH_ASSERTIONS": assert_value}

        if target_mode:
            local_env |= {"XT_WITH_TARGET_MODE": target_mode}

        return c, local_env

    def encrypt(
        self,
        pt_file: Path,
        ct_file: Path,
        mime_type: str = "application/octet-stream",
        container: container_type = "ztdf",
        attr_values: list[str] | None = None,
        assert_value: str = "",
        policy_mode: str = "encrypted",
        target_mode: container_version | None = None,
    ):
        c, local_env = self.encrypt_command(
            pt_file,
            ct_file,
            mime_type=mime_type,
            container=container,
            attr_values=attr_values,
            assert_value=assert_value,
            policy_mode=policy_mode,
            target_mode=target_mode,
        )
        logger.debug(f"enc [{' '.join([fmt_env(local_env)] + c)}]")
        env = dict(os.environ)
        env |= local_env
        with cli_log(env):
            result = subprocess.run(c, env=env, capture_output=True)
        if result.returncode != 0:
            if result.stdout:
                logger.error("enc stdout: %s", result.stdout.decode(errors="replace"))
            if result.stderr:
                logger.error("enc stderr: %s", result.stderr.decode(errors="replace"))
            raise subprocess.CalledProcessError(
                result.returncode, c, output=result.stdout, stderr=result.stderr
            )

    def decrypt_command(
        self,
        ct_file: Path | str,
        rt_file: Path,
        container: container_type = "ztdf",
        assert_keys: str = "",
        verify_assertions: bool = True,
        kasallowlist: str = "",
        ignore_kas_allowlist: bool = False,
        session_key_algorithm: str = "",
        plaintext_range: tuple[int, int | None] | None = None,
    ) -> tuple[list[str], dict[str, str]]:
        """Build the argv and CLI-specific env vars for a decrypt invocation.

        See :meth:`encrypt_command` for why this is separate. ``expect_error``
        has no counterpart here: it selects how the caller runs the command,
        not what the command is.

        ``ct_file`` may be an http(s) URL (feature ``http_range_source``).
        ``plaintext_range`` is ``(offset, length)``; a length of None means to
        the end (feature ``partial_decrypt``).
        """
        c = [
            self.path,
            "decrypt",
            str(ct_file),
            str(rt_file),
            container,
        ]

        local_env: dict[str, str] = {}
        if assert_keys:
            local_env |= {"XT_WITH_ASSERTION_VERIFICATION_KEYS": assert_keys}
        if session_key_algorithm:
            local_env |= {"XT_WITH_SESSION_KEY_ALGORITHM": session_key_algorithm}
        if not verify_assertions:
            local_env |= {"XT_WITH_VERIFY_ASSERTIONS": "false"}
        if kasallowlist:
            local_env |= {"XT_WITH_KAS_ALLOWLIST": kasallowlist}
        if ignore_kas_allowlist:
            local_env |= {"XT_WITH_IGNORE_KAS_ALLOWLIST": "true"}
        if plaintext_range is not None:
            offset, length = plaintext_range
            length_s = "" if length is None else str(length)
            local_env |= {"XT_WITH_PLAINTEXT_RANGE": f"{offset}:{length_s}"}
        return c, local_env

    def decrypt(
        self,
        ct_file: Path | str,
        rt_file: Path,
        container: container_type = "ztdf",
        assert_keys: str = "",
        verify_assertions: bool = True,
        expect_error: bool = False,
        kasallowlist: str = "",
        ignore_kas_allowlist: bool = False,
        session_key_algorithm: str = "",
        plaintext_range: tuple[int, int | None] | None = None,
    ):
        c, local_env = self.decrypt_command(
            ct_file,
            rt_file,
            container=container,
            assert_keys=assert_keys,
            verify_assertions=verify_assertions,
            kasallowlist=kasallowlist,
            ignore_kas_allowlist=ignore_kas_allowlist,
            session_key_algorithm=session_key_algorithm,
            plaintext_range=plaintext_range,
        )
        logger.info(f"dec [{' '.join([fmt_env(local_env)] + c)}]")
        env = dict(os.environ)
        env |= local_env
        if expect_error:
            with cli_log(env):
                subprocess.check_output(c, stderr=subprocess.STDOUT, env=env)
        else:
            with cli_log(env):
                result = subprocess.run(c, env=env, capture_output=True)
            if result.returncode != 0:
                if result.stdout:
                    logger.error(
                        "dec stdout: %s", result.stdout.decode(errors="replace")
                    )
                if result.stderr:
                    logger.error(
                        "dec stderr: %s", result.stderr.decode(errors="replace")
                    )
                raise subprocess.CalledProcessError(
                    result.returncode, c, output=result.stdout, stderr=result.stderr
                )

    def supports(self, feature: feature_type) -> bool:
        if feature in FORCED_SUPPORTS:
            return True
        if feature in self._supports:
            return self._supports[feature]
        self._supports[feature] = self._uncached_supports(feature)
        return self._supports[feature]

    def skip_if_unsupported(self, *features: feature_type):
        for feature in features:
            if not self.supports(feature):
                CapabilityGap(
                    subject=str(self),
                    feature=feature,
                    detail=self._probe_details.get(
                        feature,
                        "answered no by SDK._uncached_supports in tdfs.py, "
                        "without asking cli.sh",
                    ),
                ).skip()

    def _uncached_supports(self, feature: feature_type) -> bool:
        match (feature, self.sdk):
            case ("key_management", "js") if self.version == "v0.2.0":
                # JS SDK v0.2.0 incorrectly reports support for key_management.
                return False
            case ("autoconfigure", ("go" | "java")):
                return True
            case ("multikao", ("go" | "java")):
                # go/java reconstruct by skipping already-satisfied splits, so a
                # duplicate KAS on the same split has always decrypted.
                return True
            case ("chunky", "js"):
                # web-sdk is the SDK that omits the sizes, and it defaults them
                # on the way back in (lib/tdf3/src/tdf.ts destructures
                # `segmentSize = segmentSizeDefault`). Both halves have been
                # there since it started omitting them in 2022, so js->js has
                # always round-tripped at multi-segment sizes.
                #
                # go and java answer this from their own `cli.sh supports`
                # case statement, which is in this repo, not theirs -- see
                # sdk/{go,java}/cli.sh. Both say no today. Flipping one is a
                # deliberate edit *here* once the fix releases; it does not
                # happen by itself when the SDK merges a patch.
                #
                # To evaluate a fix before it releases, set
                # XT_FORCE_SUPPORTS=chunky -- see FORCED_SUPPORTS above.
                return True
            case ("better-messages-2024", ("js" | "java")):
                return True
            case ("ns_grants", ("go" | "java")):
                return True
            case ("mechanism-rsa-4096", "go"):
                return True
            case ("mechanism-ec-curves-384-521", "go"):
                return True
            case ("mechanism-ec-curves-384-521", "js"):
                return False
            case ("zip64-offset-bounds", "java"):
                # Not answerable from cli.sh: a source build's jar reports the
                # last *released* version, so java@main says 0.19.1 just like
                # the release that lacks the check. Only the install directory
                # tells them apart. Branch builds are assumed to carry
                # java-sdk#398 (merged 2026-10-20); one cut before it fails
                # the cells instead of skipping them.
                release = self.semver()
                return release is None or release > (0, 19, 1)
            case ("zip64-offset-bounds", "js"):
                return True
            case ("encrypt_over_64gb", "java"):
                release = self.semver()
                return release is None or release >= (0, 19, 0)
            case ("encrypt_over_64gb", "js"):
                return False
            case _:
                pass

        c = [
            self.path,
            "supports",
            feature,
        ]
        logger.info(f"sup [{' '.join(c)}]")
        # Captured, not inherited: pytest shows a test's output only when it
        # fails, so the probe's explanation would never reach a skip.
        result = subprocess.run(
            c,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            check=False,
        )
        output = result.stdout.strip()
        if output:
            logger.info(f"sup {self} {feature} -> {result.returncode}: {output}")
        if result.returncode == 0:
            return True
        self._probe_details[feature] = _probe_detail(feature, result.returncode, output)
        return False


def all_versions_of(sdk: sdk_type) -> list[SDK]:
    sdk_path = os.path.join("sdk", sdk, "dist")
    if not os.path.isdir(sdk_path):
        return []
    return [
        SDK(sdk, version)
        for version in os.listdir(sdk_path)
        if os.path.isdir(os.path.join(sdk_path, version))
    ]


def parse_sdk_spec(spec: str) -> list[SDK]:
    """Parse an SDK specifier into SDK objects.

    Supports:
    - "go" or "go@*" → all versions in sdk/go/dist/
    - "go@main" or "go@v0.18.0" → only that specific version
    """
    if "@" in spec:
        sdk_type_val, version = spec.split("@", 1)
        if not is_sdk_type(sdk_type_val):
            raise ValueError(f"Unknown SDK type: {sdk_type_val!r}")
        if version == "*":
            return all_versions_of(sdk_type_val)
        return [SDK(sdk_type_val, version)]
    if not is_sdk_type(spec):
        raise ValueError(f"Unknown SDK type: {spec!r}")
    return all_versions_of(spec)


def skip_if_unsupported(sdk: SDK, *features: feature_type):
    pfs = get_platform_features()
    pfs.skip_if_unsupported(*features)
    sdk.skip_if_unsupported(*features)


def skip_hexless_skew(encrypt_sdk: SDK, decrypt_sdk: SDK):
    if encrypt_sdk.supports("hexaflexible"):
        return
    if encrypt_sdk.supports("hexless") and not decrypt_sdk.supports("hexless"):
        pytest.skip(
            f"{decrypt_sdk} sdk doesn't yet support [hexless], but {encrypt_sdk} does"
        )


def skip_connectrpc_skew(encrypt_sdk: SDK, decrypt_sdk: SDK, pfs: PlatformFeatureSet):
    return False


def elides_segment_sizes(ct_file: Path) -> bool:
    """True if any segment leaves its size to the manifest-level default.

    Asked of the container rather than of the writer that produced it. Only
    web-sdk omits these today, but "which SDK omits them" is a fact with a
    version axis and a fix pending on two others, and reading the manifest
    costs one central-directory seek. If go or java ever start eliding, the
    gate below picks it up with no edit here.
    """
    integrity = manifest(ct_file).encryptionInformation.integrityInformation
    return any(
        s.segmentSize is None or s.encryptedSegmentSize is None
        for s in integrity.segments
    )


def skip_chunky_skew(ct_file: Path, decrypt_sdk: SDK):
    """Skip if ``ct_file`` needs segment-size defaulting and the reader lacks it.

    A skip and not an asserted failure: this cell runs on the PR gate, where a
    permanently-red job trains people to ignore it, and unlike
    :func:`zip64_reader_is_broken` it needs no dated guess about which release
    carries the fix.

    The cost is that it stays skipped until somebody edits
    ``sdk/{go,java}/cli.sh`` to answer yes -- the ``supports`` case statement
    lives in this repo, so a fix merging in java-sdk or platform does not flip
    it. The acceptance criteria on DSPX-4589 and DSPX-4590 both name this cell
    for that reason.

    To evaluate an unreleased fix, set ``XT_FORCE_SUPPORTS=chunky`` (or pass
    ``force-supports: chunky`` to the workflow dispatch) so this returns early
    and the cell reports a real pass or fail. See :data:`FORCED_SUPPORTS`.
    """
    if decrypt_sdk.supports("chunky"):
        return
    if not elides_segment_sizes(ct_file):
        return
    pytest.skip(
        f"{decrypt_sdk} sdk doesn't yet support [chunky]: {ct_file.name} omits "
        "per-segment sizes, which this reader cannot default from the manifest"
    )


#: First java-sdk release containing java-sdk#393.
#:
#: Before it, ``ZipReader.readInt()`` sign-extends, so a central-directory
#: offset in ``[2**31, 2**32)`` comes back negative and the read fails or
#: seeks to nonsense. A 2.1 GiB payload puts the manifest's offset exactly
#: there. See DSPX-4592.
#:
#: Keep this honest, and note that both directions of getting it wrong fail
#: the run rather than hiding: set too high, a release that does carry the fix
#: reads the container correctly and the "must fail" assertion fires; set too
#: low, a pre-fix release is expected to succeed and its real failure is
#: reported as a defect. Update it when the release with #393 actually ships,
#: not when the PR merges.
JAVA_ZIP64_READER_FIX = (0, 19, 0)


def zip64_reader_is_broken(decrypt_sdk: SDK) -> bool:
    """True for decryptors known to mishandle a real 32-bit value in the band.

    The caller asserts the decrypt *fails* for these, rather than marking the
    cell xfail. That is deliberate on both counts: a node-level xfail would
    swallow every unrelated failure in the rest of the cell, and asserting the
    failure means a build that has quietly been fixed turns the cell red so
    somebody comes and deletes this predicate.

    Branch builds (``main``) have no semver and are never assumed broken --
    they are the builds expected to carry the fix.
    """
    sv = decrypt_sdk.semver()
    return decrypt_sdk.sdk == "java" and sv is not None and sv < JAVA_ZIP64_READER_FIX


def _parse_semver(version: str) -> tuple[int, int, int] | None:
    """Parse a version string (with optional 'v' prefix) into (major, minor, patch)."""
    m = _version_re.match(version.lstrip("v"))
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _otdfctl_semver() -> tuple[int, int, int] | None:
    """Parse otdfctl version from OTDFCTL_HEADS; None if unresolvable (main, dev, etc.)."""
    oh = os.environ.get("OTDFCTL_HEADS", "[]")
    try:
        heads = json.loads(oh)
    except json.JSONDecodeError:
        return None
    if not heads:
        return None
    return _parse_semver(str(heads[0]))


# go SDK ≤ this version used pre-ocrypto-0.13.0 hybrid KEM format (non-conformant).
_PQC_HYBRID_FORMAT_CUTOFF = (0, 33, 0)


def skip_pqc_hybrid_format_skew(encrypt_sdk: SDK | None = None) -> None:
    """Skip if the encrypt SDK or otdfctl predates the lib/ocrypto v0.13.0 hybrid-KEM format.

    Two independent sources of format incompatibility:
    - otdfctl ≤ 0.33.0: registers hybrid KAS keys in old non-conformant format.
    - go encrypt SDK ≤ 0.33.0: produces hybrid KEM ciphertexts (wrappedKey) in old format.
    Either causes opaque crypto failures when paired with a platform that has hybrid PQC
    support enabled (new-format KAS); skip early with a clear message instead.
    """
    pfs = get_platform_features()
    if (
        "mechanism-xwing" not in pfs.features
        and "mechanism-secpmlkem" not in pfs.features
    ):
        return
    otdfctl_ver = _otdfctl_semver()
    if otdfctl_ver is not None and otdfctl_ver <= _PQC_HYBRID_FORMAT_CUTOFF:
        pytest.skip(
            f"otdfctl v{'.'.join(map(str, otdfctl_ver))} predates lib/ocrypto v0.13.0; "
            "hybrid key material format is incompatible with this platform"
        )
    if (
        encrypt_sdk is not None
        and encrypt_sdk.sdk == "go"
        and encrypt_sdk.is_released()
    ):
        sdk_ver = _parse_semver(encrypt_sdk.version)
        if sdk_ver is not None and sdk_ver <= _PQC_HYBRID_FORMAT_CUTOFF:
            pytest.skip(
                f"{encrypt_sdk} predates lib/ocrypto v0.13.0; "
                "hybrid KEM ciphertext format is incompatible with this platform"
            )


def select_target_version(
    encrypt_sdk: SDK, decrypt_sdk: SDK
) -> container_version | None:
    if encrypt_sdk.supports("hexaflexible") and not decrypt_sdk.supports("hexless"):
        return "4.2.2"
    if encrypt_sdk.supports("hexaflexible") and decrypt_sdk.supports("hexless"):
        return "4.3.0"
    return None
