import base64
import hashlib
import hmac
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import rfc8785
from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

Type = Literal["handling", "other"]
Scope = Literal["payload", "tdo"]
AppliesTo = Literal["encrypted", "unencrypted"]
BindingMethod = Literal["jws", "JWS"]


class Statement(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    format: str
    schema_: str = Field(..., alias="schema")
    value: str | dict[str, str]


class Binding(BaseModel):
    method: BindingMethod
    signature: str


class AssertionKey(BaseModel):
    alg: str
    key: str


class Assertion(BaseModel):
    id: str
    type: Type
    scope: Scope
    appliesToState: AppliesTo
    statement: Statement
    binding: Binding | None = None
    signingKey: AssertionKey | None = None


class AssertionVerificationKeys(BaseModel):
    keys: dict[str, AssertionKey]


def load_assertions(path: Path | str) -> list[Assertion]:
    return TypeAdapter(list[Assertion]).validate_json(Path(path).read_text())


def load_verification_keys(path: Path | str) -> AssertionVerificationKeys:
    return AssertionVerificationKeys.model_validate_json(Path(path).read_text())


#### ASSERTION PARSING
#
# Reference parsing shared by the assertion hash and binding verifier: strict
# JSON, case-sensitive modelled member names, exact assertion IDs, and binding
# form checks. The verifier below checks a parsed assertion against a selected
# key.

#: Reason codes for assertion parsing and binding failures.
REASONS = frozenset(
    {
        "invalid-json",
        "duplicate-member",
        "ambiguous-member",
        "invalid-id",
        "invalid-statement",
        "invalid-binding",
        "unsupported-binding",
        "unsupported-algorithm",
        "algorithm-mismatch",
        "invalid-embedded-key",
        "signer-not-permitted",
        "signature-invalid",
        "binding-mismatch",
        "configuration-error",
    }
)


class AssertionFailure(Exception):
    """A manifest or assertion fails a check with one of the reason codes."""

    def __init__(self, reason: str, detail: str) -> None:
        if reason not in REASONS:
            raise ValueError(f"unknown reason {reason!r}")
        super().__init__(f"reason={reason}: {detail}")
        self.reason = reason
        self.detail = detail


#: Member names checked for case variants at each manifest and assertion level.
MANIFEST_NAMES = (
    "assertions",
    "encryptionInformation",
    "payload",
    "schemaVersion",
    "tdf_spec_version",
)
PAYLOAD_NAMES = (
    "type",
    "url",
    "protocol",
    "mimeType",
    "isEncrypted",
    "tdf_spec_version",
)
ENCRYPTION_NAMES = ("type", "policy", "keyAccess", "method", "integrityInformation")
KEY_ACCESS_NAMES = (
    "type",
    "url",
    "protocol",
    "wrappedKey",
    "policyBinding",
    "encryptedMetadata",
    "kid",
    "sid",
    "schemaVersion",
    "ephemeralPublicKey",
)
POLICY_BINDING_NAMES = ("alg", "hash")
METHOD_NAMES = ("algorithm", "iv", "isStreamable")
INTEGRITY_NAMES = (
    "rootSignature",
    "segmentHashAlg",
    "segmentSizeDefault",
    "encryptedSegmentSizeDefault",
    "segments",
)
ROOT_SIGNATURE_NAMES = ("alg", "sig")
SEGMENT_NAMES = ("hash", "segmentSize", "encryptedSegmentSize")
ASSERTION_NAMES = ("id", "type", "scope", "appliesToState", "statement", "binding")
STATEMENT_NAMES = ("format", "schema", "value")
BINDING_NAMES = ("method", "signature", "bdo")

# The simple case folds that Go's strings.EqualFold applies to ASCII letters,
# besides the ASCII case pairs themselves: U+017F LATIN SMALL LETTER LONG S and
# U+212A KELVIN SIGN.
_NON_ASCII_FOLDS = {"\u017f": "s", "\u212a": "k"}


def _fold(c: str) -> str:
    if "A" <= c <= "Z":
        return c.lower()
    return _NON_ASCII_FOLDS.get(c, c)


def _same_fold(left: str, right: str) -> bool:
    return len(left) == len(right) and all(
        _fold(a) == _fold(b) for a, b in zip(left, right, strict=True)
    )


def is_case_variant(name: str, modelled: str) -> bool:
    """True when ``name`` is a case variant of the ASCII name ``modelled``.

    Same number of code points, and each folds to the lowercase of the
    modelled name's code point at that position. Deliberately not Unicode
    case folding, ``str.lower``, or Java's ``equalsIgnoreCase``: those also
    match names such as ``ıd`` or ``ﬆatement``, which Go's decoder does not.
    """
    return name != modelled and _same_fold(name, modelled)


def _object_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for name, value in pairs:
        if name in obj:
            raise AssertionFailure("duplicate-member", f"duplicate member {name!r}")
        obj[name] = value
    return obj


def _not_json(name: str) -> Any:
    raise AssertionFailure("invalid-json", f"{name} is not a JSON value")


def loads_strict(raw: str | bytes) -> Any:
    """Parse RFC 8259 JSON, rejecting duplicate member names while parsing.

    Names are compared after escapes are decoded, so ``"id"`` and
    ``"\\u0069d"`` are duplicates. Every number becomes a float, the IEEE 754
    double that JCS works with; out-of-range numbers become infinities, which
    ``check_ijson`` rejects where the contract requires it.
    """
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as e:
            raise AssertionFailure("invalid-json", f"not UTF-8: {e}") from None
    try:
        return json.loads(
            raw,
            object_pairs_hook=_object_without_duplicates,
            parse_float=float,
            parse_int=float,
            parse_constant=_not_json,
        )
    except json.JSONDecodeError as e:
        raise AssertionFailure("invalid-json", str(e)) from None
    except RecursionError:
        raise AssertionFailure("invalid-json", "nested too deeply") from None


def _check_text(text: str, what: str) -> None:
    for c in text:
        cp = ord(c)
        if 0xD800 <= cp <= 0xDFFF:
            raise AssertionFailure(
                "invalid-json", f"{what} contains surrogate U+{cp:04X}"
            )
        if 0xFDD0 <= cp <= 0xFDEF or cp & 0xFFFE == 0xFFFE:
            raise AssertionFailure(
                "invalid-json", f"{what} contains noncharacter U+{cp:04X}"
            )


def check_ijson(value: Any) -> None:
    """Reject values forbidden by RFC 7493 (I-JSON) inside an assertion.

    Surrogate code points (lone surrogates; a valid escaped pair has already
    been combined into one code point), Unicode noncharacters, and numbers
    outside the IEEE 754 double range.
    """
    match value:
        case str():
            _check_text(value, "string")
        case float() if math.isinf(value):
            raise AssertionFailure("invalid-json", "number outside the double range")
        case dict():
            for name, member in value.items():
                _check_text(name, "member name")
                check_ijson(member)
        case list():
            for element in value:
                check_ijson(element)


def _check_names(
    obj: dict[str, Any],
    modelled: tuple[str, ...],
    level: str,
    *,
    allow_is_streamable: bool = False,
) -> None:
    seen: list[str] = []
    for name in obj:
        for previous in seen:
            if is_case_variant(name, previous):
                raise AssertionFailure(
                    "ambiguous-member",
                    f"{level} members {name!r} and {previous!r} are case variants",
                )
        seen.append(name)
        for m in modelled:
            if allow_is_streamable and name == "IsStreamable" and m == "isStreamable":
                continue
            if is_case_variant(name, m):
                raise AssertionFailure(
                    "ambiguous-member",
                    f"{level} member {name!r} is a case variant of {m!r}",
                )


def _check_level(value: Any, modelled: tuple[str, ...], level: str) -> None:
    if isinstance(value, dict):
        _check_names(value, modelled, level)


def _check_assertion_names(a: dict[str, Any]) -> None:
    _check_names(a, ASSERTION_NAMES, "assertion")
    for member, modelled in (
        ("statement", STATEMENT_NAMES),
        ("binding", BINDING_NAMES),
    ):
        sub = a.get(member)
        if isinstance(sub, dict):
            _check_names(sub, modelled, member)


def parse_assertion(raw: str | bytes) -> dict[str, Any]:
    """Parse one assertion from its JSON wire representation.

    Duplicate members anywhere, case variants at the assertion, ``statement``,
    and ``binding`` levels, then I-JSON. Does not check ``id``; see
    ``assertion_id``.
    """
    a = loads_strict(raw)
    if not isinstance(a, dict):
        raise AssertionFailure("invalid-json", "an assertion must be a JSON object")
    _check_assertion_names(a)
    check_ijson(a)
    return a


def parse_manifest(raw: str | bytes) -> dict[str, Any]:
    """Parse a manifest before checking individual assertion bindings.

    Duplicate members anywhere in the manifest; case variants at each modelled
    object level; I-JSON inside each assertion object. Other manifest
    validation is outside this parse step.
    """
    m = loads_strict(raw)
    if not isinstance(m, dict):
        raise AssertionFailure("invalid-json", "a manifest must be a JSON object")
    _check_names(m, MANIFEST_NAMES, "manifest")
    _check_level(m.get("payload"), PAYLOAD_NAMES, "payload")
    encryption = m.get("encryptionInformation")
    if isinstance(encryption, dict):
        _check_names(encryption, ENCRYPTION_NAMES, "encryptionInformation")
        key_access = encryption.get("keyAccess")
        if isinstance(key_access, list):
            for kao in key_access:
                if isinstance(kao, dict):
                    _check_names(kao, KEY_ACCESS_NAMES, "keyAccess")
                    _check_level(
                        kao.get("policyBinding"), POLICY_BINDING_NAMES, "policyBinding"
                    )
        method = encryption.get("method")
        if isinstance(method, dict):
            _check_names(method, METHOD_NAMES, "method", allow_is_streamable=True)
        integrity = encryption.get("integrityInformation")
        if isinstance(integrity, dict):
            _check_names(integrity, INTEGRITY_NAMES, "integrityInformation")
            _check_level(
                integrity.get("rootSignature"), ROOT_SIGNATURE_NAMES, "rootSignature"
            )
            segments = integrity.get("segments")
            if isinstance(segments, list):
                for segment in segments:
                    _check_level(segment, SEGMENT_NAMES, "segment")
    listed = m.get("assertions")
    objects = (
        [a for a in listed if isinstance(a, dict)] if isinstance(listed, list) else []
    )
    for a in objects:
        _check_assertion_names(a)
    for a in objects:
        check_ijson(a)
    return m


def assertion_id(a: dict[str, Any]) -> str:
    """Return the exact ``id``: a nonempty string, never trimmed or folded."""
    identifier = a.get("id")
    if not isinstance(identifier, str) or not identifier:
        raise AssertionFailure(
            "invalid-id", f"id must be a nonempty string, not {identifier!r}"
        )
    return identifier


def check_statement(a: dict[str, Any]) -> None:
    """Check statement types separately from binding verification.

    ``statement`` must be an object whose ``value`` is a string or an object.
    """
    statement = a.get("statement")
    if not isinstance(statement, dict):
        raise AssertionFailure("invalid-statement", "statement is not an object")
    if not isinstance(statement.get("value"), str | dict):
        raise AssertionFailure(
            "invalid-statement", "statement.value is neither a string nor an object"
        )


def binding_form(a: dict[str, Any]) -> Literal["jws"]:
    """Identify the binding form; only JWS signatures are supported.

    The form follows from which of ``signature`` and ``bdo`` are present,
    before ``method`` is looked at.
    """
    if "binding" not in a:
        raise AssertionFailure("invalid-binding", "no binding")
    binding = a["binding"]
    if not isinstance(binding, dict):
        raise AssertionFailure("invalid-binding", "binding is not an object")
    has_signature, has_bdo = "signature" in binding, "bdo" in binding
    if has_signature and has_bdo:
        raise AssertionFailure("invalid-binding", "binding has both forms")
    if not has_signature and not has_bdo:
        raise AssertionFailure("invalid-binding", "binding has neither form")
    if has_bdo:
        raise AssertionFailure(
            "unsupported-binding", "STANAG 4778 binding objects are not supported"
        )
    if not isinstance(binding["signature"], str):
        raise AssertionFailure("invalid-binding", "binding.signature is not a string")
    method = binding.get("method", "jws")
    if not isinstance(method, str):
        raise AssertionFailure("invalid-binding", "binding.method is not a string")
    if method not in ("jws", "JWS"):
        raise AssertionFailure(
            "unsupported-binding", f"unsupported binding method {method!r}"
        )
    return "jws"


def _as_doubles(value: Any) -> Any:
    """Every JSON number is a double to JCS, but ``json.load`` makes ints."""
    match value:
        case bool():
            return value
        case int():
            try:
                return float(value)
            except OverflowError:
                raise AssertionFailure(
                    "invalid-json", "number outside the double range"
                ) from None
        case dict():
            return {k: _as_doubles(v) for k, v in value.items()}
        case list():
            return [_as_doubles(v) for v in value]
        case _:
            return value


#### BINDING CHECKS
#
# Every SDK binds an assertion the same way: a compact JWS whose claims are
#   assertionHash: hex(SHA-256(JCS(assertion as received, minus its binding)))
#   assertionSig:  base64(aggregateHash || assertionHash)
# where aggregateHash is the concatenated, base64-decoded segment hashes, and
# assertionHash is appended as raw bytes -- or as its hex text, for manifests
# with no schemaVersion (4.2.2 and earlier). The JWS is signed with the
# assertion's own key if it has one, else HS256 over the payload key.


@dataclass(frozen=True)
class Jws:
    header: dict[str, Any]
    claims: dict[str, Any]
    signing_input: bytes
    signature: bytes


def _b64url_decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def parse_jws(token: str) -> Jws:
    parts = token.split(".")
    assert len(parts) == 3, (
        f"binding signature is not a compact JWS ({len(parts)} part(s))"
    )
    header, claims = (json.loads(_b64url_decode(p)) for p in parts[:2])
    return Jws(
        header=header,
        claims=claims,
        signing_input=f"{parts[0]}.{parts[1]}".encode("ascii"),
        signature=_b64url_decode(parts[2]),
    )


def verify_jws_signature(jws: Jws, key: AssertionKey) -> None:
    assert jws.header.get("alg") == key.alg, (
        f"binding signed with {jws.header.get('alg')!r}, expected {key.alg!r}"
    )
    match key.alg:
        case "HS256":
            # The CLIs all take the HS256 key string's UTF-8 bytes as the secret.
            mac = hmac.new(key.key.encode("utf-8"), jws.signing_input, hashlib.sha256)
            assert hmac.compare_digest(mac.digest(), jws.signature), (
                "HS256 binding signature does not verify"
            )
        case "RS256":
            public_key = serialization.load_pem_public_key(key.key.encode("ascii"))
            assert isinstance(public_key, rsa.RSAPublicKey)
            try:
                public_key.verify(
                    jws.signature,
                    jws.signing_input,
                    padding.PKCS1v15(),
                    hashes.SHA256(),
                )
            except InvalidSignature:
                raise AssertionError(
                    "RS256 binding signature does not verify"
                ) from None
        case _:
            assert False, f"unsupported binding algorithm {key.alg!r}"


def assertion_hash(assertion: dict[str, Any] | str | bytes) -> str:
    """Compute ``assertionHash`` for an assertion.

    Lowercase hex SHA-256 of the RFC 8785 (JCS) form of the assertion as
    received, minus only its top-level ``binding``. Raw JSON text is parsed
    with ``parse_assertion`` first; a dict, such as an element of
    ``tdfs.manifest_json``, is taken as already parsed.
    """
    a = parse_assertion(assertion) if isinstance(assertion, str | bytes) else assertion
    unbound = {k: _as_doubles(v) for k, v in a.items() if k != "binding"}
    return hashlib.sha256(rfc8785.dumps(unbound)).hexdigest()


def bound_assertion_sig(aggregate: bytes, hash_hex: str, legacy: bool) -> str:
    """Build the ``assertionSig`` claim binding ``hash_hex`` to a payload.

    ``aggregate`` is the concatenated, base64-decoded segment hashes. The
    assertion hash is appended as its 32 raw bytes, or as its 64 hex
    characters under the legacy (4.2.2) encoding.
    """
    bound = hash_hex.encode("ascii") if legacy else bytes.fromhex(hash_hex)
    return base64.b64encode(aggregate + bound).decode("ascii")


def assertion_sig(manifest: dict[str, Any], hash_hex: str) -> str:
    """The ``assertionSig`` claim a writer must produce for ``hash_hex``."""
    segments = manifest["encryptionInformation"]["integrityInformation"]["segments"]
    aggregate = b"".join(base64.b64decode(s["hash"], validate=True) for s in segments)
    return bound_assertion_sig(
        aggregate, hash_hex, legacy=not manifest.get("schemaVersion")
    )


def assert_bound(
    manifest: dict[str, Any],
    expected: list[Assertion],
    keys: AssertionVerificationKeys | None = None,
) -> None:
    """Assert ``manifest`` carries ``expected``, each bound to this payload.

    Checks what a reader checks, plus what no reader can: that the writer
    copied each assertion through unchanged and kept its signing key out of
    the manifest. Every assertion's claims are checked, including any the
    writer added on its own (java adds system-metadata). Signatures are only
    verified with the strict reference verifier for assertions in ``keys``;
    the rest are signed with the payload key, which the test never sees.
    """
    written = {a["id"]: a for a in manifest.get("assertions") or []}
    for want in expected:
        assert want.id in written, (
            f"assertion {want.id!r} missing from manifest; found {sorted(written)}"
        )
        raw = written[want.id]
        assert "signingKey" not in raw, (
            f"assertion {want.id!r} leaked its signing key into the manifest"
        )
        got = Assertion.model_validate(raw)
        unbound = {"binding", "signingKey"}
        assert got.model_dump(exclude=unbound) == want.model_dump(exclude=unbound), (
            f"assertion {want.id!r} was altered on write"
        )

    for id, raw in written.items():
        try:
            _check_assertion_names(raw)
            check_ijson(raw)
        except AssertionFailure as e:
            raise AssertionError(f"assertion {id!r}: {e}") from e
        key = keys.keys.get(id) if keys else None
        if key:
            if key.alg == "HS256":
                selected = VerificationKey("HS256", key.key.encode("utf-8"))
            elif key.alg == "RS256":
                public_key = serialization.load_pem_public_key(key.key.encode("ascii"))
                assert isinstance(public_key, rsa.RSAPublicKey)
                selected = VerificationKey("RS256", public_key)
            else:
                raise AssertionError(f"unsupported binding algorithm {key.alg!r}")
            segments = manifest["encryptionInformation"]["integrityInformation"][
                "segments"
            ]
            aggregate = b"".join(
                base64.b64decode(s["hash"], validate=True) for s in segments
            )
            try:
                verify_assertion_binding(
                    raw, selected, aggregate, legacy=not manifest.get("schemaVersion")
                )
            except AssertionFailure as e:
                raise AssertionError(f"assertion {id!r}: {e}") from e
            continue
        binding = Binding.model_validate(raw.get("binding"))
        jws = parse_jws(binding.signature)
        hash_hex = assertion_hash(raw)
        assert jws.claims.get("assertionHash") == hash_hex, (
            f"assertion {id!r}: assertionHash claim is not the hash of the assertion"
        )
        assert jws.claims.get("assertionSig") == assertion_sig(manifest, hash_hex), (
            f"assertion {id!r}: assertionSig claim does not bind this payload"
        )
        assert jws.header.get("alg") == "HS256", (
            f"assertion {id!r} has no key of its own, so must be HS256 over "
            f"the payload key; got {jws.header.get('alg')!r}"
        )


#### REFERENCE BINDING VERIFIER
#
# Verifies one parsed assertion against an already selected key. Embedded keys
# must match that key. The signature is checked with it; `kid`, `jku`, and
# `x5u` are never consulted.

#: Supported JWS signature algorithms; ES256 is not implemented here.
SUPPORTED_ALGORITHMS = ("RS256", "HS256")

#: JWK members that contain private or symmetric key material.
PRIVATE_JWK_MEMBERS = ("d", "p", "q", "dp", "dq", "qi", "oth")


@dataclass(frozen=True)
class VerificationKey:
    """A selected verification key: an RSA public key or an HMAC secret."""

    alg: Literal["RS256", "HS256"]
    material: rsa.RSAPublicKey | bytes


_BASE64URL = re.compile(r"[A-Za-z0-9_-]*")


def _b64url_strict(part: str) -> bytes | None:
    """Unpadded base64url, as JWS requires, or None."""
    if not _BASE64URL.fullmatch(part) or len(part) % 4 == 1:
        return None
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _jws_object(part: str, what: str) -> dict[str, Any]:
    data = _b64url_strict(part)
    if data is None:
        raise AssertionFailure("invalid-binding", f"JWS {what} is not base64url")
    try:
        obj = loads_strict(data)
    except AssertionFailure as e:
        raise AssertionFailure(
            "invalid-binding", f"JWS {what} is not JSON: {e.detail}"
        ) from None
    if not isinstance(obj, dict):
        raise AssertionFailure("invalid-binding", f"JWS {what} is not a JSON object")
    return obj


def _public_key_identity(public_key: Any) -> tuple[Any, ...]:
    if isinstance(public_key, rsa.RSAPublicKey):
        numbers = public_key.public_numbers()
        return ("RSA", numbers.n, numbers.e)
    return (
        "SPKI",
        public_key.public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ),
    )


