"""Install subcommand group for otdf-sdk-mgr."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Annotated

import typer

from otdf_sdk_mgr.bench_prepare import (
    BenchPrepareError,
    default_manifest_path,
    prepare_benchmark,
)
from otdf_sdk_mgr.cli_scenario import install_scenario_cmd
from otdf_sdk_mgr.config import ALL_SDKS
from otdf_sdk_mgr.manifest import PreparationStatus

install_app = typer.Typer(help="Install SDK CLI artifacts from registries or source.")
install_app.command("scenario")(install_scenario_cmd)


def _split_platform(sdks: list[str]) -> tuple[bool, list[str]]:
    return ("platform" in sdks, [s for s in sdks if s != "platform"])


def _install_platform_or_exit(
    install_fn,
    version: str,
    *,
    dist_name: str | None = None,
) -> None:
    """Run a platform installer, mapping PlatformInstallError to typer.Exit(1)."""
    from otdf_sdk_mgr.platform_installer import PlatformInstallError

    try:
        if dist_name is None:
            install_fn(version)
        else:
            install_fn(version, dist_name=dist_name)
    except PlatformInstallError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@install_app.command()
def stable(
    sdks: Annotated[
        list[str] | None,
        typer.Argument(help="SDKs to install (default: all)"),
    ] = None,
) -> None:
    """Install latest stable releases for each SDK."""
    from otdf_sdk_mgr.installers import InstallError, cmd_stable
    from otdf_sdk_mgr.registry import RegistryUnreachableError

    try:
        cmd_stable(sdks or ALL_SDKS)
    except RegistryUnreachableError as e:
        typer.echo(f"Error: could not reach version registry — check network: {e}", err=True)
        raise typer.Exit(1)
    except InstallError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@install_app.command()
def lts(
    sdks: Annotated[
        list[str] | None,
        typer.Argument(help="SDKs to install (default: all)"),
    ] = None,
) -> None:
    """Install all configured LTS versions for each SDK."""
    from otdf_sdk_mgr.config import SDK_TAG_INFIXES
    from otdf_sdk_mgr.installers import InstallError, cmd_lts
    from otdf_sdk_mgr.platform_installer import install_platform_release
    from otdf_sdk_mgr.resolve import is_resolve_success, resolve_all

    want_platform, sdk_targets = _split_platform(sdks or ALL_SDKS)
    if want_platform:
        results = resolve_all("platform", "lts", SDK_TAG_INFIXES.get("platform"))
        for res in results:
            if not is_resolve_success(res):
                typer.echo(f"Error: {res.get('err')}", err=True)
                raise typer.Exit(1)
            _install_platform_or_exit(install_platform_release, res["tag"])
    if sdk_targets:
        try:
            cmd_lts(sdk_targets)
        except InstallError as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(1)


@install_app.command()
def tip(
    sdks: Annotated[
        list[str] | None,
        typer.Argument(help="SDKs to build from source (default: all)"),
    ] = None,
    ref: Annotated[
        str,
        typer.Option(
            "--ref",
            help=(
                "Git ref to build (branch, tag, SHA, `pr:N`, or `refs/...`). "
                "Default `main`. Mutable refs (branches, PR heads) are "
                "re-fetched and rebuilt on each invocation; immutable refs "
                "(tags, SHAs) reuse the existing build."
            ),
        ),
    ] = "main",
) -> None:
    """Source checkout + build at a git ref (default: main).

    Examples:
        otdf-sdk-mgr install tip                              # main, all SDKs
        otdf-sdk-mgr install tip --ref my-branch platform
        otdf-sdk-mgr install tip --ref pr:42 go
        otdf-sdk-mgr install tip --ref abc123f platform java
    """
    from otdf_sdk_mgr.installers import cmd_tip
    from otdf_sdk_mgr.platform_installer import install_platform_source

    want_platform, sdk_targets = _split_platform(sdks or ALL_SDKS)
    # Preserve historical `dist/tip/` naming when --ref is omitted; otherwise
    # let the platform installer slugify the ref.
    platform_dist_name = "tip" if ref == "main" else None
    if want_platform:
        _install_platform_or_exit(install_platform_source, ref, dist_name=platform_dist_name)
    if sdk_targets:
        try:
            cmd_tip(sdk_targets, ref=ref)
        # ValueError covers CheckoutError, and a ref that names no dist/
        # directory, such as `sdk/`.
        except (ValueError, RuntimeError, subprocess.CalledProcessError) as e:
            typer.echo(f"Error: {e}", err=True)
            # checkout._run captures git's stderr; make streams its own.
            if isinstance(e, subprocess.CalledProcessError) and e.stderr:
                typer.echo(e.stderr.rstrip(), err=True)
            raise typer.Exit(1)


@install_app.command()
def local(
    sdk: Annotated[str, typer.Argument(help="SDK to build: go, java, or js")],
    path: Annotated[
        Path,
        typer.Argument(
            help=(
                "Local git checkout to build from: the opentdf/platform repo (or its "
                "otdfctl/ directory) for go, java-sdk for java, web-sdk for js"
            ),
            show_default=False,
        ),
    ],
    rev: Annotated[
        str,
        typer.Option(
            "--rev",
            help=(
                "Commit to build: any revision the checkout resolves, such as a "
                "local branch or a jj commit id. HEAD is `@-` in a colocated jj repo."
            ),
        ),
    ] = "HEAD",
    name: Annotated[
        str | None,
        typer.Option(
            "--name",
            help=(
                "dist/ directory name, which xtest selects with --sdks <sdk>@<name>. "
                "Default `local`. Release and tip names (main, versions, SHAs) are refused."
            ),
        ),
    ] = None,
) -> None:
    """Build an SDK CLI from a commit in a local checkout, pushed or not.

    The checkout is only read: the commit is cloned under xtest/sdk/<sdk>/ and
    built there. Re-running at the same commit reuses the build.

    Examples:
        otdf-sdk-mgr install local go ../platform
        otdf-sdk-mgr install local java ~/src/java-sdk --rev my-fix --name my-fix
    """
    from otdf_sdk_mgr.installers import InstallError
    from otdf_sdk_mgr.local_install import install_local

    try:
        dist_dir = install_local(sdk, path, rev=rev, name=name)
    except InstallError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)
    typer.echo(f"  Run it in xtest with --sdks {sdk}@{dist_dir.name}")


@install_app.command()
def release(
    specs: Annotated[
        list[str],
        typer.Argument(help="Version specs as SDK:VERSION (e.g., go:v0.24.0, platform:v0.9.0)"),
    ],
) -> None:
    """Install specific released versions.

    `sdk` may be one of go/js/java or the literal `platform`. Platform is
    built from source against the `service/<version>` tag in the
    `opentdf/platform` monorepo.
    """
    from otdf_sdk_mgr.installers import InstallError, cmd_release
    from otdf_sdk_mgr.platform_installer import install_platform_release

    sdk_specs: list[str] = []
    for spec in specs:
        if ":" not in spec:
            typer.echo(f"Error: invalid spec '{spec}'. Use SDK:VERSION.", err=True)
            raise typer.Exit(1)
        sdk, version = spec.split(":", 1)
        if sdk == "platform":
            _install_platform_or_exit(install_platform_release, version)
        else:
            sdk_specs.append(spec)
    if sdk_specs:
        try:
            cmd_release(sdk_specs)
        except InstallError as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(1)


@install_app.command()
def scripts(
    branch: Annotated[
        str,
        typer.Option(help="Branch of opentdf/platform to pull scripts from"),
    ] = "main",
) -> None:
    """Refresh shared platform helper scripts under xtest/platform/scripts/."""
    from otdf_sdk_mgr.platform_installer import (
        PlatformInstallError,
        install_helper_scripts,
    )

    try:
        install_helper_scripts(branch)
    except PlatformInstallError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@install_app.command()
def artifact(
    sdk: Annotated[str, typer.Option(help="SDK to install")],
    version: Annotated[str, typer.Option(help="Version to install")],
    dist_name: Annotated[
        str | None, typer.Option("--dist-name", help="Override dist directory name")
    ] = None,
) -> None:
    """Install a single SDK version (used by CI)."""
    from otdf_sdk_mgr.installers import InstallError, cmd_install

    try:
        cmd_install(sdk, version, dist_name=dist_name)
    except InstallError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@install_app.command()
def benchmark(
    sdk: Annotated[str, typer.Argument(help="SDK to benchmark (go, java, js)")],
    refs: Annotated[
        list[str],
        typer.Argument(help="Ordered refs to compare (first is reference, rest are candidates)"),
    ],
    platform: Annotated[
        str | None,
        typer.Option("--platform", help="Platform ref to install: a version, branch, SHA or pr:N"),
    ] = None,
    otdfctl: Annotated[
        str | None,
        typer.Option("--otdfctl", help="Provisioning otdfctl ref (separate from measured arms)"),
    ] = None,
    manifest: Annotated[
        str | None,
        typer.Option(
            "--manifest",
            help="Output manifest path (default: xtest/sdk/benchmark.installed.json)",
        ),
    ] = None,
) -> None:
    """Prepare a benchmark: resolve, install, and manifest SDK builds.

    Exits 0 on success, and also when every ref names one build (neutral):
    then there is nothing to compare, and the manifest says so. Exits 1 on a
    partial or failed preparation.

    Example:
        otdf-sdk-mgr install benchmark go v0.38.0 main --otdfctl v0.38.1
    """
    try:
        # Located even with --manifest: every install lands under xtest/sdk.
        default_path = default_manifest_path()
    except RuntimeError as e:
        # What get_sdk_dir raises when it cannot locate xtest/sdk.
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1) from e
    manifest_path = Path(manifest) if manifest else default_path
    try:
        result = prepare_benchmark(
            sdk=sdk,
            requested_aliases=refs,
            platform_ref=platform,
            otdfctl_ref=otdfctl,
            manifest_path=manifest_path,
        )
    except BenchPrepareError as e:
        # The first manifest write failed. Whatever is at manifest_path is an
        # earlier run's, so naming it would misreport this one.
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1) from e
    except OSError as e:
        # Raised after the first write, so the file records this run, as
        # unfinished or aborted.
        typer.echo(f"Error: {e}", err=True)
        typer.echo(f"  Manifest: {manifest_path}", err=True)
        raise typer.Exit(1) from e

    # prepare_benchmark writes the manifest on every path, the failing ones
    # included, so it is always worth naming: it records what the run installed.
    typer.echo(f"  Manifest: {manifest_path}")

    match result.status:
        case PreparationStatus.SUCCESS:
            typer.echo(f"✓ Installed {len(result.sdk_arms)} SDK arms")
            if result.status_message:
                typer.echo(f"⚠ {result.status_message}", err=True)
        case PreparationStatus.NEUTRAL:
            # Not an error. Every requested alias named one build, so there
            # is nothing to compare -- the caller decides what that means.
            typer.echo(f"⊗ Neutral preparation: {result.status_message}")
        case PreparationStatus.PARTIAL:
            typer.echo(f"⚠ Partial installation: {result.status_message}", err=True)
            raise typer.Exit(1)
        case PreparationStatus.FAILED:
            typer.echo(f"✗ Preparation failed: {result.status_message}", err=True)
            raise typer.Exit(1)
