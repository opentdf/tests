"""Constants and path discovery for SDK management."""

from __future__ import annotations

import os
import re
from pathlib import Path


def _find_sdk_dir() -> Path | None:
    """Walk up from this package directory to find xtest/sdk."""
    current = Path(__file__).resolve().parent
    while current != current.parent:
        if (current / "xtest" / "sdk").exists():
            return current / "xtest" / "sdk"
        current = current.parent
    return None


def get_sdk_dir() -> Path:
    """Return the SDK directory.

    Checks OTDF_SDK_DIR env var first, then walks up the directory tree
    to find xtest/sdk.  Raises RuntimeError if not found.
    """
    env_dir = os.environ.get("OTDF_SDK_DIR")
    if env_dir:
        return Path(env_dir)
    found = _find_sdk_dir()
    if found is None:
        pkg_dir = Path(__file__).resolve().parent
        raise RuntimeError(
            f"Could not locate xtest/sdk directory. "
            f"Started from {pkg_dir}, walked up to filesystem root. "
            f"Set OTDF_SDK_DIR env var to override."
        )
    return found


def get_sdk_dirs() -> dict[str, Path]:
    """Return per-SDK directories keyed by SDK name."""
    sdk_dir = get_sdk_dir()
    return {
        "go": sdk_dir / "go",
        "js": sdk_dir / "js",
        "java": sdk_dir / "java",
    }


# Git repository URLs
SDK_GIT_URLS: dict[str, str] = {
    "go": "https://github.com/opentdf/otdfctl.git",
    "java": "https://github.com/opentdf/java-sdk.git",
    "js": "https://github.com/opentdf/web-sdk.git",
    "platform": "https://github.com/opentdf/platform.git",
}

SDK_NPM_PACKAGES: dict[str, str] = {
    "js": "@opentdf/ctl",
}

SDK_MAVEN_COORDS: dict[str, dict[str, str]] = {
    "java": {
        "group": "io.opentdf.platform",
        "artifact": "sdk",
        "base_url": "https://repo1.maven.org/maven2/io/opentdf/platform/sdk",
    },
}

SDK_GITHUB_REPOS: dict[str, str] = {
    "java": "opentdf/java-sdk",
}

# Canonical post-migration location.
GO_MODULE_PATH_PLATFORM = "github.com/opentdf/platform/otdfctl"
# Archived pre-v0.31.0 releases; still installable via the Go module proxy.
GO_MODULE_PATH_STANDALONE = "github.com/opentdf/otdfctl"

# otdfctl moved into the platform monorepo at v0.31.0; tags below this resolve
# against the archived standalone module path for artifact installs.
OTDFCTL_PLATFORM_MIN_VERSION = (0, 31, 0)


def go_module_for_tag(tag: str) -> str:
    """Pick the Go module path for an otdfctl release tag."""
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", tag)
    if m and (int(m.group(1)), int(m.group(2)), int(m.group(3))) < OTDFCTL_PLATFORM_MIN_VERSION:
        return GO_MODULE_PATH_STANDALONE
    return GO_MODULE_PATH_PLATFORM


# Active LTS minor release lines tracked for skew testing — the latest patch on
# each minor line built into a DSP bundle currently in the support window:
#   - DSP 2.0.6 (data-security-platform release/v2.7):
#       platform service 0.11.x, otdfctl 0.27.x, web-sdk 0.4.0 (exact: sdk-v0.4.1
#       was tagged without publishing @opentdf/sdk or @opentdf/ctl to npm)
#   - DSP 2.0.7 (data-security-platform release/v2.8):
#       platform service 0.25.x, otdfctl 0.36.x, web-sdk 0.22.x, java-sdk 0.18.x
# Each entry is a minor-line selector ("X.Y.x") resolved to its newest stable
# patch tag, or an exact semver string.
LTS_VERSIONS: dict[str, tuple[str, ...]] = {
    "go": ("0.27.x", "0.36.x"),
    "java": ("0.18.x",),
    "js": ("0.4.0", "0.22.x"),
    "platform": ("0.11.x", "0.25.x"),
}

# Java SDK version -> compatible platform protocol branch
# Must stay in sync with otdf-sdk-mgr versions resolve's lookup_additional_options
JAVA_PLATFORM_BRANCH_MAP: dict[str, str] = {
    "0.7.8": "protocol/go/v0.2.29",
    "0.7.7": "protocol/go/v0.2.29",
    "0.7.6": "protocol/go/v0.2.25",
    "0.7.5": "protocol/go/v0.2.18",
    "0.7.4": "protocol/go/v0.2.18",
    "0.7.3": "protocol/go/v0.2.17",
    "0.7.2": "protocol/go/v0.2.17",
    "0.6.1": "protocol/go/v0.2.14",
    "0.6.0": "protocol/go/v0.2.14",
    "0.5.0": "protocol/go/v0.2.13",
    "0.4.0": "protocol/go/v0.2.10",
    "0.3.0": "protocol/go/v0.2.10",
    "0.2.0": "protocol/go/v0.2.10",
    "0.1.0": "protocol/go/v0.2.3",
}

# Bare repo names per SDK (used by checkout). "go" is intentionally absent —
# otdfctl source builds come from opentdf/platform via checkout_go_from_platform.
SDK_BARE_REPOS: dict[str, str] = {
    "java": "java-sdk.git",
    "js": "web-sdk.git",
}

# Tag infixes for monorepo tag resolution
SDK_TAG_INFIXES: dict[str, str] = {
    "js": "sdk",
    "platform": "service",
}


ALL_SDKS = ["go", "js", "java"]