def _jwk_uint(jwk: dict[str, Any], member: str) -> int:
    value = jwk.get(member)
    data = _b64url_strict(value) if isinstance(value, str) else None
    if not data or (len(data) > 1 and data[0] == 0):
        raise AssertionFailure(
            "invalid-embedded-key", f"jwk {member!r} is not a base64url integer"
        )
    return int.from_bytes(data, "big")


def _jwk_identity(jwk: Any) -> tuple[Any, ...]:
    if not isinstance(jwk, dict):
        raise AssertionFailure("invalid-embedded-key", "jwk is not an object")
    kty = jwk.get("kty")
    if not isinstance(kty, str):
        raise AssertionFailure("invalid-embedded-key", "jwk has no kty")
    if kty == "oct":
        raise AssertionFailure("invalid-embedded-key", "jwk is a symmetric key")
    private = [m for m in PRIVATE_JWK_MEMBERS if m in jwk]
    if private:
        raise AssertionFailure(
            "invalid-embedded-key", f"jwk has private members {private}"
        )
    try:
        if kty == "RSA":
            public_key = rsa.RSAPublicNumbers(
                e=_jwk_uint(jwk, "e"), n=_jwk_uint(jwk, "n")
            ).public_key()
            return _public_key_identity(public_key)
        if kty == "EC":
            curves = {
                "P-256": ec.SECP256R1,
                "P-384": ec.SECP384R1,
                "P-521": ec.SECP521R1,
            }
            crv = jwk.get("crv")
            if not isinstance(crv, str) or crv not in curves:
                raise ValueError("missing or unsupported EC curve")
            curve = curves[crv]()
            coordinates = []
            for member in ("x", "y"):
                value = jwk.get(member)
                data = _b64url_strict(value) if isinstance(value, str) else None
                if data is None or len(data) != (curve.key_size + 7) // 8:
                    raise ValueError(f"invalid EC coordinate {member!r}")
                coordinates.append(int.from_bytes(data, "big"))
            return _public_key_identity(
                ec.EllipticCurvePublicNumbers(
                    coordinates[0], coordinates[1], curve
                ).public_key()
            )
    except ValueError as e:
        raise AssertionFailure("invalid-embedded-key", f"invalid jwk: {e}") from None
    raise AssertionFailure("invalid-embedded-key", f"unsupported jwk kty {kty!r}")


