"""Offline checks for selecting the configured otdfctl CLI wrapper."""

import base64
from pathlib import Path
from unittest.mock import Mock

import pytest

import abac
import conftest
import tdfs
from fixtures import attributes, kas, keys
from otdfctl import OpentdfCommandLineTool

pytestmark = pytest.mark.no_audit_logs


def test_release_only_selection_uses_installed_wrapper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wrapper = tmp_path / "sdk/go/dist/v0.41.0/otdfctl.sh"
    wrapper.parent.mkdir(parents=True)
    wrapper.touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OTDFCTL_HEADS", "[]")
    monkeypatch.setenv("OTDFCTL_TAG", "v0.41.0")

    assert conftest.load_otdfctl().otdfctl == ["sdk/go/dist/v0.41.0/otdfctl.sh"]


def test_selected_wrapper_missing_fails_instead_of_using_latest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fallback = tmp_path / "sdk/go/otdfctl.sh"
    fallback.parent.mkdir(parents=True)
    fallback.touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OTDFCTL_HEADS", "[]")
    monkeypatch.setenv("OTDFCTL_TAG", "v0.41.0")

    with pytest.raises(FileNotFoundError, match="dist/v0.41.0/otdfctl.sh"):
        conftest.load_otdfctl()


@pytest.fixture
def platform_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Mock:
    monkeypatch.setattr(tdfs, "_cached_pfs", None)
    monkeypatch.setattr(tdfs, "_fetch_well_known", lambda: None)
    monkeypatch.setattr(tdfs, "_algs_from_km1_log", lambda: {"rsa:2048"})
    monkeypatch.setenv("OT_ROOT_KEY", "test-root")
    monkeypatch.setattr(keys, "PLATFORM_DIR", str(tmp_path))
    monkeypatch.setattr(kas, "PLATFORM_DIR", str(tmp_path))
    for name in ("kas-cert.pem", "kas-private.pem", "kas-ec-cert.pem"):
        (tmp_path / name).write_text(name)
    return Mock(spec=OpentdfCommandLineTool)


@pytest.mark.parametrize(
    "version", ["v0.11.7", "v0.25.6", "v0.32.0", "main", "pull-4476"]
)
def test_platform_key_setup(
    monkeypatch: pytest.MonkeyPatch, platform_cli: Mock, version: str
):
    monkeypatch.setenv("PLATFORM_VERSION", version)
    cli = platform_cli
    entry = cli.kas_registry_create_if_not_present.return_value
    imported = cli.kas_registry_import_key.return_value
    imported.key.key_id = "r1"
    imported.key.key_mode = imported.key.key_status = 1
    imported.key.public_key_ctx.pem = "kas-cert.pem"
    cli.kas_registry_keys_list.return_value = []
    keys.provision_base_key(cli)
    cli.kas_registry_import_key.assert_called_once_with(
        entry,
        private_pem="kas-private.pem",
        public_pem="kas-cert.pem",
        key_id="r1",
        legacy=False,
        wrapping_key="test-root",
        wrapping_key_id="root",
        algorithm="rsa:2048",
    )
    cli.set_base_key.assert_called_once_with(imported, entry)
    cli.kas_registry_keys_list.return_value = [imported]
    keys.provision_base_key(cli)
    assert cli.kas_registry_import_key.call_count == 1
    assert cli.set_base_key.call_count == 2

    ns = abac.Namespace(id="ns", name="example", fqn="https://example.com")
    attr = abac.Attribute(
        id="attr", name="a", namespace=ns, rule=abac.AttributeRule.ANY_OF, fqn=None
    )
    value = abac.AttributeValue(id="val", value="a")
    public_key = abac.KasPublicKey(kid="r1", pem="kas-cert.pem")
    for target in (ns, attr, value):
        attributes._map_key(cli, entry, public_key, target)
    key = cli.kas_registry_create_public_key_only.return_value
    cli.key_assign_ns.assert_called_once_with(key, ns)
    cli.key_assign_attr.assert_called_once_with(key, attr)
    cli.key_assign_value.assert_called_once_with(key, value)
    cli.assign_legacy_grant.assert_not_called()


