"""Offline tests for tdfs.py's anti-vacuous-green machinery (DSPX-4592, DSPX-4638).

No platform, no SDK, no subprocess. ``_parse_forced_supports``,
``zip64_reader_is_broken``, and ``skip_chunky_skew`` are all safeguards built
specifically to stop a real regression from hiding behind a skip or a stale
xfail -- so they are worth testing on their own, the same way the ZIP64
parser they sit next to is tested in ``test_zip64_units.py``.

The GMAC root forgery (DSPX-4703) is here for a related reason: an exploit
helper that quietly forges the wrong bytes would make the security tests in
``test_root_signature.py`` pass for the wrong reason.
"""

import base64
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

import tdfs

# --- tdfs._parse_forced_supports ---------------------------------------------


class TestParseForcedSupports:
    def test_parses_comma_and_whitespace_separated_names(self):
        assert tdfs._parse_forced_supports(" hexless, dpop ,ecwrap") == frozenset(
            {"hexless", "dpop", "ecwrap"}
        )

    def test_empty_string_yields_empty_set(self):
        assert tdfs._parse_forced_supports("") == frozenset()
        assert tdfs._parse_forced_supports("   ") == frozenset()

    def test_unknown_name_raises(self):
        """The whole point of this function: a typo must not be a silent no-op."""
        with pytest.raises(ValueError, match="unknown feature"):
            tdfs._parse_forced_supports("hexles")

    def test_platform_only_name_is_rejected_by_the_sdk_override(self):
        """Naming the wrong variable is the same no-op as a typo, so it fails the same.

        XT_FORCE_SUPPORTS=kas_uri_from_kao would otherwise parse, force the
        feature on for every SDK, and leave the platform gate the tests actually
        consult untouched -- a green run that tested nothing.
        """
        with pytest.raises(ValueError, match="XT_FORCE_PLATFORM_SUPPORTS instead"):
            tdfs._parse_forced_supports("kas_uri_from_kao")

    def test_platform_only_name_is_accepted_by_the_platform_override(self):
        assert tdfs._parse_forced_supports(
            "kas_uri_from_kao",
            source="XT_FORCE_PLATFORM_SUPPORTS",
            allowed=tdfs.ALL_FEATURES,
        ) == frozenset({"kas_uri_from_kao"})

    def test_both_sided_features_stay_forceable_from_either_side(self):
        """The exclusion is narrow on purpose; ecwrap needs both sides to cooperate."""
        assert "ecwrap" in tdfs.SDK_FORCEABLE_FEATURES
        assert tdfs._parse_forced_supports("ecwrap") == frozenset({"ecwrap"})
        assert tdfs._parse_forced_supports(
            "ecwrap",
            source="XT_FORCE_PLATFORM_SUPPORTS",
            allowed=tdfs.ALL_FEATURES,
        ) == frozenset({"ecwrap"})

    def test_a_typo_is_reported_as_unknown_not_as_misdirected(self):
        """The two failures have different fixes, so they must not share a message."""
        with pytest.raises(ValueError, match="unknown feature") as excinfo:
            tdfs._parse_forced_supports("kas_uri_from_ka0")
        assert "XT_FORCE_PLATFORM_SUPPORTS instead" not in str(excinfo.value)

    def test_the_sdk_valid_list_does_not_advertise_platform_only_names(self):
        """A rejection that then lists the rejected name as valid is a dead end."""
        with pytest.raises(ValueError, match="unknown feature") as excinfo:
            tdfs._parse_forced_supports("hexles")
        assert "kas_uri_from_kao" not in str(excinfo.value)

    @pytest.mark.parametrize(
        "feature",
        [
            "session-encryption-mechanism-default-mlkem",
            "session-key-rsa4096",
        ],
    )
    def test_session_encryption_mechanism_features_are_sdk_forceable(
        self, feature: str
    ):
        assert feature in tdfs.ALL_FEATURES
        assert feature in tdfs.SDK_FORCEABLE_FEATURES
        assert tdfs._parse_forced_supports(feature) == frozenset({feature})


# --- Platform forced support ------------------------------------------------