def _x5c_identity(x5c: Any) -> tuple[Any, ...]:
    if not isinstance(x5c, list) or not x5c or not all(isinstance(c, str) for c in x5c):
        raise AssertionFailure(
            "invalid-embedded-key", "x5c is not a nonempty array of strings"
        )
    try:
        leaf = x509.load_der_x509_certificate(base64.b64decode(x5c[0], validate=True))
        for certificate in x5c[1:]:
            x509.load_der_x509_certificate(base64.b64decode(certificate, validate=True))
    except ValueError:
        raise AssertionFailure(
            "invalid-embedded-key", "x5c entry is not a base64 DER certificate"
        ) from None
    # Only the leaf's public key is compared. No chain is built or validated,
    # so this does not establish certificate validity.
    try:
        public_key = leaf.public_key()
    except (ValueError, UnsupportedAlgorithm) as e:
        raise AssertionFailure(
            "invalid-embedded-key", f"x5c leaf public key is invalid: {e}"
        ) from None
    return _public_key_identity(public_key)


def _check_embedded_keys(header: dict[str, Any], key: VerificationKey) -> None:
    present = [m for m in ("jwk", "x5c") if m in header]
    if not present:
        return
    if key.alg == "HS256":
        raise AssertionFailure(
            "invalid-embedded-key", f"{present} present with an HMAC key"
        )
    if "jwk" in header:
        embedded_identity = _jwk_identity(header["jwk"])
        if "x5c" in header and embedded_identity != _x5c_identity(header["x5c"]):
            raise AssertionFailure("invalid-embedded-key", "jwk and x5c keys differ")
    else:
        embedded_identity = _x5c_identity(header["x5c"])
    if embedded_identity != _public_key_identity(key.material):
        raise AssertionFailure(
            "signer-not-permitted", "embedded key is not the selected key"
        )