@pytest.mark.parametrize(
    ("mode", "status", "pem"),
    [(4, 1, "kas-cert.pem"), (1, 2, "kas-cert.pem"), (1, 1, "other.pem")],
    ids=["public-key-only", "rotated", "wrong-certificate"],
)
@pytest.mark.parametrize("existing", [True, False], ids=["registered", "imported"])
def test_ineligible_r1_rejected(
    monkeypatch: pytest.MonkeyPatch,
    platform_cli: Mock,
    mode: int,
    status: int,
    pem: str,
    existing: bool,
):
    monkeypatch.setenv("PLATFORM_VERSION", "main")
    cli = platform_cli
    key = abac.KasKey(
        kas_id="kas",
        kas_uri="http://localhost:8080/kas",
        key=abac.KasKeyResponseKeyDetails(
            id="existing",
            key_id="r1",
            key_algorithm=1,
            key_mode=mode,
            key_status=status,
            public_key_ctx=abac.KasKeyResponsePublicKeyContext(pem=pem),
        ),
    )
    cli.kas_registry_keys_list.return_value = [key] if existing else []
    cli.kas_registry_import_key.return_value = key

    with pytest.raises(ValueError, match="r1 is not eligible"):
        keys.provision_base_key(cli)
    if existing:
        cli.kas_registry_import_key.assert_not_called()
    else:
        cli.kas_registry_import_key.assert_called_once()
    cli.set_base_key.assert_not_called()


def test_base_key_rejects_unexpected_import_kid(
    monkeypatch: pytest.MonkeyPatch, platform_cli: Mock
):
    monkeypatch.setenv("PLATFORM_VERSION", "main")
    platform_cli.kas_registry_keys_list.return_value = []
    details = platform_cli.kas_registry_import_key.return_value.key
    details.key_id = "other"
    details.key_mode = details.key_status = 1
    details.public_key_ctx.pem = "kas-cert.pem"

    with pytest.raises(ValueError, match="r1.*other"):
        keys.provision_base_key(platform_cli)
    platform_cli.set_base_key.assert_not_called()


@pytest.mark.parametrize("encoded_file", [False, True])
def test_base_key_reuses_matching_pem_with_trailing_newline(
    monkeypatch: pytest.MonkeyPatch,
    platform_cli: Mock,
    tmp_path: Path,
    encoded_file: bool,
):
    monkeypatch.setenv("PLATFORM_VERSION", "main")
    pem = "-----BEGIN CERTIFICATE-----\nYWJj\n-----END CERTIFICATE-----"
    encoded = base64.b64encode((pem + "\n").encode()).decode()
    (tmp_path / "kas-cert.pem").write_text(encoded if encoded_file else pem)
    key = Mock()
    key.key.key_id = "r1"
    key.key.key_mode = key.key.key_status = 1
    key.key.public_key_ctx.pem = pem if encoded_file else encoded
    platform_cli.kas_registry_keys_list.return_value = [key]

    keys.provision_base_key(platform_cli)
    platform_cli.kas_registry_import_key.assert_not_called()
    platform_cli.set_base_key.assert_called_once_with(
        key, platform_cli.kas_registry_create_if_not_present.return_value
    )


def test_pre_key_management_platform(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PLATFORM_VERSION", "v0.5.0")
    monkeypatch.setattr(tdfs, "_cached_pfs", None)
    monkeypatch.setattr(tdfs, "_fetch_well_known", lambda: None)
    cli = Mock(spec=OpentdfCommandLineTool)
    keys.provision_base_key(cli)
    assert not cli.mock_calls
    entry = abac.KasEntry(id="kas", uri="https://example.com/kas", public_key=None)
    value = abac.AttributeValue(id="val", value="a")
    attributes._map_key(cli, entry, abac.KasPublicKey(kid="r1", pem="test"), value)
    cli.assign_legacy_grant.assert_called_once_with(entry, value)
    cli.kas_registry_create_public_key_only.assert_not_called()