@pytest.mark.parametrize("platform_version", ["0.12.0", "main", ""])
@pytest.mark.parametrize("forced", [False, True])
def test_platform_forced_supports(
    monkeypatch: pytest.MonkeyPatch, platform_version: str, forced: bool
):
    monkeypatch.setenv("PLATFORM_VERSION", platform_version)
    # A source tag alone must not imply feature support.
    monkeypatch.setenv("PLATFORM_TAG", "main")
    monkeypatch.setattr(tdfs, "FORCED_SUPPORTS", tdfs._parse_forced_supports("dpop"))
    monkeypatch.setattr(
        tdfs,
        "FORCED_PLATFORM_SUPPORTS",
        tdfs._parse_forced_supports("dpop_nonce_challenge" if forced else ""),
    )
    monkeypatch.setattr(tdfs, "_fetch_well_known", lambda: None)

    features = tdfs.PlatformFeatureSet()
    assert ("dpop_nonce_challenge" in features.features) is forced
    # An SDK override must not force the corresponding platform feature.
    assert "dpop" not in features.features


def test_platform_forced_supports_do_not_leak(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PLATFORM_VERSION", "main")
    monkeypatch.setattr(
        tdfs,
        "FORCED_PLATFORM_SUPPORTS",
        tdfs._parse_forced_supports("dpop_nonce_challenge"),
    )
    forced = tdfs.PlatformFeatureSet()
    monkeypatch.setattr(tdfs, "FORCED_PLATFORM_SUPPORTS", frozenset())
    unforced = tdfs.PlatformFeatureSet()
    assert "dpop_nonce_challenge" in forced.features
    assert "dpop_nonce_challenge" not in unforced.features


def test_platform_override_does_not_override_sdk(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(tdfs, "FORCED_SUPPORTS", frozenset())
    monkeypatch.setattr(
        tdfs,
        "FORCED_PLATFORM_SUPPORTS",
        tdfs._parse_forced_supports("dpop_nonce_challenge"),
    )
    sdk = object.__new__(tdfs.SDK)
    sdk._supports = {"dpop_nonce_challenge": False}
    assert not sdk.supports("dpop_nonce_challenge")


def test_platform_session_key_rsa4096_version_gate(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(tdfs, "FORCED_PLATFORM_SUPPORTS", frozenset())
    monkeypatch.setattr(tdfs, "_fetch_well_known", lambda: None)
    monkeypatch.setattr(tdfs, "_algs_from_km1_log", lambda: set())
    monkeypatch.setattr(tdfs, "_kas_supports_algorithm", lambda _alg: False)

    monkeypatch.setenv("PLATFORM_VERSION", "0.7.0")
    assert "session-key-rsa4096" not in tdfs.PlatformFeatureSet().features

    monkeypatch.setenv("PLATFORM_VERSION", "0.7.1")
    assert "session-key-rsa4096" in tdfs.PlatformFeatureSet().features

    monkeypatch.setenv("PLATFORM_VERSION", "0.29.0")
    pfs = tdfs.PlatformFeatureSet()
    assert "session-key-rsa4096" in pfs.features
    assert "audit-session-key-type" in pfs.features


def test_unknown_platform_override_names_source():
    with pytest.raises(ValueError, match="XT_FORCE_PLATFORM_SUPPORTS names unknown"):
        tdfs._parse_forced_supports("dpop_typo", source="XT_FORCE_PLATFORM_SUPPORTS")


# --- tdfs.zip64_reader_is_broken ----------------------------------------------


def _stub_sdk(sdk: str, semver: tuple[int, int, int] | None) -> tdfs.SDK:
    """A duck-typed stand-in exposing only what zip64_reader_is_broken reads."""
    return cast(tdfs.SDK, SimpleNamespace(sdk=sdk, semver=lambda: semver))


class TestZip64ReaderIsBroken:
    """Which decryptors ``test_zip64.py`` requires a decrypt failure from.

    Only java before #393, and only when it reports a release version. Each
    "False" here is a build the test holds to a successful roundtrip, so a
    predicate that were too generous would turn a real regression into an
    expected failure.
    """

    def test_pre_fix_java_is_broken(self):
        assert tdfs.zip64_reader_is_broken(_stub_sdk("java", (0, 18, 0)))

    def test_the_fix_release_itself_is_not(self):
        """Boundary: the constant names the first release *with* the fix."""
        assert not tdfs.zip64_reader_is_broken(
            _stub_sdk("java", tdfs.JAVA_ZIP64_READER_FIX)
        )

    def test_a_later_java_is_not(self):
        major, minor, patch = tdfs.JAVA_ZIP64_READER_FIX
        assert not tdfs.zip64_reader_is_broken(
            _stub_sdk("java", (major, minor, patch + 1))
        )

    def test_another_sdk_is_never_broken(self):
        """The defect is java's ZipReader; an old go is not a stand-in for it."""
        assert not tdfs.zip64_reader_is_broken(_stub_sdk("go", (0, 1, 0)))

    def test_a_branch_build_is_not(self):
        """A branch build (e.g. 'main') has no semver and is expected to carry the fix.

        If it does not, the cell fails loudly -- which is the correct report
        for a branch that has regressed, and is exactly what happened on the
        first live run against java@main.
        """
        assert not tdfs.zip64_reader_is_broken(_stub_sdk("java", None))


# --- zip64-offset-bounds ------------------------------------------------------


def _installed_sdk(sdk: tdfs.sdk_type, version: str) -> tdfs.SDK:
    """A real SDK, minus the constructor's check that its cli.sh exists.

    No ``path`` either: an answer that fell through to the shim would raise
    AttributeError rather than quietly run whatever is installed.
    """
    s = object.__new__(tdfs.SDK)
    s.sdk, s.version, s._supports = sdk, version, {}
    return s


class TestZip64OffsetBounds:
    """Which decryptors ``test_zip_conformance.py`` skips the 2**63 offsets for.

    Each "True" is a build held to a clean rejection, and each "False" skips
    the cells for that build -- so a gate that answered False too readily
    would hide a regression instead of reporting it. One that answers True
    too readily fails loudly on the crash instead.
    """

    @pytest.fixture(autouse=True)
    def _no_forced_supports(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(tdfs, "FORCED_SUPPORTS", frozenset())

    @pytest.mark.parametrize("version", ["v0.19.1", "v0.18.0"])
    def test_java_releases_without_the_check_skip(self, version: str):
        assert not _installed_sdk("java", version).supports("zip64-offset-bounds")

    @pytest.mark.parametrize("version", ["v0.19.2", "v0.20.0"])
    def test_a_later_java_release_runs(self, version: str):
        assert _installed_sdk("java", version).supports("zip64-offset-bounds")

    def test_a_java_branch_build_runs(self):
        """main's jar reports the last release, so only the directory name counts."""
        assert _installed_sdk("java", "main").supports("zip64-offset-bounds")

    def test_js_always_runs(self):
        assert _installed_sdk("js", "v0.1.0").supports("zip64-offset-bounds")


# --- tdfs.hexless_policy_binding_is_rejected -------------------------------------


class TestHexlessPolicyBindingIsRejected:
    """Which platforms ``test_tdf_with_hexless_policy_binding`` treats as pre-fix.

    Each "False" here is a platform held to a successful decrypt, so a
    predicate that were too generous would hide a KAS that regressed.
    """

    @pytest.mark.parametrize("tag", ["v0.29.0", "v0.29.1", "service/v0.29.1"])
    def test_a_pre_fix_release_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch, tag: str
    ):
        monkeypatch.setenv("PLATFORM_TAG", tag)
        assert tdfs.hexless_policy_binding_is_rejected()

    def test_the_bug_release_itself_is_rejected(self, monkeypatch: pytest.MonkeyPatch):
        """Boundary: the constant names the first release *with* the bug."""
        major, minor, patch = tdfs.PLATFORM_HEXLESS_POLICY_BINDING_BUG
        monkeypatch.setenv("PLATFORM_TAG", f"v{major}.{minor}.{patch}")
        assert tdfs.hexless_policy_binding_is_rejected()

    def test_a_release_before_the_bug_is_not(self, monkeypatch: pytest.MonkeyPatch):
        """Before opentdf/platform#2095, KAS accepted the hexless form."""
        monkeypatch.setenv("PLATFORM_TAG", "v0.5.2")
        assert not tdfs.hexless_policy_binding_is_rejected()

    @pytest.mark.parametrize("prefix", ["v", "service/v"])
    def test_the_fix_release_itself_is_not(
        self, monkeypatch: pytest.MonkeyPatch, prefix: str
    ):
        """Boundary: the constant names the first release *with* the fix."""
        major, minor, patch = tdfs.PLATFORM_HEXLESS_POLICY_BINDING_FIX
        monkeypatch.setenv("PLATFORM_TAG", f"{prefix}{major}.{minor}.{patch}")
        assert not tdfs.hexless_policy_binding_is_rejected()

    def test_a_branch_build_is_not(self, monkeypatch: pytest.MonkeyPatch):
        """main reports the last release's PLATFORM_VERSION, so that is not consulted."""
        monkeypatch.setenv("PLATFORM_TAG", "main")
        monkeypatch.setenv("PLATFORM_VERSION", "0.29.1")
        assert not tdfs.hexless_policy_binding_is_rejected()

    def test_no_tag_is_not(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("PLATFORM_TAG", raising=False)
        monkeypatch.setenv("PLATFORM_VERSION", "0.29.1")
        assert not tdfs.hexless_policy_binding_is_rejected()


# --- tdfs.elides_segment_sizes / tdfs.skip_chunky_skew ------------------------


def _manifest_zip(tmp_path: Path, name: str, *, elides: bool) -> Path:
    """A minimal container with just enough manifest to exercise elides_segment_sizes."""
    segments = [
        {
            "hash": "aaaa",
            "segmentSize": None if elides else 1000,
            "encryptedSegmentSize": None if elides else 1028,
        },
        {"hash": "bbbb", "segmentSize": 1000, "encryptedSegmentSize": 1028},
    ]
    manifest = {
        "encryptionInformation": {
            "type": "split",
            "policy": "",
            "keyAccess": [
                {
                    "type": "wrapped",
                    "url": "http://kas.example/kas",
                    "protocol": "kas",
                    "wrappedKey": "x",
                    "policyBinding": "y",
                }
            ],
            "method": {"algorithm": "AES-256-GCM"},
            "integrityInformation": {
                "rootSignature": {"sig": "sig"},
                "segmentHashAlg": "GMAC",
                "segments": segments,
            },
        },
        "payload": {
            "type": "reference",
            "url": "0.payload",
            "protocol": "zip",
            "isEncrypted": True,
        },
    }
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("0.manifest.json", json.dumps(manifest))
        z.writestr("0.payload", b"")
    return p


class _StubDecryptSDK:
    """A duck-typed stand-in for the one method skip_chunky_skew calls."""

    def __init__(self, supports_chunky: bool) -> None:
        self._supports_chunky = supports_chunky

    def supports(self, feature: str) -> bool:
        assert feature == "chunky"
        return self._supports_chunky

    def __str__(self) -> str:
        return "stub@main"


class TestElidesSegmentSizes:
    def test_true_when_any_segment_omits_a_size(self, tmp_path: Path):
        ct_file = _manifest_zip(tmp_path, "elides.tdf", elides=True)
        assert tdfs.elides_segment_sizes(ct_file)

    def test_false_when_every_segment_is_fully_sized(self, tmp_path: Path):
        ct_file = _manifest_zip(tmp_path, "full.tdf", elides=False)
        assert not tdfs.elides_segment_sizes(ct_file)


class TestSkipChunkySkew:
    def test_skips_when_needed_and_unsupported(self, tmp_path: Path):
        ct_file = _manifest_zip(tmp_path, "elides.tdf", elides=True)
        decrypt_sdk = cast(tdfs.SDK, _StubDecryptSDK(supports_chunky=False))
        with pytest.raises(pytest.skip.Exception):
            tdfs.skip_chunky_skew(ct_file, decrypt_sdk)

    def test_does_not_skip_when_reader_supports_chunky(self, tmp_path: Path):
        ct_file = _manifest_zip(tmp_path, "elides.tdf", elides=True)
        decrypt_sdk = cast(tdfs.SDK, _StubDecryptSDK(supports_chunky=True))
        tdfs.skip_chunky_skew(ct_file, decrypt_sdk)

    def test_does_not_skip_when_container_does_not_elide(self, tmp_path: Path):
        ct_file = _manifest_zip(tmp_path, "full.tdf", elides=False)
        decrypt_sdk = cast(tdfs.SDK, _StubDecryptSDK(supports_chunky=False))
        tdfs.skip_chunky_skew(ct_file, decrypt_sdk)


# --- tdfs.forge_gmac_root_signature (DSPX-4703) -------------------------------


def _integrity_manifest(
    hashes: list[bytes], *, schema_version: str | None = "4.3.0"
) -> tdfs.Manifest:
    """A manifest carrying the given raw segment hashes, encoded as the wire does.

    ``segment.hash`` and ``rootSignature.sig`` hold the base64 *text*, so the
    fixture encodes once here and the helper under test must decode exactly
    once. Legacy (4.2.2) containers hex-encode before base64.
    """
    legacy = schema_version is None

    def encode(raw: bytes) -> str:
        return base64.b64encode(raw.hex().encode() if legacy else raw).decode()

    return tdfs.Manifest.model_validate(
        {
            "encryptionInformation": {
                "type": "split",
                "policy": "",
                "keyAccess": [],
                "method": {"algorithm": "AES-256-GCM"},
                "integrityInformation": {
                    "rootSignature": {"alg": "HS256", "sig": "aG9uZXN0"},
                    "segmentHashAlg": "GMAC",
                    "segments": [{"hash": encode(h)} for h in hashes],
                },
            },
            "payload": {
                "type": "reference",
                "url": "0.payload",
                "protocol": "zip",
                "isEncrypted": True,
            },
            "schemaVersion": schema_version,
        }
    )


class TestForgeGMACRootSignature:
    def test_sig_is_the_trailing_16_bytes_of_the_aggregate(self):
        """No key involved: the forged root is a slice of the segment hashes."""
        hashes = [bytes([i]) * 16 for i in range(1, 4)]
        m = tdfs.forge_gmac_root_signature(_integrity_manifest(hashes))

        root = m.encryptionInformation.integrityInformation.rootSignature
        assert root.alg == "GMAC"
        # Segment hashes are 16 bytes each, so the trailing 16 bytes of the
        # aggregate are exactly the last segment hash -- the finding in one line.
        assert base64.b64decode(root.sig) == hashes[-1]

    def test_decodes_segment_hashes_exactly_once(self):
        """Guards the double-decode trap in the pydantic models.

        ``segment.hash`` is the base64 text as ``bytes``. Decoding it twice
        would still produce *some* 16 bytes for many inputs, so the check has
        to be against the known aggregate rather than against a length.
        """
        hashes = [b"\x00\x11\x22\x33" * 4, b"\xaa\xbb\xcc\xdd" * 4]
        m = tdfs.forge_gmac_root_signature(_integrity_manifest(hashes))

        assert tdfs.aggregate_hash(m) == b"".join(hashes)
        root = m.encryptionInformation.integrityInformation.rootSignature
        assert base64.b64decode(root.sig) == b"".join(hashes)[-16:]

    def test_legacy_container_hex_encodes_before_base64(self):
        """4.2.2 runs the signature through hex first; the aggregate does not.

        Readers build the aggregate by base64-decoding each hash and appending,
        which for a legacy file yields a run of ASCII hex. Only the resulting
        signature gets the extra hex step.
        """
        hashes = [bytes([i]) * 16 for i in range(1, 4)]
        m = tdfs.forge_gmac_root_signature(
            _integrity_manifest(hashes, schema_version=None)
        )

        aggregate = b"".join(h.hex().encode() for h in hashes)
        assert tdfs.aggregate_hash(m) == aggregate
        root = m.encryptionInformation.integrityInformation.rootSignature
        assert base64.b64decode(root.sig) == aggregate[-16:].hex().encode()

    def test_casing_is_preserved(self):
        m = tdfs.forge_gmac_root_signature(_integrity_manifest([b"\x01" * 16]), "GMac")
        assert m.encryptionInformation.integrityInformation.rootSignature.alg == "GMac"

    def test_too_short_an_aggregate_raises(self):
        """Better a loud error than a silently unforgeable signature."""
        with pytest.raises(ValueError, match="aggregate hash"):
            tdfs.forge_gmac_root_signature(_integrity_manifest([b"\x01" * 4]))


class TestEncryptedSegmentSizes:
    def test_falls_back_to_the_manifest_default(self, tmp_path: Path):
        ct_file = _manifest_zip(tmp_path, "elides.tdf", elides=True)
        m = tdfs.manifest(ct_file)
        m.encryptionInformation.integrityInformation.encryptedSegmentSizeDefault = 1028
        assert tdfs.encrypted_segment_sizes(m) == [1028, 1028]

    def test_uses_the_per_segment_override(self, tmp_path: Path):
        ct_file = _manifest_zip(tmp_path, "full.tdf", elides=False)
        assert tdfs.encrypted_segment_sizes(tdfs.manifest(ct_file)) == [1028, 1028]


# --- make_hexless_policy_binding / change_hexless_policy_binding ------------------------
#
# The xtest for hexless-form policy bindings rewrites a real manifest. If the
# rewrite produced the wrong bytes, the positive test would fail for the wrong
# reason and the negative one would pass for it.


def _binding_manifest(binding: object) -> tdfs.Manifest:
    return tdfs.Manifest.model_validate(
        {
            "encryptionInformation": {
                "type": "split",
                "policy": "",
                "keyAccess": [
                    {
                        "type": "wrapped",
                        "url": "http://kas",
                        "protocol": "kas",
                        "wrappedKey": "",
                        "policyBinding": binding,
                    }
                ],
                "method": {"algorithm": "AES-256-GCM"},
                "integrityInformation": {
                    "rootSignature": {"alg": "HS256", "sig": ""},
                    "segmentHashAlg": "GMAC",
                    "segments": [],
                },
            },
            "payload": {
                "type": "reference",
                "url": "0.payload",
                "protocol": "zip",
                "isEncrypted": True,
            },
        }
    )


_MAC = bytes(range(32))
_LEGACY = base64.b64encode(_MAC.hex().encode()).decode()
_HEXLESS = base64.b64encode(_MAC).decode()


def _binding_hash(m: tdfs.Manifest) -> str:
    pb = m.encryptionInformation.keyAccess[0].policyBinding
    return pb.hash if isinstance(pb, tdfs.PolicyBinding) else pb


class TestHexlessPolicyBinding:
    @pytest.mark.parametrize(
        "binding",
        [{"alg": "HS256", "hash": _LEGACY}, _LEGACY],
        ids=["object", "string"],
    )
    def test_legacy_hex_becomes_hexless_form_of_the_same_hmac(self, binding: object):
        from test_tdfs import make_hexless_policy_binding

        assert (
            _binding_hash(make_hexless_policy_binding(_binding_manifest(binding)))
            == _HEXLESS
        )

    def test_hexless_form_is_left_as_is(self):
        from test_tdfs import make_hexless_policy_binding

        m = _binding_manifest({"alg": "HS256", "hash": _HEXLESS})
        assert _binding_hash(make_hexless_policy_binding(m)) == _HEXLESS

    def test_altered_hexless_form_is_well_formed_but_wrong(self):
        from test_tdfs import change_hexless_policy_binding

        m = change_hexless_policy_binding(
            _binding_manifest({"alg": "HS256", "hash": _LEGACY})
        )
        altered = base64.b64decode(_binding_hash(m))
        assert len(altered) == len(_MAC)
        assert altered != _MAC


class TestChangePolicyBinding:
    @pytest.mark.parametrize(
        "binding",
        [{"alg": "HS256", "hash": _LEGACY}, _LEGACY],
        ids=["object", "string"],
    )
    def test_legacy_hex_stays_well_formed_hex_with_a_wrong_hmac(self, binding: object):
        """A malformed binding is rejected before the HMAC is ever compared."""
        from test_tdfs import change_policy_binding

        m = change_policy_binding(_binding_manifest(binding))
        altered = bytes.fromhex(base64.b64decode(_binding_hash(m)).decode())
        assert len(altered) == len(_MAC)
        assert altered != _MAC