def _check_signature(
    signing_input: bytes, signature_part: str, key: VerificationKey
) -> None:
    signature = _b64url_strict(signature_part)
    valid = False
    if signature is not None:
        if isinstance(key.material, bytes):
            mac = hmac.new(key.material, signing_input, hashlib.sha256).digest()
            valid = hmac.compare_digest(mac, signature)
        else:
            try:
                key.material.verify(
                    signature, signing_input, padding.PKCS1v15(), hashes.SHA256()
                )
                valid = True
            except InvalidSignature:
                pass
    if not valid:
        raise AssertionFailure(
            "signature-invalid", f"signature does not verify under the {key.alg} key"
        )


def verify_assertion_binding(
    a: dict[str, Any], key: VerificationKey, aggregate: bytes, legacy: bool
) -> None:
    """Verify one parsed assertion's JWS signature and payload binding.

    ``key`` is the already-selected key, ``aggregate`` the decoded aggregate
    hash, and ``legacy`` selects the older hex-text assertion hash encoding.
    Raises ``AssertionFailure`` with the first failing step's reason.
    """
    binding_form(a)
    parts = a["binding"]["signature"].split(".")
    if len(parts) != 3:
        raise AssertionFailure(
            "invalid-binding", f"JWS has {len(parts)} part(s), not 3"
        )
    header = _jws_object(parts[0], "header")
    claims = _jws_object(parts[1], "payload")
    if "crit" in header:
        raise AssertionFailure("invalid-binding", "JWS has a crit header")
    alg = header.get("alg")
    if not isinstance(alg, str) or alg not in SUPPORTED_ALGORITHMS:
        raise AssertionFailure("unsupported-algorithm", f"alg {alg!r}")
    if alg != key.alg:
        raise AssertionFailure(
            "algorithm-mismatch", f"alg {alg!r} but the selected key is {key.alg}"
        )
    _check_embedded_keys(header, key)
    _check_signature(f"{parts[0]}.{parts[1]}".encode("ascii"), parts[2], key)
    hash_claim, sig_claim = claims.get("assertionHash"), claims.get("assertionSig")
    if not isinstance(hash_claim, str) or not isinstance(sig_claim, str):
        raise AssertionFailure(
            "binding-mismatch", "assertionHash or assertionSig missing or not a string"
        )
    expected = assertion_hash(a)
    if hash_claim != expected:
        raise AssertionFailure(
            "binding-mismatch", "assertionHash is not the hash of the assertion"
        )
    if sig_claim != bound_assertion_sig(aggregate, expected, legacy):
        raise AssertionFailure(
            "binding-mismatch", "assertionSig does not bind this payload"
        )
