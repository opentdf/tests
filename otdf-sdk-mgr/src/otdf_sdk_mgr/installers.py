"""SDK CLI installation functions."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import git.exc
from git import Git

from otdf_sdk_mgr.checkout import checkout_sdk_branch
from otdf_sdk_mgr.config import (
    GO_MODULE_PATH_PLATFORM,
    SDK_GIT_URLS,
    SDK_MAVEN_COORDS,
    SDK_NPM_PACKAGES,
    SDK_TAG_INFIXES,
    get_sdk_dir,
    get_sdk_dirs,
    go_module_for_tag,
)
from otdf_sdk_mgr.refs import git_ls_remote
from otdf_sdk_mgr.registry import fetch_json, list_go_versions, list_java_github_releases
from otdf_sdk_mgr.resolve import is_resolve_success, resolve, resolve_all, strip_tag_infix
from otdf_sdk_mgr.semver import normalize_version


class InstallError(Exception):
    """Raised when SDK installation fails."""


def install_go_release(version: str, dist_dir: Path) -> None:
    """Install a Go CLI release as an `otdfctl` binary in dist_dir.

    Runs `go install <module>@<tag>` with GOBIN set to the new dist, so the
    cli.sh and otdfctl.sh wrappers run the binary directly, as for a source
    build, rather than paying `go run`'s startup on every call, which the
    benchmark would time. The user's own installed `otdfctl` is untouched.
    Pre-v0.31.0 tags use the archived `github.com/opentdf/otdfctl` module path;
    both name the binary `otdfctl`. `.version` records `module-path@version`
    (e.g., `github.com/opentdf/platform/otdfctl@v0.31.0`); the wrappers
    `go run` that if the binary is missing.

    The dist is assembled under `.staging/`, beside `dist/`, and moved into
    place only once complete, so a failed or interrupted install leaves nothing
    the skip check in `install_release` would take for a finished one, and
    leaves any dist_dir it was replacing where it was.
    """
    go_dir = get_sdk_dir() / "go"
    # Strip tag infix (e.g., "otdfctl/v0.24.0" → "v0.24.0")
    if "/" in version:
        version = version.rsplit("/", 1)[-1]
    tag = normalize_version(version)
    module = go_module_for_tag(tag)
    # Not in dist/, where xtest lists every directory as a version, but on its
    # filesystem, so each rename below is atomic.
    staging_root = dist_dir.parent.parent / ".staging"
    try:
        staging_root.mkdir(parents=True, exist_ok=True)
        dist_dir.parent.mkdir(parents=True, exist_ok=True)
        # A leftover in .staging/ is harmless, so it shouldn't fail a finished install.
        with tempfile.TemporaryDirectory(
            prefix=f"{dist_dir.name}-", dir=staging_root, ignore_cleanup_errors=True
        ) as tmp:
            staging = Path(tmp) / dist_dir.name
            staging.mkdir()
            _go_install(module, tag, staging)
            (staging / ".version").write_text(f"{module}@{tag}\n")
            for name in ("cli.sh", "otdfctl.sh", "opentdfctl.yaml"):
                shutil.copy(go_dir / name, staging / name)
            replaced = Path(tmp) / "replaced"
            try:
                if dist_dir.exists():
                    dist_dir.rename(replaced)
                staging.rename(dist_dir)
            except BaseException:
                # Cleanup would delete it along with tmp. A dist_dir that
                # exists now is a concurrent install's, so leave that one.
                if replaced.exists() and not dist_dir.exists():
                    replaced.rename(dist_dir)
                raise
    except OSError as e:
        raise InstallError(f"Could not install {module}@{tag} to {dist_dir}: {e}") from e
    print(f"  Go release {tag} installed to {dist_dir}")


def _go_install(module: str, tag: str, gobin: Path) -> None:
    """Build module@tag into gobin. Raises InstallError unless that yields `otdfctl`."""
    print(f"  Building {module}@{tag}...")
    try:
        result = subprocess.run(
            ["go", "install", f"{module}@{tag}"],
            # go rejects a relative GOBIN, and OTDF_SDK_DIR may be relative.
            env={**os.environ, "GOBIN": str(gobin.absolute())},
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as e:
        raise InstallError(f"go install {module}@{tag} needs go on PATH: {e}") from e
    stderr = result.stderr.strip()
    if result.returncode != 0:
        msg = f"go install failed for {module}@{tag}: {stderr}"
        # go calls a tag the module doesn't have an invalid version. Build,
        # network and toolchain failures say something else.
        if module == GO_MODULE_PATH_PLATFORM and "invalid version" in stderr:
            raise InstallError(
                f"{msg}\nThe platform module path {module}@{tag} may not be published yet."
            )
        raise InstallError(msg)
    if not (gobin / "otdfctl").is_file():
        produced = ", ".join(sorted(p.name for p in gobin.iterdir())) or "nothing"
        raise InstallError(
            f"go install {module}@{tag} did not produce an otdfctl binary"
            f" (produced: {produced})" + (f": {stderr}" if stderr else "")
        )


def _go_release_without_binary(dist_dir: Path) -> bool:
    """Whether dist_dir has a `.version` but no `otdfctl`, so its wrappers `go run`.

    Go release installs left exactly this before install_go_release built a
    binary. Source builds have the binary, so they never match, whatever
    their `.version` says.
    """
    return (dist_dir / ".version").is_file() and not (dist_dir / "otdfctl").is_file()


def install_js_release(version: str, dist_dir: Path) -> None:
    """Install a JS CLI release.

    Prefers `@opentdf/ctl` from npm. web-sdk has shipped releases without it
    -- sdk 0.21.0 and 0.22.0 reached npm as `@opentdf/sdk` only (DSPX-5277) --
    so failing that, builds the CLI from the release tag against the
    `@opentdf/sdk` published to npm.

    Raises InstallError if neither works, so CI (xtest/setup-cli-tool) can
    fall back to a full source build.
    """
    # "sdk-v0.22.0", "sdk/v0.4.0" and "v0.22.0" all name npm version 0.22.0.
    v = (strip_tag_infix(version, SDK_TAG_INFIXES["js"]) or version).lstrip("v")
    if _on_npm(SDK_NPM_PACKAGES["js"], v):
        _install_js_cli_from_npm(v, dist_dir)
        return
    print(f"  {SDK_NPM_PACKAGES['js']}@{v} is not on npm; building it against @opentdf/sdk@{v}...")
    _build_js_cli_against_npm_sdk(v, dist_dir)


def _on_npm(package: str, version: str) -> bool:
    """Whether npm has `package` at `version` (or at the dist-tag `version`)."""
    url = f"https://registry.npmjs.org/{package}/{version}"
    try:
        fetch_json(url)
        return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise InstallError(f"Could not check npm for {package}@{version}: {e}") from e
    except (OSError, ValueError) as e:
        raise InstallError(f"Could not reach npm to check for {package}@{version}: {e}") from e


def _install_js_cli_from_npm(v: str, dist_dir: Path) -> None:
    js_dir = get_sdk_dir() / "js"
    package = SDK_NPM_PACKAGES["js"]
    print(f"  Installing {package}@{v} from npm...")
    installed = False
    try:
        dist_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(js_dir / "cli.sh", dist_dir / "cli.sh")
        subprocess.check_call(["npm", "install", f"{package}@{v}"], cwd=dist_dir)
        installed = True
    except (OSError, subprocess.CalledProcessError) as e:
        raise InstallError(f"Installing {package}@{v} from npm failed: {e}") from e
    finally:
        # A partial dist_dir would be skipped as "already installed" next
        # time, whether the install failed or was interrupted (Ctrl-C).
        if not installed:
            shutil.rmtree(dist_dir, ignore_errors=True)
    print(f"  JS release {v} installed to {dist_dir}")


def _js_release_tag(v: str) -> str:
    """The web-sdk git tag for sdk release `v`: `sdk-vX.Y.Z`, or `sdk/vX.Y.Z` up to 0.4.0."""
    infix = SDK_TAG_INFIXES["js"]
    candidates = [f"{infix}-v{v}", f"{infix}/v{v}"]
    try:
        raw = git_ls_remote(Git(), SDK_GIT_URLS["js"], *candidates, tags=True)
    except git.exc.GitCommandError as e:
        raise InstallError(f"Could not list web-sdk tags: {e}") from e
    found = {line.split("\t", 1)[1].removeprefix("refs/tags/") for line in raw.splitlines()}
    for tag in candidates:
        if tag in found:
            return tag
    raise InstallError(f"No web-sdk tag for sdk {v} (looked for {', '.join(candidates)})")


def _build_js_cli_against_npm_sdk(v: str, dist_dir: Path) -> None:
    """Build `cli/` from the release tag, resolving `@opentdf/sdk` from npm.

    At a release tag, `cli/package.json` points `@opentdf/sdk` at
    `../lib/opentdf-sdk-<v>.tgz`, which only a lib build produces. Swapping
    that for the published package skips the lib build and tests the sdk that
    users actually install. web-sdk's own `make cli` swaps in its tarball the
    same way: uninstall, `npm ci`, then install the replacement.

    The checkout lives in a temp dir, not under src/, so the js Makefile won't
    pick it up for a second, full build. The packed CLI is copied into
    dist_dir, so the `file:` dependency npm records stays valid.
    """
    if not _on_npm("@opentdf/sdk", v):
        raise InstallError(f"Neither {SDK_NPM_PACKAGES['js']} nor @opentdf/sdk {v} is on npm")
    tag = _js_release_tag(v)
    js_dir = get_sdk_dir() / "js"
    with tempfile.TemporaryDirectory(prefix=f"web-sdk-{v}-") as tmp:
        src_dir = Path(tmp) / "web-sdk"
        cli_dir = src_dir / "cli"
        pack_dir = Path(tmp) / "pack"
        pack_dir.mkdir()
        steps: list[tuple[list[str], Path | None]] = [
            (
                [
                    "git",
                    "clone",
                    "--quiet",
                    "--depth=1",
                    f"--branch={tag}",
                    SDK_GIT_URLS["js"],
                    str(src_dir),
                ],
                None,
            ),
            (["npm", "uninstall", "@opentdf/sdk"], cli_dir),
            (["npm", "ci"], cli_dir),
            (["npm", "install", "--save-exact", f"@opentdf/sdk@{v}"], cli_dir),
            (["npm", "pack", "--pack-destination", str(pack_dir)], cli_dir),
        ]
        for cmd, cwd in steps:
            try:
                subprocess.check_call(cmd, cwd=cwd)
            except (subprocess.CalledProcessError, FileNotFoundError) as e:
                raise InstallError(
                    f"Running {' '.join(cmd[:2])} for the {v} CLI failed: {e}"
                ) from e
        packed = list(pack_dir.glob("*.tgz"))
        if len(packed) != 1:
            raise InstallError(f"Expected one packed CLI in {pack_dir}, found {packed}")
        tgz = packed[0]
        installed = False
        try:
            dist_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy(js_dir / "cli.sh", dist_dir / "cli.sh")
            shutil.copy(tgz, dist_dir / tgz.name)
            subprocess.check_call(["npm", "install", f"./{tgz.name}"], cwd=dist_dir)
            installed = True
        except (OSError, subprocess.CalledProcessError) as e:
            raise InstallError(
                f"Built the {v} CLI but could not install it to {dist_dir}: {e}"
            ) from e
        finally:
            # A partial dist_dir would be skipped as "already installed" next
            # time, whether the install failed or was interrupted (Ctrl-C).
            if not installed:
                shutil.rmtree(dist_dir, ignore_errors=True)
    print(f"  JS release {v} built against @opentdf/sdk from npm and installed to {dist_dir}")


def install_java_release(version: str, dist_dir: Path) -> None:
    """Install a Java CLI release.

    Prefers a prebuilt cmdline.jar from GitHub Releases. Failing that, builds
    only the cmdline module of the release tag against the sdk jars published
    to Maven Central, which skips the sdk module's `buf generate` codegen (and
    its buf.build rate limits) entirely.

    Raises InstallError if neither works, so CI (xtest/setup-cli-tool) can
    fall back to a full source build.
    """
    tag = normalize_version(version)
    try:
        _download_java_github_release(tag, dist_dir)
    except InstallError as download_err:
        print(f"  {download_err}", file=sys.stderr)
        print(f"  Building the {tag} CLI against the sdk published to Maven Central...")
        try:
            _build_java_cli_against_maven_central(tag, dist_dir)
        except InstallError as build_err:
            raise InstallError(
                f"No usable GitHub cmdline.jar for {tag} ({download_err}); "
                f"Maven Central build failed ({build_err})"
            ) from build_err


def _download_java_github_release(tag: str, dist_dir: Path) -> None:
    """Download cmdline.jar from a java-sdk GitHub Release into dist_dir."""
    java_dir = get_sdk_dir() / "java"
    url = f"https://github.com/opentdf/java-sdk/releases/download/{tag}/cmdline.jar"

    # Check if artifact exists before trying to download
    try:
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=10):
            pass
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise InstallError(
                f"cmdline.jar not found for {tag}. "
                f"The release {tag} does not include a CLI artifact. "
                f"Check: https://github.com/opentdf/java-sdk/releases/tag/{tag}"
            )
        raise InstallError(f"Could not check GitHub for {tag} cmdline.jar: {e}") from e
    except OSError as e:
        print(f"  Warning: Could not verify artifact availability: {e}", file=sys.stderr)
        # Proceed with download attempt anyway

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".jar") as tmp:
            tmp_path = Path(tmp.name)
        print(f"  Downloading cmdline.jar from {url}...")
        try:
            with urllib.request.urlopen(url, timeout=60) as response, open(tmp_path, "wb") as f:
                shutil.copyfileobj(response, f)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise InstallError(
                    f"cmdline.jar not found for {tag} (race condition?). "
                    f"Check: https://github.com/opentdf/java-sdk/releases/tag/{tag}"
                )
            raise InstallError(f"Downloading {tag} cmdline.jar failed: {e}") from e
        except OSError as e:
            raise InstallError(f"Downloading {tag} cmdline.jar failed: {e}") from e

        dist_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(java_dir / "cli.sh", dist_dir / "cli.sh")
        shutil.move(str(tmp_path), str(dist_dir / "cmdline.jar"))
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        if dist_dir.exists() and not (dist_dir / "cmdline.jar").exists():
            shutil.rmtree(dist_dir, ignore_errors=True)

    print(f"  Java release {tag} installed to {dist_dir}")


# Local Maven repository for release CLI builds; see _build_java_cli_against_maven_central.
JAVA_RELEASE_MAVEN_REPO = Path.home() / ".m2" / "otdf-sdk-mgr-releases"


def _java_sdk_on_maven_central(tag: str) -> bool:
    """Whether io.opentdf.platform:sdk is published to Maven Central at `tag`."""
    v = tag.removeprefix("v")
    url = f"{SDK_MAVEN_COORDS['java']['base_url']}/{v}/sdk-{v}.pom"
    try:
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=10):
            return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise InstallError(f"Could not check Maven Central for sdk {v}: {e}") from e
    except OSError as e:
        raise InstallError(f"Could not reach Maven Central to check for sdk {v}: {e}") from e


def _build_java_cli_against_maven_central(tag: str, dist_dir: Path) -> None:
    """Build cmdline.jar from the `tag` checkout, resolving sdk* from Maven Central.

    `-pl .,cmdline` builds just the parent pom (the enforcer's reactor
    convergence rule needs it) and the CLI, so the sdk module's codegen never
    runs. The checkout lives in a temp dir, not under src/, so the java
    Makefile won't pick it up for a second, full build.

    Maven uses its own local repository: java-sdk branches carry the version
    of the last release, so a head that was `mvn install`ed into ~/.m2 would
    otherwise shadow the published sdk jars this build is meant to use.
    """
    if not _java_sdk_on_maven_central(tag):
        raise InstallError(f"io.opentdf.platform:sdk {tag} is not published to Maven Central")
    java_dir = get_sdk_dir() / "java"
    with tempfile.TemporaryDirectory(prefix=f"java-sdk-{tag}-") as tmp:
        src_dir = Path(tmp) / "java-sdk"
        cmds = [
            [
                "git",
                "clone",
                "--quiet",
                "--depth=1",
                f"--branch={tag}",
                SDK_GIT_URLS["java"],
                str(src_dir),
            ],
            [
                "mvn",
                "--batch-mode",
                "--file",
                str(src_dir / "pom.xml"),
                "--projects",
                ".,cmdline",
                f"-Dmaven.repo.local={JAVA_RELEASE_MAVEN_REPO}",
                "package",
                "-DskipTests",
                "-Dmaven.javadoc.skip=true",
            ],
        ]
        for cmd in cmds:
            try:
                subprocess.check_call(cmd)
            except (subprocess.CalledProcessError, FileNotFoundError) as e:
                raise InstallError(f"Running {cmd[0]} for the {tag} CLI failed: {e}") from e
        jar = src_dir / "cmdline" / "target" / "cmdline.jar"
        if not jar.is_file():
            raise InstallError(f"Built the {tag} CLI but {jar} is missing")
        try:
            dist_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy(java_dir / "cli.sh", dist_dir / "cli.sh")
            shutil.copy(jar, dist_dir / "cmdline.jar")
        except OSError as e:
            # A partial dist_dir would be skipped as "already installed" next time.
            shutil.rmtree(dist_dir, ignore_errors=True)
            raise InstallError(
                f"Built the {tag} CLI but could not install it to {dist_dir}: {e}"
            ) from e
    print(f"  Java release {tag} built against Maven Central and installed to {dist_dir}")


INSTALLERS = {
    "go": install_go_release,
    "js": install_js_release,
    "java": install_java_release,
}


def install_release(sdk: str, version: str, dist_name: str | None = None) -> Path:
    """Install a released version of an SDK CLI.

    An existing dist is skipped, except a go dist with no otdfctl binary,
    which is reinstalled.

    Raises InstallError if the SDK is unknown or installation fails.
    """
    if sdk not in INSTALLERS:
        raise InstallError(f"Unknown SDK '{sdk}'. Must be one of: {', '.join(INSTALLERS)}")

    sdk_dirs = get_sdk_dirs()
    name = dist_name or normalize_version(version)
    dist_dir = sdk_dirs[sdk] / "dist" / name
    if dist_dir.exists():
        if not (sdk == "go" and _go_release_without_binary(dist_dir)):
            print(f"  Dist directory already exists: {dist_dir} (skipping)")
            return dist_dir
        print(f"  {dist_dir} has no otdfctl binary (reinstalling)")

    INSTALLERS[sdk](version, dist_dir)
    return dist_dir


def latest_stable_version(sdk: str) -> str | None:
    """Find the latest stable release version for an SDK."""
    if sdk == "go":
        stable = [v for v in list_go_versions() if v.get("stable", False)]
        return stable[-1]["version"] if stable else None
    elif sdk == "js":
        # The newest sdk release tag, as `versions resolve js latest` hands CI,
        # rather than the newest @opentdf/ctl on npm: web-sdk has released
        # without publishing the CLI (DSPX-5277), and install_js_release builds
        # those from the tag.
        latest = resolve("js", "latest", SDK_TAG_INFIXES["js"])
        if not is_resolve_success(latest):
            raise InstallError(f"Could not find the latest js release: {latest}")
        return latest["tag"]
    elif sdk == "java":
        # No has_cli filter: install_java_release builds the CLI against Maven
        # Central when a release has no cmdline.jar asset (and fails, for a CI
        # source build, if the sdk isn't published there). The GitHub listing is
        # only needed for its prerelease flag.
        stable = [v for v in list_java_github_releases() if v.get("stable", False)]
        return stable[-1]["version"] if stable else None
    return None


def cmd_stable(sdks: list[str]) -> None:
    """Install the latest stable release for each SDK."""
    for sdk in sdks:
        print(f"Finding latest stable {sdk} release...")
        version = latest_stable_version(sdk)
        if version is None:
            print(f"  Warning: No stable version found for {sdk}, skipping")
            continue
        print(f"  Latest stable {sdk}: {version}")
        install_release(sdk, version)


def cmd_lts(sdks: list[str]) -> None:
    """Install all configured LTS versions for each SDK."""
    for sdk in sdks:
        results = resolve_all(sdk, "lts", SDK_TAG_INFIXES.get(sdk))
        for res in results:
            if not is_resolve_success(res):
                raise InstallError(f"Could not resolve LTS for {sdk}: {res.get('err')}")
            version = res["tag"]
            print(f"Installing LTS {sdk} {version}...")
            install_release(sdk, version)


def cmd_tip(sdks: list[str], ref: str = "main") -> None:
    """Delegate to source checkout + make for source builds at `ref`.

    `ref` defaults to `main` to preserve historical behavior. May be a branch,
    tag, SHA, `pr:N` shorthand, or raw `refs/...`. The slug derived from the
    ref is passed to `make` via `VERSIONS=<slug>` so only that checkout is
    (re)built, not every directory under `sdk/<lang>/src/`.
    """
    from otdf_sdk_mgr.checkout import checkout_go_from_platform
    from otdf_sdk_mgr.refs import dist_slug, expand_pr_shorthand

    expanded = expand_pr_shorthand(ref)
    # dist/<slug>, which make builds from src/<slug>. The checkouts below name
    # src/<slug>, and `manifest.dist_slug_for` predicts dist/<slug>, with the
    # same function, so change them together.
    slug = dist_slug(expanded)

    sdk_dirs = get_sdk_dirs()
    for sdk in sdks:
        print(f"Checking out and building {sdk} from source ({expanded})...")
        make_dir = sdk_dirs[sdk]
        env = os.environ.copy()
        env["VERSIONS"] = slug
        if sdk == "go":
            platform_dir = checkout_go_from_platform(expanded)
            env["GOWORK"] = str(platform_dir / "go.work")
        else:
            checkout_sdk_branch(sdk, expanded)
        subprocess.check_call(["make"], cwd=make_dir, env=env)
        print(f"  {sdk} built from source")


def cmd_release(specs: list[str]) -> None:
    """Install specific released versions from sdk:version specs."""
    for spec in specs:
        if ":" not in spec:
            raise InstallError(f"Invalid spec '{spec}'. Use format sdk:version (e.g., go:v0.24.0)")
        sdk, version = spec.split(":", 1)
        print(f"Installing {sdk} {version} from registry...")
        install_release(sdk, version)


def cmd_install(sdk: str, version: str, dist_name: str | None = None) -> None:
    """Install a single SDK version (used by CI action)."""
    print(f"Installing {sdk} {version}...")
    install_release(sdk, version, dist_name=dist_name)
