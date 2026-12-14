"""Unit tests for the SDK CLI command builders in ``tdfs.py``.

``SDK.encrypt_command`` / ``SDK.decrypt_command`` are the single definition of
the ``XT_WITH_*`` contract: both ``SDK.encrypt``/``SDK.decrypt`` and the
benchmark harness build their invocations through them. Pinning the argv and
env here means a change to that contract shows up as a failing assertion
rather than as a benchmark silently measuring a different operation than the
functional suite.

No platform and no real SDK -- the builders only need ``cli.sh`` to exist, so
these run against a stub tree in ``tmp_path``.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

import tdfs

pytestmark = pytest.mark.units


@pytest.fixture
def sdk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tdfs.SDK:
    """An SDK pointing at a stub ``cli.sh`` that is never executed."""
    cli = tmp_path / "sdk" / "go" / "dist" / "main" / "cli.sh"
    cli.parent.mkdir(parents=True)
    cli.write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.chdir(tmp_path)
    return tdfs.SDK("go", "main")


class TestEncryptCommand:
    def test_positional_arguments(self, sdk: tdfs.SDK):
        argv, _ = sdk.encrypt_command(Path("in.txt"), Path("out.tdf"))
        assert argv == [sdk.path, "encrypt", "in.txt", "out.tdf", "ztdf"]

    def test_mime_type_defaults_on(self, sdk: tdfs.SDK):
        _, env = sdk.encrypt_command(Path("in.txt"), Path("out.tdf"))
        assert env == {"XT_WITH_MIME_TYPE": "application/octet-stream"}

    def test_empty_mime_type_omits_the_variable(self, sdk: tdfs.SDK):
        _, env = sdk.encrypt_command(Path("in.txt"), Path("out.tdf"), mime_type="")
        assert "XT_WITH_MIME_TYPE" not in env

    def test_attributes_are_comma_joined(self, sdk: tdfs.SDK):
        _, env = sdk.encrypt_command(
            Path("in.txt"),
            Path("out.tdf"),
            attr_values=[
                "https://e.com/attr/a/value/1",
                "https://e.com/attr/b/value/2",
            ],
        )
        assert env["XT_WITH_ATTRIBUTES"] == (
            "https://e.com/attr/a/value/1,https://e.com/attr/b/value/2"
        )

    def test_empty_attribute_list_omits_the_variable(self, sdk: tdfs.SDK):
        _, env = sdk.encrypt_command(Path("in.txt"), Path("out.tdf"), attr_values=[])
        assert "XT_WITH_ATTRIBUTES" not in env

    def test_assertions(self, sdk: tdfs.SDK):
        _, env = sdk.encrypt_command(
            Path("in.txt"), Path("out.tdf"), assert_value="[{}]"
        )
        assert env["XT_WITH_ASSERTIONS"] == "[{}]"

    def test_target_mode(self, sdk: tdfs.SDK):
        _, env = sdk.encrypt_command(
            Path("in.txt"), Path("out.tdf"), target_mode="4.3.0"
        )
        assert env["XT_WITH_TARGET_MODE"] == "4.3.0"


class TestDecryptCommand:
    def test_positional_arguments(self, sdk: tdfs.SDK):
        argv, env = sdk.decrypt_command(Path("in.tdf"), Path("out.txt"))
        assert argv == [sdk.path, "decrypt", "in.tdf", "out.txt", "ztdf"]
        assert env == {}, "a plain decrypt sets no XT_WITH_* overrides"

    def test_assertion_verification_keys(self, sdk: tdfs.SDK):
        _, env = sdk.decrypt_command(
            Path("in.tdf"), Path("out.txt"), assert_keys="{keys}"
        )
        assert env["XT_WITH_ASSERTION_VERIFICATION_KEYS"] == "{keys}"

    def test_verify_assertions_is_tristate(self, sdk: tdfs.SDK):
        _, default = sdk.decrypt_command(Path("in.tdf"), Path("out.txt"))
        _, on = sdk.decrypt_command(
            Path("in.tdf"), Path("out.txt"), verify_assertions=True
        )
        _, off = sdk.decrypt_command(
            Path("in.tdf"), Path("out.txt"), verify_assertions=False
        )
        assert "XT_WITH_VERIFY_ASSERTIONS" not in default
        assert on["XT_WITH_VERIFY_ASSERTIONS"] == "true"
        assert off["XT_WITH_VERIFY_ASSERTIONS"] == "false"

    def test_session_key_algorithm(self, sdk: tdfs.SDK):
        _, env = sdk.decrypt_command(
            Path("in.tdf"), Path("out.txt"), session_key_algorithm="mlkem:768"
        )
        assert env["XT_WITH_SESSION_KEY_ALGORITHM"] == "mlkem:768"

    def test_kas_allowlist(self, sdk: tdfs.SDK):
        _, env = sdk.decrypt_command(
            Path("in.tdf"),
            Path("out.txt"),
            kasallowlist="http://localhost:8080",
            ignore_kas_allowlist=True,
        )
        assert env["XT_WITH_KAS_ALLOWLIST"] == "http://localhost:8080"
        assert env["XT_WITH_IGNORE_KAS_ALLOWLIST"] == "true"


@pytest.mark.parametrize(
    ("requested", "has_flag", "expected"),
    [
        (None, True, None),
        ("true", True, "--no-verify-assertions=false"),
        ("true", False, None),  # Older CLIs already verified by default.
        ("false", True, "--no-verify-assertions"),
    ],
)
def test_go_wrapper_assertion_verification(
    tmp_path: Path, requested: str | None, has_flag: bool, expected: str | None
):
    root = tmp_path / "xtest"
    root.mkdir()
    (root / "pyproject.toml").write_text('name = "xtest"\n')
    (root / "test.env").write_text(
        "PLATFORMURL=localhost\nCLIENTID=id\nCLIENTSECRET=secret\n"
    )
    sdk_dir = root / "sdk" / "go" / "dist" / "main"
    sdk_dir.mkdir(parents=True)
    wrapper = sdk_dir / "cli.sh"
    shutil.copy(Path(__file__).parent / "sdk" / "go" / "cli.sh", wrapper)
    binary = sdk_dir / "otdfctl"
    binary.write_text(
        '#!/bin/sh\nif [ "$1" = help ]; then\n'
        '  [ "$HAS_FLAG" = yes ] && echo --no-verify-assertions\n'
        '  exit 0\nfi\nprintf "%s\\n" "$@"\n'
    )
    binary.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("XT_WITH_")}
    env["HAS_FLAG"] = "yes" if has_flag else "no"
    if requested is not None:
        env["XT_WITH_VERIFY_ASSERTIONS"] = requested
    result = subprocess.run(
        ["bash", str(wrapper), "decrypt", "in.tdf", "out.txt", "ztdf"],
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    flags = [
        arg
        for arg in result.stdout.splitlines()
        if arg.startswith("--no-verify-assertions")
    ]
    assert flags == ([expected] if expected else [])


class TestDeterminism:
    def test_builders_are_pure(self, sdk: tdfs.SDK):
        # The benchmark builds a command once and runs it many times; a
        # builder that mutated shared state would make round N differ from
        # round 1 and show up as a phantom regression.
        args = (Path("in.txt"), Path("out.tdf"))
        kwargs = {"container": "ztdf", "attr_values": ["a"]}
        first = sdk.encrypt_command(*args, **kwargs)
        second = sdk.encrypt_command(*args, **kwargs)
        assert first == second

    def test_no_side_effects_on_the_filesystem(self, sdk: tdfs.SDK, tmp_path: Path):
        sdk.encrypt_command(Path("in.txt"), Path("out.tdf"))
        sdk.decrypt_command(Path("in.tdf"), Path("out.txt"))
        assert not (tmp_path / "out.tdf").exists()
        assert not (tmp_path / "out.txt").exists()
