"""CLI entry point — thin Typer callbacks delegating to domain modules."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import stat
import uuid
from dataclasses import dataclass, field, replace
from difflib import get_close_matches
import tempfile
from pathlib import Path
from typing import Annotated, Optional

import click
import typer
from rich.markup import escape
from rich.panel import Panel
from typer.core import TyperGroup

from superclaw_ctl import __version__
from superclaw_ctl.config import (
    Config,
    Secrets,
    config_exists,
    get_config_dir,
    load_config,
    load_secrets,
    migrate_config,
    save_config,
    save_secrets,
    secrets_exists,
    validate_secrets,
)
from superclaw_ctl.display import (
    console,
    print_check_results,
    print_config,
    print_connection_info,
    print_error,
    print_gpu_info,
    print_init_plan,
    print_keys,
    print_model_detail,
    print_models_table,
    print_status_table,
    print_success,
    print_warning,
)
from superclaw_ctl.errors import ConfigError, SuperclawCtlError
from superclaw_ctl.model_space import (
    estimate_model_download as _estimate_model_download,
    model_download_status as _model_download_status,
    preflight_model_download as _preflight_model_download,
)


class SingleSuggestGroup(TyperGroup):
    """Typer group that emits at most one command suggestion per group boundary."""

    SUGGESTION_CUTOFF = 0.6

    def resolve_command(self, ctx: click.Context, args: list[str]) -> tuple[str, click.Command, list[str]]:
        cmd_name = args[0] if args and not args[0].startswith("-") else None
        cmd = self.get_command(ctx, cmd_name) if cmd_name is not None else None
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError as exc:
            if cmd is None and cmd_name is not None:
                matches = get_close_matches(cmd_name, self.list_commands(ctx), n=1, cutoff=self.SUGGESTION_CUTOFF)
                base_message = f"No such command '{cmd_name}'."
                if isinstance(exc, click.exceptions.NoSuchCommand):
                    exc.possibilities = None
                if matches:
                    exc.message = f"{base_message} Did you mean '{matches[0]}'?"
                else:
                    exc.message = base_message
            raise

app = typer.Typer(
    cls=SingleSuggestGroup,
    name="superclaw-ctl",
    help="Manage SuperClaw vLLM containers and model service.",
    no_args_is_help=True,
    rich_markup_mode="rich",
    add_completion=False,
)
models_app = typer.Typer(cls=SingleSuggestGroup, help="Model management commands.", no_args_is_help=True)
keys_app = typer.Typer(cls=SingleSuggestGroup, help="API key management.", no_args_is_help=True)
config_app = typer.Typer(cls=SingleSuggestGroup, help="Configuration management.", no_args_is_help=True)
clean_app = typer.Typer(cls=SingleSuggestGroup, help="Cleanup commands.", no_args_is_help=True)

app.add_typer(models_app, name="models")
app.add_typer(keys_app, name="keys")
app.add_typer(config_app, name="config")
app.add_typer(clean_app, name="clean")

Verbose = Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging.")]

_LOCAL_NO_PROXY_TARGETS = ("localhost", "127.0.0.1")
_RESERVED_INTERNAL_ROUTER_PORTS = (18103, 18104)


def _handle_error(exc: SuperclawCtlError) -> None:
    print_error(exc.message, hint=exc.hint or "")
    raise typer.Exit(code=exc.exit_code)


def _get_adapter(config: Config | None = None, secrets: Secrets | None = None):
    from superclaw_ctl.docker import DockerAdapter

    redact = []
    if secrets:
        redact = [secrets.vllm_api_key]
    return DockerAdapter(secrets_to_redact=redact)


def _compose_env(
    config: Config,
    secrets: Secrets,
    *,
    backend_ready_timeout_seconds: int | None = None,
    router_port: int | None = None,
) -> dict[str, str]:
    env = {
        "VLLM_API_KEY": secrets.vllm_api_key,
        "VLLM_IMAGE": config.images.vllm,
        "LOCAL_MODELS_DIR": str(Path(config.paths.models_dir).expanduser()),
        "LOCAL_LOGS_DIR": str(Path(config.paths.logs_dir).expanduser()),
        "LOCAL_CHAT_TEMPLATES_DIR": str(_chat_templates_dir(config)),
        "HTTP_PROXY": "",
        "HTTPS_PROXY": "",
        "NO_PROXY": "",
    }
    if backend_ready_timeout_seconds is not None:
        env["VLLM_BACKEND_READY_TIMEOUT_SECONDS"] = str(backend_ready_timeout_seconds)
    if router_port is not None:
        env["ROUTER_PORT"] = str(router_port)
    watchdog = config.vllm.watchdog
    env["SUPERCLAW_WATCHDOG_ENABLED"]                = "true" if watchdog.enabled else "false"
    env["SUPERCLAW_WATCHDOG_INTERVAL_S"]             = str(watchdog.interval_s)
    env["SUPERCLAW_WATCHDOG_FAILURES"]               = str(watchdog.consecutive_failures)
    env["SUPERCLAW_WATCHDOG_CANARY_EXPECTED"]        = watchdog.canary_expected
    env["SUPERCLAW_WATCHDOG_MAX_RESTARTS"]           = str(watchdog.max_restart_attempts)
    env["SUPERCLAW_WATCHDOG_RESTART_WINDOW_MINUTES"] = str(watchdog.restart_window_minutes)
    return env


def _get_compose_project(
    config: Config,
    secrets: Secrets,
    *,
    backend_ready_timeout_seconds: int | None = None,
    router_port: int | None = None,
):
    from superclaw_ctl.compose import ComposeProject

    adapter = _get_adapter(config, secrets)
    compose_files = _resolve_compose_files(config)
    http_proxy, https_proxy, no_proxy = _read_proxy_env()
    env = _compose_env(
        config,
        secrets,
        backend_ready_timeout_seconds=backend_ready_timeout_seconds,
        router_port=router_port,
    )
    env["HTTP_PROXY"] = http_proxy
    env["HTTPS_PROXY"] = https_proxy
    env["NO_PROXY"] = no_proxy
    return ComposeProject(adapter, compose_files, project_name=config.compose.project_name, env=env)


def _read_proxy_env() -> tuple[str, str, str]:
    """Resolve proxy env vars using uppercase first, then lowercase."""
    http_proxy = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy", "")
    https_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy", "")
    no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy", "")
    return http_proxy, https_proxy, no_proxy


def _missing_local_no_proxy_entries(no_proxy: str) -> list[str]:
    entries = {part.strip().lower() for part in no_proxy.split(",") if part.strip()}
    return [target for target in _LOCAL_NO_PROXY_TARGETS if target.lower() not in entries]


def _warn_if_proxy_missing_local_no_proxy() -> bool:
    """Warn if proxy is enabled but localhost bypass is missing."""
    http_proxy, https_proxy, no_proxy = _read_proxy_env()
    if not (http_proxy or https_proxy):
        return False

    missing = _missing_local_no_proxy_entries(no_proxy)
    if not missing:
        return False

    missing_csv = ",".join(missing)
    current = no_proxy or "<empty>"
    console.print(
        Panel.fit(
            "\n".join(
                [
                    "[bold yellow]Proxy configuration warning[/bold yellow]",
                    "Detected HTTP(S) proxy without a full local NO_PROXY bypass.",
                    "Local health checks can fail when localhost traffic is proxied.",
                    "",
                    f"Current NO_PROXY: {current}",
                    f"Add at least: {missing_csv}",
                    "Suggested: NO_PROXY=$NO_PROXY,localhost,127.0.0.1",
                ]
            ),
            border_style="yellow",
            title="Proxy Check",
        )
    )
    return True


def _resolve_compose_files(config: Config) -> list[Path]:
    compose_dir = Path(config.paths.compose_dir).expanduser()
    compose_files = [compose_dir / "docker-compose.vllm.yml"]
    for extra_file in config.compose.extra_files:
        extra_path = Path(extra_file).expanduser()
        if not extra_path.is_absolute():
            extra_path = compose_dir / extra_path
        compose_files.append(extra_path)
    return compose_files


def _get_host_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


_BANNER = r"""
       ▄██▄
     ▄█▓▓▓▓█▄
   ▄█▓▒▒▒▒▒▒▓█▄    │   ____                              ____ ___
  █▓▒░░░░░░░░▒▓█   │  / ___| _   _  _ __    ___  _ __   / ___|| |  __ _ __      __
   ▀█▓▒▒▒▒▒▒▓█▀    │  \___ \| | | || '_ \  / _ \| '__| | |    | | / _` |\ \ /\ / /
     ▀█▓▓▓▓█▀      │   ___) | |_| ||  _) ||  __/| |    | |___ | || (_| | \ V  V /
       ▀██▀        │  |____/ \__,_|| .__/  \___||_|     \____||_| \__,_|  \_/\_/
                                   |_|
"""


# ─── init ───────────────────────────────────────────────────────────────────

_DEFAULT_MODELS_DIR = "~/.models"
# Approximate on-disk size of the vLLM Docker image when not yet pulled locally.
_VLLM_IMAGE_SIZE_BYTES_APPROX = 15 * 1024 ** 3  # ~15 GB for llm-scaler-vllm


_AMBIGUOUS_MODELS_DIR_VALUES = {"y", "yes", "n", "no"}


def _validate_writable_directory(path: Path) -> str | None:
    """Return an error message if path cannot be used as a writable directory, else None.

    Checks that any existing target is a directory, the nearest existing
    ancestor is writable/searchable by the current user, and a probe file can
    actually be created in that directory.
    """
    if path.exists() and not path.is_dir():
        return f"Directory exists but is not a directory: {path}"

    # Reject paths where any existing intermediate component is a non-directory,
    # e.g. /file/models where /file is an existing file.
    parent = path.parent
    while parent != parent.parent:
        if parent.exists() and not parent.is_dir():
            return f"Path has a non-directory parent: {parent}"
        parent = parent.parent

    anchor = path
    while not anchor.exists() or not anchor.is_dir():
        parent = anchor.parent
        if parent == anchor:
            return f"Cannot find a valid filesystem for: {path}"
        anchor = parent

    if not os.access(anchor, os.W_OK | os.X_OK):
        return f"Directory is not writable/traversable: {anchor}"

    probe_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=anchor, prefix=".superclaw-ctl-", delete=False) as probe:
            probe_path = Path(probe.name)
    except OSError as exc:
        resolved = anchor.resolve(strict=False)
        if resolved != anchor:
            return f"Directory is not writable/traversable: {anchor} -> {resolved} ({exc})"
        return f"Directory is not writable/traversable: {anchor} ({exc})"
    finally:
        if probe_path is not None:
            probe_path.unlink(missing_ok=True)

    return None


def _validate_models_dir(models_dir: str) -> str | None:
    """Return an error message if models_dir cannot be used as a models directory, else None."""
    stripped = models_dir.strip()
    if not stripped:
        return "Models directory path cannot be empty."

    # Reject common typo / confirmation of 'y' or 'n'
    if stripped.lower() in _AMBIGUOUS_MODELS_DIR_VALUES:
        return f"'{stripped}' looks like a typo, not a real path."

    return _validate_writable_directory(Path(stripped).expanduser())


def _old_model_cleanup_blocker(config: Config, old_directories: list[Path]) -> str | None:
    """Refuse cleanup when rendered Compose config or containers may use the old model."""
    try:
        secrets = load_secrets() if secrets_exists() else Secrets()
        project = _get_compose_project(config, secrets)
        rendered_config = project.render_config()
    except SuperclawCtlError as exc:
        return (
            "The old model will be kept to avoid disrupting your deployment; "
            f"its usage could not be verified ({exc.message})"
        )
    except (OSError, UnicodeError) as exc:
        return (
            "The old model will be kept to avoid disrupting your deployment; "
            f"its usage could not be verified ({exc})"
        )

    for directory in old_directories:
        if directory.name in rendered_config:
            return f"Rendered Compose config still references {directory.name}"

    try:
        running_containers = project.ps()
    except SuperclawCtlError as exc:
        return f"Could not verify container state ({exc.message})"
    except OSError as exc:
        return f"Could not verify container state ({exc})"
    if running_containers:
        return "Containers are running; stop them with `superclaw-ctl down` before removing the old model"
    return None


def _image_is_present(adapter, image: str) -> bool:
    """Return True if the Docker image is already available locally."""
    try:
        result = adapter.run(["docker", "image", "inspect", image])
        return getattr(result, "returncode", 1) == 0
    except Exception:
        return False


def _docker_data_root(adapter) -> Path | None:
    """Return Docker's data-root path when discoverable, else None."""
    try:
        result = adapter.run(["docker", "info", "--format", "{{.DockerRootDir}}"])
        root = str(getattr(result, "stdout", "")).strip()
        if not root:
            return None
        return Path(root).expanduser()
    except Exception:
        return None


def _expected_router_models() -> tuple[str, ...]:
    """Return expected router model IDs from the active vLLM registry models."""
    from superclaw_ctl.registry import load_registry

    registry = load_registry()
    expected: list[str] = []
    for model in registry.get_active_models():
        served = model.vllm_args.get("served_model_name")
        if isinstance(served, str) and served.strip():
            expected.append(served.strip())
            continue
        if model.local_dir_name.strip():
            expected.append(model.local_dir_name.strip())
            continue
        if model.id.strip():
            expected.append(model.id.strip())

    if expected:
        return tuple(dict.fromkeys(expected))
    return ("Qwen3.8-Flash-Next", "KaLM-embedding-v2.5")


@app.command()
def init(
    models_dir: Annotated[Optional[str], typer.Option("--models-dir", help="Path to models directory (default: ~/.models).")] = None,
    skip_models: Annotated[bool, typer.Option("--skip-models", help="Skip model download (offline use).")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip confirmation prompts (non-interactive / CI mode).")] = False,
    verbose: Verbose = False,
) -> None:
    """Initialize superclaw-ctl: check environment, generate keys, download models, save config."""
    from superclaw_ctl.checks import CheckResult, check_compose, check_disk_space, check_docker, check_gpu_minimum_requirements
    from superclaw_ctl.gpu import check_gpu_access, detect_gpus_with_diagnostics
    from superclaw_ctl.registry import load_registry
    from superclaw_ctl.secrets import generate_key

    adapter = _get_adapter()
    console.print(_BANNER, markup=False, highlight=False)

    # ── Resolve models directory ──────────────────────────────────────────────
    # If --models-dir was not provided, either prompt the user or use the default.
    if models_dir is None:
        if yes:
            models_dir = _DEFAULT_MODELS_DIR
            error = _validate_models_dir(models_dir)
            if error:
                print_error(error, hint="Set a writable path with --models-dir.")
                raise typer.Exit(1)
        else:
            while True:
                # Strip to remove any leading / trailing whitespaces
                models_dir = typer.prompt(
                    "Where should models be stored? Press enter to use default",
                    default=_DEFAULT_MODELS_DIR,
                ).strip()
                error = _validate_models_dir(models_dir)
                if error is None:
                    break
                print_error(error, hint="Enter a path on a writable filesystem.")

    # When --models-dir is provided explicitly, validate once and abort on failure.
    else:
        models_dir = models_dir.strip()
        error = _validate_models_dir(models_dir)
        if error:
            print_error(error, hint="Provide a path on a writable filesystem.")
            raise typer.Exit(1)

    # ── Pre-flight confirmation screen ───────────────────────────────────────
    registry = load_registry()
    active_models = registry.get_active_models()
    config_default = Config()
    vllm_image = config_default.images.vllm
    images_to_pull = [vllm_image]
    models_path = Path(models_dir).expanduser()

    for entry in active_models:
        local_dir = models_path / entry.local_dir_name
        error = _validate_writable_directory(local_dir)
        if error:
            print_error(f"Model directory is not writable: {local_dir}", hint=error)
            raise typer.Exit(1)

    # Determine per-model download status and which models actually need downloading.
    if not skip_models:
        _status_map = {m.id: _model_download_status(m, models_path) for m in active_models}
        model_statuses = {mid: s for mid, (s, _) in _status_map.items()}
        model_bytes = {mid: b for mid, (_, b) in _status_map.items()}
        models_to_download = [m for m in active_models if model_statuses[m.id] != "present"]
    else:
        model_statuses = {m.id: "skipped" for m in active_models}
        model_bytes = {m.id: 0 for m in active_models}
        models_to_download = []

    # Check whether the Docker image is already pulled locally.
    image_present = _image_is_present(adapter, vllm_image)

    # Disk checks should target the filesystem that will store each artifact:
    # model files -> models path volume, Docker image layers -> Docker data-root volume.
    model_bytes_to_download = sum(model_bytes[m.id] for m in models_to_download)
    checks: list[tuple[str, CheckResult]] = []
    if model_bytes_to_download > 0:
        checks.append(("models", check_disk_space(models_path, model_bytes_to_download)))
    if not image_present:
        docker_root = _docker_data_root(adapter)
        if docker_root is not None:
            checks.append(("docker image", check_disk_space(docker_root, _VLLM_IMAGE_SIZE_BYTES_APPROX)))
        else:
            checks.append(
                (
                    "docker image",
                    CheckResult(
                        "docker_data_root",
                        "warn",
                        "Could not determine Docker data-root path; image disk pre-check skipped.",
                        f"Ensure Docker storage has at least ~{_VLLM_IMAGE_SIZE_BYTES_APPROX // (1024 ** 3)} GB free.",
                    ),
                )
            )

    if checks:
        status_rank = {"pass": 0, "warn": 1, "fail": 2}
        worst = max((status_rank.get(c.status, 1) for _, c in checks), default=0)
        merged_status = {0: "pass", 1: "warn", 2: "fail"}[worst]
        merged_message = " | ".join(f"{label}: {c.message}" for label, c in checks)
        merged_hint = " | ".join(c.hint for _, c in checks if c.hint)
        disk_check = CheckResult("disk_space", merged_status, merged_message, merged_hint)
    else:
        disk_check = None  # Nothing to download — skip disk check entirely

    print_init_plan(
        models_dir=str(models_path.resolve()),
        models=active_models,
        disk_check=disk_check,
        images=images_to_pull,
        image_size_bytes_approx=_VLLM_IMAGE_SIZE_BYTES_APPROX,
        config_dir=str(get_config_dir()),
        models_dir_will_be_created=not models_path.exists(),
        model_statuses=model_statuses,
        model_bytes=model_bytes,
        image_present=image_present,
        skip_models=skip_models,
    )

    if disk_check is not None and disk_check.status == "fail":
        print_error(disk_check.message, hint=disk_check.hint)
        raise typer.Exit(1)

    if not yes:
        confirmed = typer.confirm("Proceed with initialization?", default=False)
        if not confirmed:
            console.print("[dim]Initialization cancelled.[/dim]")
            raise typer.Exit(0)

    # ── Check prerequisites ───────────────────────────────────────────────────
    console.print("\n[bold]Checking prerequisites...[/bold]")
    docker_check = check_docker(adapter)
    compose_check = check_compose(adapter)
    print_check_results([docker_check, compose_check])

    if docker_check.status == "fail":
        print_error(docker_check.message, hint=docker_check.hint)
        raise typer.Exit(1)
    if compose_check.status == "fail":
        print_error(compose_check.message, hint=compose_check.hint)
        raise typer.Exit(1)

    # GPU detection + minimum requirement check (hard fail before any network I/O)
    console.print("\n[bold]Detecting GPUs...[/bold]")
    gpus, detection_warnings = detect_gpus_with_diagnostics()
    warnings = [*detection_warnings, *check_gpu_access()]
    if gpus:
        print_gpu_info([{"name": g.name, "driver": g.driver_version, "status": f"{g.tiles} tiles"} for g in gpus])
    else:
        print_warning("No GPUs detected. vLLM may not work without GPU access.")
    for w in warnings:
        print_warning(w)

    gpu_min_check = check_gpu_minimum_requirements(gpus)
    print_check_results([gpu_min_check])
    if gpu_min_check.status == "fail":
        print_error(gpu_min_check.message, hint=gpu_min_check.hint)
        raise typer.Exit(1)

    # Pull image
    console.print(f"\n[bold]Pulling vLLM image...[/bold]")
    config = Config()
    try:
        adapter.passthrough(["pull", config.images.vllm])
    except SuperclawCtlError as exc:
        print_warning(f"Image pull failed: {exc.message}")
        print_warning("You can retry later with `superclaw-ctl pull`.")

    # Download models
    if not skip_models:
        console.print("\n[bold]Downloading models...[/bold]")
        from superclaw_ctl.download import download_model

        models_path = Path(models_dir).expanduser()
        models_path.mkdir(parents=True, exist_ok=True)

        for entry in active_models:
            result = download_model(
                entry,
                models_path,
                on_progress=lambda msg: console.print(f"  [dim]{msg}[/dim]"),
            )
            if result.error:
                if result.already_present:
                    print_warning(f"Model verification warning ({entry.name}): {result.error}")
                    print_warning(
                        "Local files are present but remote verification failed. "
                        "Check connectivity/proxy settings and re-run init later."
                    )
                else:
                    print_warning(f"Model download failed ({entry.name}): {result.error}")
                    print_warning("You can retry later or download manually.")
            elif result.already_present:
                print_success(f"{entry.name}: verified ✓")
            else:
                print_success(f"{entry.name}: downloaded to {result.local_dir}")
    else:
        console.print("\n[dim]Skipping model download (--skip-models).[/dim]")

    # Generate keys
    console.print("\n[bold]Generating API keys...[/bold]")
    secrets = Secrets(
        vllm_api_key=generate_key(),
    )
    console.print("[green]Keys generated.[/green] They will be shown once below:")
    print_keys(secrets, reveal=True)

    # Build config and extract bundled compose templates
    config = Config(
        paths=config.paths.model_copy(update={"models_dir": models_dir}),
    )
    _extract_templates(config)
    _touch_log_files(config)

    # Save
    save_config(config)
    save_secrets(secrets)
    print_success(f"Config saved to {get_config_dir()}")

    # Run doctor
    console.print("\n[bold]Running diagnostics...[/bold]")
    _run_doctor_checks(config, secrets, verbose)

    # Next steps (superclaw-ctl up)
    print_success("[bold green]Initialization complete![/bold green]")
    console.print(Panel.fit("\n".join([
        "Run [cyan]superclaw-ctl up[/cyan] to start containers and services.",
        "Run [cyan]superclaw-ctl --help[/cyan] for more commands and options.",
    ]), title="Next Steps", border_style="green"))


def _extract_templates(config: Config) -> None:
    """Copy bundled compose templates to compose_dir."""
    import importlib.resources

    compose_dir = Path(config.paths.compose_dir).expanduser()
    compose_dir.mkdir(parents=True, exist_ok=True)

    templates_pkg = importlib.resources.files("superclaw_ctl.templates")
    for template_name in ["docker-compose.vllm.yml"]:
        resource = templates_pkg.joinpath(template_name)
        content = resource.read_bytes()
        (compose_dir / template_name).write_bytes(content)
        config.compose.template_version = __version__
        config.compose.template_sha256 = hashlib.sha256(content).hexdigest()
    _write_chat_templates(config)
    print_success(f"Compose templates written to {compose_dir}")


# Chat templates mounted read-only into the container at /llm/chat_templates.
# They are managed files: init/upgrade always overwrite them with the bundled copy.
_CHAT_TEMPLATE_FILES = ["qwen38-merged-system.jinja"]


def _chat_templates_dir(config: Config) -> Path:
    return Path(config.paths.compose_dir).expanduser().resolve() / "chat_templates"


def _write_bytes_atomic(target: Path, content: bytes, *, mode: int | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
    try:
        temp_path.write_bytes(content)
        if mode is not None and os.name != "nt":
            os.chmod(temp_path, mode)
        os.replace(temp_path, target)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)


def _write_chat_templates(config: Config, *, only_missing: bool = False) -> None:
    """Copy bundled chat templates to <compose_dir>/chat_templates."""
    import importlib.resources

    target_dir = _chat_templates_dir(config)
    target_dir.mkdir(parents=True, exist_ok=True)
    templates_pkg = importlib.resources.files("superclaw_ctl.templates")
    for name in _CHAT_TEMPLATE_FILES:
        target = target_dir / name
        if only_missing and target.exists():
            continue
        mode = stat.S_IMODE(target.stat().st_mode) if target.exists() and os.name != "nt" else None
        _write_bytes_atomic(target, templates_pkg.joinpath(name).read_bytes(), mode=mode)


# Log files written by the bundled compose template (docker-compose.vllm.yml)
_COMPOSE_LOG_FILES = ["init.log", "vllm-embed.log", "vllm-chat.log", "router.log"]
_WATCHDOG_STATE_FILE = ".watchdog_state"

def _touch_log_files(config: Config) -> None:
    """Pre-create log files owned by the current user inside logs_dir."""
    logs_dir = Path(config.paths.logs_dir).expanduser()
    logs_dir.mkdir(parents=True, exist_ok=True)
    for name in _COMPOSE_LOG_FILES:
        (logs_dir / name).touch()
    # Pre-create the watchdog state file as the host user so Docker doesn't create
    # it as root on first write, which would leave a root-owned artifact under
    # logs_dir that the host user can't delete. Don't overwrite on re-init so
    # restart history is preserved across init runs.
    state_file = logs_dir / _WATCHDOG_STATE_FILE
    if not state_file.exists():
        state_file.write_text('{"attempts": 0}', encoding="utf-8")


# ─── up ─────────────────────────────────────────────────────────────────────

@app.command()
def up(
    router_port: Annotated[int, typer.Option(help="Router port exposed inside the vLLM container.")] = 8080,
    timeout: Annotated[int, typer.Option(help="Startup/readiness timeout in seconds for CLI probes and in-container backend waits (default 1800).")] = 1800,
    verbose: Verbose = False,
) -> None:
    """Start vLLM container (with vllm-router), then wait for health."""
    try:
        config = load_config()
        secrets = load_secrets()
    except SuperclawCtlError as exc:
        _handle_error(exc)
        return

    proxy_bypass_warning = _warn_if_proxy_missing_local_no_proxy()

    # The compose template bind-mounts <compose_dir>/chat_templates; restore any
    # missing bundled file so Docker doesn't create an empty directory instead.
    try:
        _write_chat_templates(config, only_missing=True)
    except OSError as exc:
        print_error(
            f"Failed to write bundled chat templates: {exc}",
            hint=f"Check permissions on {_chat_templates_dir(config)}.",
        )
        raise typer.Exit(1)

    try:
        from superclaw_ctl.registry import load_registry

        _warn_model_path_staleness(config, load_registry().get_active_models())
    except Exception:
        pass  # non-fatal: this is an informational pre-flight check only

    project = _get_compose_project(
        config,
        secrets,
        backend_ready_timeout_seconds=timeout,
        router_port=router_port,
    )
    services = ["vllm"]

    if router_port in _RESERVED_INTERNAL_ROUTER_PORTS:
        print_error(
            f"Router port {router_port} is reserved by internal vLLM backends.",
            hint="Choose a different --router-port (for example 8080 or 9090).",
        )
        raise typer.Exit(1)

    rendered = project.render_config()
    # Compare against the expanded path: _compose_env injects the expanded
    # LOCAL_MODELS_DIR, so a `~`-prefixed config value would never match the
    # rendered compose otherwise.
    configured_models_dir = str(Path(config.paths.models_dir).expanduser())
    if configured_models_dir not in rendered:
        print_error(
            "Compose config did not include the configured models directory.",
            hint=(
                f"Configured path: {configured_models_dir}\n"
                "Run `superclaw-ctl config show` and ensure paths.models_dir is correct for your host."
            ),
        )
        raise typer.Exit(1)
    if verbose:
        console.print(f"[dim]Using models directory from config: {configured_models_dir}[/dim]")

    # Pre-flight: ensure the router port is free before starting containers.
    # If the stack is already running, docker-proxy will hold the port and we
    # should allow the rerun rather than flagging our own container as a conflict.
    from superclaw_ctl.checks import check_ports_free
    try:
        existing_containers = project.ps()
    except SuperclawCtlError as exc:
        _handle_error(exc)
        return
    if not existing_containers:
        port_check = check_ports_free([router_port])
        if port_check.status == "fail":
            print_error(port_check.message, hint=port_check.hint)
            raise typer.Exit(1)

    console.print("[bold]Starting containers...[/bold]")
    # Reset watchdog state so the restart budget starts fresh on an intentional `up`.
    # Warn if we're recovering from a max-restarts situation so the operator is aware.
    _reset_watchdog_state(config)
    try:
        # compose.up() streams output and blocks until depends_on: service_healthy
        # is satisfied (which can take ~5 min for vLLM to load its model).
        project.up(services=services)
    except SuperclawCtlError as exc:
        _handle_error(exc)
        return

    # Wait for router readiness (router broadcast both models)
    from superclaw_ctl.health import wait_for_router_models

    console.print("[bold]Waiting for model router to become healthy...[/bold]")

    router_status = wait_for_router_models(
        f"http://127.0.0.1:{router_port}/v1/models",
        expected_models=_expected_router_models(),
        headers={"Authorization": f"Bearer {secrets.vllm_api_key}"},
        timeout=timeout,
        on_retry=lambda attempt, elapsed: console.print(f"[dim]  Router: attempt {attempt} ({elapsed:.0f}s elapsed)...[/dim]") if verbose else None,
    )
    if router_status.healthy:
        print_success(f"vLLM router healthy ({router_status.latency_ms:.0f}ms)")
    else:
        if proxy_bypass_warning:
            print_warning(
                "Proxy settings may be blocking local health probes. "
                "Ensure NO_PROXY includes localhost and 127.0.0.1."
            )
        print_error(
            f"vLLM router not ready: {router_status.error}",
            hint=f"Check `superclaw-ctl logs` and verify --router-port {router_port}.",
        )
        raise typer.Exit(1)

    # Print connection info
    host_ip = _get_host_ip()
    ports = {"vLLM Model Router": router_port}
    print_connection_info(host_ip, ports, secrets.vllm_api_key)
    if router_port != 8080:
        print_warning(f"Use --router-port {router_port} when running `superclaw-ctl status`.")


# ─── upgrade ────────────────────────────────────────────────────────────────
#
# Bring an existing install's model directory layout and bundled compose
# file(s) up to date, without rotating VLLM_API_KEY or touching secrets.toml.
# (`init` is not a safe upgrade path: it always generates a new API key.)


def _apply_known_legacy_path_migrations(text: str, active_models: list) -> str:
    """Rewrite any legacy `/llm/models/<dir>` path in `text` to its canonical
    name, per the registry's `legacy_local_dir_name` -> `local_dir_name` map.

    Used to prove a modified compose file's only difference from the bundled
    template is a known legacy model path, so it's safe to auto-replace -
    without maintaining a hash whitelist that a maintainer must remember to
    update on every template change.
    """
    migrated = text
    for entry in active_models:
        legacy_name = str(getattr(entry, "legacy_local_dir_name", "")).strip()
        canonical_name = str(getattr(entry, "local_dir_name", "")).strip()
        if not legacy_name or legacy_name == canonical_name:
            continue
        migrated = migrated.replace(f"/llm/models/{legacy_name}", f"/llm/models/{canonical_name}")
    return migrated


@dataclass(slots=True)
class _ModelDirMigrationPlan:
    """Planned legacy->canonical model directory renames (no filesystem mutation)."""

    renames: list[tuple[object, Path, Path]] = field(default_factory=list)
    # entries whose legacy dir name is shared by >1 active model.
    conflicts: list[tuple[str, list[object]]] = field(default_factory=list)
    # entries where both the legacy and canonical dirs already exist.
    skipped_both_exist: list[tuple[object, Path, Path]] = field(default_factory=list)


def _plan_model_dir_migration(models_path: Path, selected_models: list) -> _ModelDirMigrationPlan:
    """Compute the legacy->canonical model directory rename plan.

    Read-only planning; shared by `models migrate-layout` and `upgrade`.
    """
    candidates: list[tuple[object, str, str]] = []
    legacy_name_to_entries: dict[str, list[object]] = {}
    for entry in selected_models:
        legacy_name = str(getattr(entry, "legacy_local_dir_name", "")).strip()
        canonical_name = str(getattr(entry, "local_dir_name", "")).strip()
        if not legacy_name or not canonical_name or legacy_name == canonical_name:
            continue
        candidates.append((entry, legacy_name, canonical_name))
        legacy_name_to_entries.setdefault(legacy_name, []).append(entry)

    conflicts = [
        (legacy_name, entries)
        for legacy_name, entries in legacy_name_to_entries.items()
        if len(entries) > 1 and (models_path / legacy_name).is_dir()
    ]
    if conflicts:
        return _ModelDirMigrationPlan(conflicts=conflicts)

    renames: list[tuple[object, Path, Path]] = []
    skipped_both_exist: list[tuple[object, Path, Path]] = []
    for entry, legacy_name, canonical_name in candidates:
        legacy_path = models_path / legacy_name
        canonical_path = models_path / canonical_name
        if not legacy_path.is_dir():
            continue
        if canonical_path.exists():
            skipped_both_exist.append((entry, legacy_path, canonical_path))
            continue
        renames.append((entry, legacy_path, canonical_path))

    return _ModelDirMigrationPlan(renames=renames, skipped_both_exist=skipped_both_exist)


def _rename_model_dirs(
    renames: list[tuple[object, Path, Path]],
) -> tuple[list[tuple[object, Path, Path]], list[tuple[object, Path, Path, Exception]]]:
    """Apply a validated rename plan. Returns (succeeded, failed)."""
    succeeded: list[tuple[object, Path, Path]] = []
    failed: list[tuple[object, Path, Path, Exception]] = []
    for entry, legacy_path, canonical_path in renames:
        try:
            legacy_path.rename(canonical_path)
        except OSError as exc:
            failed.append((entry, legacy_path, canonical_path, exc))
            continue
        succeeded.append((entry, legacy_path, canonical_path))
    return succeeded, failed


def _rollback_model_dir_renames(succeeded: list[tuple[object, Path, Path]]) -> list[tuple[object, Path, Path, Exception]]:
    """Best-effort revert of successful renames (canonical -> legacy), in reverse order.

    Returns the entries that failed to roll back, so the caller can report
    an accurate outcome instead of assuming a full rollback succeeded.
    """
    rollback_failed: list[tuple[object, Path, Path, Exception]] = []
    for entry, legacy_path, canonical_path in reversed(succeeded):
        try:
            canonical_path.rename(legacy_path)
        except OSError as exc:
            rollback_failed.append((entry, legacy_path, canonical_path, exc))
    return rollback_failed


@dataclass(slots=True)
class _TemplateRefreshDecision:
    template_name: str
    target_path: Path
    bundled_content: bytes
    # "no_op" (already current) | "create_new" (no file yet) |
    # "safe_replace" (recognized bundled version or legacy model paths) |
    # "needs_force" (unrecognized/modified)
    action: str


_V10_TEMPLATE_SHA256 = frozenset({
    "15ac6a7056a22cf430a52cdd82180f6008fa1793e2e1c8b255518e6bea086b8a",
    "117e9aa564d5ac2f92925d1ae2ffeb990f81fccbc541310fa6c2ecb7b203186d",
    "3103bf80eb1aaade285bd1df0591a900ca004f3fdb7db5df8a1c77b12b1fed3d",
})
# Previous default images; `upgrade` moves these to the current default.
_LEGACY_VLLM_IMAGES = (
    "intel/llm-scaler-vllm:0.14.0-b8.3",
    "intel/llm-scaler-vllm:0.26.0-b2",
)
_CURRENT_VLLM_IMAGE = Config().images.vllm


def _release_version_tuple(version: str) -> tuple[int, int, int] | None:
    parts = version.split(".")
    if len(parts) != 3 or any(not part.isdecimal() for part in parts):
        return None
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def _reject_newer_install(config: Config) -> None:
    current_version = _release_version_tuple(__version__)
    if current_version is None:
        raise ConfigError(f"Unsupported CLI release version: {__version__}")

    recorded_versions = (
        ("config", config.config_version),
        ("Compose template", config.compose.template_version),
    )
    for label, version in recorded_versions:
        if isinstance(version, int) or not version:
            continue
        installed_version = _release_version_tuple(version)
        if installed_version is None:
            raise ConfigError(
                f"Cannot safely compare the recorded {label} version: {version}.",
                hint="Run `superclaw-ctl upgrade` with a compatible release or review config.toml manually.",
            )
        if installed_version > current_version:
            raise ConfigError(
                f"This installation was last upgraded by newer superclaw-ctl {version}.",
                hint=f"Use superclaw-ctl {version} or newer to upgrade this installation.",
            )


def _plan_template_refresh(config: Config, active_models: list) -> list[_TemplateRefreshDecision]:
    """Decide, for each bundled compose template, whether it's safe to auto-replace.

    Recognize shipped v1.0 snapshots or a template that matches the current
    bundle after known legacy path, image, and flag migrations.
    """
    import importlib.resources

    compose_dir = Path(config.paths.compose_dir).expanduser()
    templates_pkg = importlib.resources.files("superclaw_ctl.templates")
    decisions: list[_TemplateRefreshDecision] = []
    for template_name in ["docker-compose.vllm.yml"]:
        bundled_content = templates_pkg.joinpath(template_name).read_bytes()
        target_path = compose_dir / template_name
        if not target_path.exists():
            decisions.append(_TemplateRefreshDecision(template_name, target_path, bundled_content, "create_new"))
            continue

        existing_content = target_path.read_bytes()
        if existing_content == bundled_content:
            decisions.append(_TemplateRefreshDecision(template_name, target_path, bundled_content, "no_op"))
            continue

        if config.compose.template_sha256:
            action = (
                "safe_replace"
                if hashlib.sha256(existing_content).hexdigest() == config.compose.template_sha256
                else "needs_force"
            )
            decisions.append(_TemplateRefreshDecision(template_name, target_path, bundled_content, action))
            continue

        try:
            existing_text = existing_content.decode("utf-8")
            bundled_text = bundled_content.decode("utf-8")
        except UnicodeDecodeError:
            action = "needs_force"
        else:
            migrated_paths = _apply_known_legacy_path_migrations(existing_text, active_models)
            known_v10 = any(
                hashlib.sha256(content).hexdigest() in _V10_TEMPLATE_SHA256
                for content in (existing_content, migrated_paths.encode("utf-8"))
            )
            migrated_text = migrated_paths
            for legacy_image in _LEGACY_VLLM_IMAGES:
                migrated_text = migrated_text.replace(legacy_image, _CURRENT_VLLM_IMAGE)
            migrated_text = migrated_text.replace(
                "--trust-remote-code --disable-log-requests \\\n", "--trust-remote-code \\\n"
            ).replace("            --disable-log-requests \\\n", "")
            action = (
                "safe_replace"
                if known_v10 or migrated_text.replace("\r\n", "\n") == bundled_text.replace("\r\n", "\n")
                else "needs_force"
            )
        decisions.append(_TemplateRefreshDecision(template_name, target_path, bundled_content, action))
    return decisions


def _write_template_atomic(decision: _TemplateRefreshDecision) -> None:
    """Write the bundled template to disk atomically, backing up any existing file.

    Caller is responsible for checking `decision.action` is not `needs_force`
    without `--force` before calling. No-op for `no_op`.
    """
    if decision.action == "no_op":
        return

    if decision.target_path.exists():
        backup_path = Path(str(decision.target_path) + ".bak")
        shutil.copy2(decision.target_path, backup_path)

    _write_bytes_atomic(decision.target_path, decision.bundled_content)


def _snapshot_files(paths: list[Path]) -> dict[Path, tuple[bytes | None, int | None]]:
    snapshots: dict[Path, tuple[bytes | None, int | None]] = {}
    for path in dict.fromkeys(paths):
        try:
            file_stat = path.stat()
        except FileNotFoundError:
            snapshots[path] = (None, None)
        else:
            snapshots[path] = (path.read_bytes(), stat.S_IMODE(file_stat.st_mode))
    return snapshots


def _restore_files(
    snapshots: dict[Path, tuple[bytes | None, int | None]],
    backup_pairs: dict[Path, Path],
) -> list[tuple[Path, OSError]]:
    failures: list[tuple[Path, OSError]] = []

    def restore(path: Path) -> None:
        content, mode = snapshots[path]
        if content is None:
            path.unlink(missing_ok=True)
        else:
            _write_bytes_atomic(path, content, mode=mode)

    backup_paths = set(backup_pairs.values())
    failed_originals: set[Path] = set()
    for path in snapshots:
        if path in backup_paths:
            continue
        try:
            restore(path)
        except OSError as exc:
            failures.append((path, exc))
            failed_originals.add(path)

    for original, backup in backup_pairs.items():
        if original in failed_originals:
            continue
        try:
            restore(backup)
        except OSError as exc:
            failures.append((backup, exc))
    return failures


_VLLM_SERVE_PATH_RE = re.compile(r"vllm serve\s+(\S+)")


@dataclass(slots=True)
class _ModelPathDiagnosis:
    entry_name: str
    legacy_dir_name: str
    canonical_dir_name: str
    compose_file: Path
    is_extra_file: bool
    references_legacy_path: bool
    canonical_dir_missing: bool


def _diagnose_model_path_staleness(config: Config, active_models: list) -> list[_ModelPathDiagnosis]:
    """Check whether resolved compose files or on-disk model dirs are still on the legacy layout.

    Non-mutating; used by both `upgrade`'s summary and `up`'s pre-flight warning.
    """
    compose_files = _resolve_compose_files(config)
    if not compose_files:
        return []
    base_file = compose_files[0]
    models_path = Path(config.paths.models_dir).expanduser()

    diagnoses: list[_ModelPathDiagnosis] = []
    flagged_entry_ids: set[str] = set()

    for compose_file in compose_files:
        if not compose_file.exists():
            continue
        try:
            text = compose_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        matched_paths = {match.rstrip("/") for match in _VLLM_SERVE_PATH_RE.findall(text)}

        for entry in active_models:
            legacy_name = str(getattr(entry, "legacy_local_dir_name", "")).strip()
            canonical_name = str(getattr(entry, "local_dir_name", "")).strip()
            if not legacy_name or legacy_name == canonical_name:
                continue
            if f"/llm/models/{legacy_name}" not in matched_paths:
                continue
            diagnoses.append(
                _ModelPathDiagnosis(
                    entry_name=entry.name,
                    legacy_dir_name=legacy_name,
                    canonical_dir_name=canonical_name,
                    compose_file=compose_file,
                    is_extra_file=(compose_file != base_file),
                    references_legacy_path=True,
                    canonical_dir_missing=not (models_path / canonical_name).is_dir(),
                )
            )
            flagged_entry_ids.add(entry.id)

    # Separately flag the {canonical compose, legacy/missing dir} case, which the
    # text-only check above cannot see.
    for entry in active_models:
        if entry.id in flagged_entry_ids:
            continue
        canonical_name = str(getattr(entry, "local_dir_name", "")).strip()
        legacy_name = str(getattr(entry, "legacy_local_dir_name", "")).strip()
        if not canonical_name:
            continue
        if (models_path / canonical_name).is_dir():
            continue
        diagnoses.append(
            _ModelPathDiagnosis(
                entry_name=entry.name,
                legacy_dir_name=legacy_name,
                canonical_dir_name=canonical_name,
                compose_file=base_file,
                is_extra_file=False,
                references_legacy_path=False,
                canonical_dir_missing=True,
            )
        )

    return diagnoses


def _warn_model_path_staleness(config: Config, active_models: list) -> None:
    """Print non-fatal warnings if compose files or model dirs look stale/legacy."""
    diagnoses = _diagnose_model_path_staleness(config, active_models)
    for diagnosis in diagnoses:
        if diagnosis.references_legacy_path:
            scope = (
                "an extra compose file (`upgrade` will not modify this automatically; edit it manually)"
                if diagnosis.is_extra_file
                else "the managed compose template"
            )
            print_warning(
                f"{diagnosis.compose_file} still references the legacy model directory "
                f"'{diagnosis.legacy_dir_name}' for {diagnosis.entry_name} ({scope})."
            )
        elif diagnosis.canonical_dir_missing:
            print_warning(
                f"Expected model directory for {diagnosis.entry_name} "
                f"('{diagnosis.canonical_dir_name}') was not found on disk."
            )
    if diagnoses:
        print_warning("Run `superclaw-ctl upgrade` to migrate model directories and refresh compose templates.")


@app.command()
def upgrade(
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite a compose file that doesn't match a known bundled version (i.e. was hand-modified)."),
    ] = False,
    keep_image: Annotated[bool, typer.Option("--keep-image", help="Keep the saved vLLM image instead of upgrading the old default.")] = False,
    verbose: Verbose = False,
) -> None:
    """Migrate model directories and refresh bundled compose file(s) without rotating API keys.

    Safe upgrade path for existing installs: unlike re-running `init`, this
    never generates a new `VLLM_API_KEY` or touches secrets.toml.
    """
    if not config_exists():
        print_error(
            "No existing configuration found.",
            hint="Run `superclaw-ctl init` to set up superclaw-ctl for the first time.",
        )
        raise typer.Exit(1)

    try:
        config = load_config()
        _reject_newer_install(config)
    except SuperclawCtlError as exc:
        _handle_error(exc)
        return

    # Refuse to proceed while containers are running
    try:
        secrets_for_check = load_secrets() if secrets_exists() else Secrets()
        project = _get_compose_project(config, secrets_for_check)
        running_containers = project.ps()
    except SuperclawCtlError as exc:
        if force:
            print_warning(f"Could not verify running container state ({exc.message}); proceeding due to --force.")
            running_containers = []
        else:
            print_error(
                "Could not verify whether containers are currently running.",
                hint=(
                    f"{exc.message}\n"
                    "Stop them manually first (`superclaw-ctl down`), or re-run with `--force` "
                    "if you are sure no containers are running."
                ),
            )
            raise typer.Exit(1)
    if running_containers:
        print_error(
            "Containers are currently running.",
            hint="Run `superclaw-ctl down`, then `superclaw-ctl upgrade`, then `superclaw-ctl up`.",
        )
        raise typer.Exit(1)

    try:
        from superclaw_ctl.registry import load_registry

        registry = load_registry()
        active_models = registry.get_active_models()
    except Exception as exc:
        print_error(
            f"Failed to load model registry: {exc}",
            hint="Check superclaw_ctl/vllm_models.json and retry.",
        )
        raise typer.Exit(1)
    models_path = Path(config.paths.models_dir).expanduser()

    # ── Plan phase (no mutation) ────────────────────────────────────────────
    migration_plan = (
        _plan_model_dir_migration(models_path, active_models)
        if models_path.is_dir()
        else _ModelDirMigrationPlan()
    )

    if migration_plan.conflicts:
        details = "; ".join(
            f"{legacy_name} -> {', '.join(str(getattr(e, 'repo', getattr(e, 'id', 'unknown'))) for e in entries)}"
            for legacy_name, entries in migration_plan.conflicts
        )
        print_error(
            "Cannot upgrade: ambiguous legacy model directories detected.",
            hint=f"Conflicts: {details}. Resolve manually (see `models migrate-layout`) before retrying.",
        )
        raise typer.Exit(1)

    if migration_plan.skipped_both_exist:
        for entry, legacy_path, canonical_path in migration_plan.skipped_both_exist:
            print_warning(
                f"Skipping {entry.name}: both legacy and canonical directories exist "
                f"({legacy_path} and {canonical_path})."
            )
        print_error(
            "Cannot safely complete model directory migration.",
            hint="Resolve the conflicts above, then re-run `superclaw-ctl upgrade`.",
        )
        raise typer.Exit(1)

    model_dir_overrides = {
        entry.id: legacy_path.name
        for entry, legacy_path, _ in migration_plan.renames
    }
    estimate_entries = [
        replace(entry, local_dir_name=model_dir_overrides.get(entry.id, entry.local_dir_name))
        for entry in active_models
    ]
    model_bytes_to_download, unknown_size_models = _estimate_model_download(estimate_entries, models_path)
    if model_bytes_to_download > 0:
        from superclaw_ctl.checks import check_disk_space

        try:
            disk_check = check_disk_space(models_path, model_bytes_to_download)
        except OSError as exc:
            print_warning(
                f"Could not determine whether there is enough space for model downloads: {exc}. "
                "Upgrade will continue without downloading models; `superclaw-ctl models download` will check before writing."
            )
        else:
            if disk_check.status == "fail":
                print_warning(
                    f"Model download preflight: {disk_check.message} "
                    "Upgrade will continue without downloading models. "
                    "`superclaw-ctl models download` will recheck and stop if space is still insufficient."
                )
            else:
                console.print(
                    f"[dim]Model download preflight: {disk_check.message} "
                    "Download with `superclaw-ctl models download` after upgrading.[/dim]"
                )
    if unknown_size_models:
        print_warning(
            "Could not estimate download size for: "
            f"{', '.join(unknown_size_models)}. Ensure enough free space before downloading."
        )

    try:
        template_decisions = _plan_template_refresh(config, active_models)
    except OSError as exc:
        print_error(
            f"Failed to inspect compose templates: {exc}",
            hint="Check template and compose file permissions, then retry `superclaw-ctl upgrade`.",
        )
        raise typer.Exit(1)
    blocking = [d for d in template_decisions if d.action == "needs_force" and not force]
    if blocking:
        for decision in blocking:
            print_warning(
                f"{decision.target_path} does not match a known bundled template version "
                "(it looks hand-modified) and will not be auto-replaced."
            )
            try:
                existing_text = decision.target_path.read_text(encoding="utf-8", errors="ignore")
            except OSError as exc:
                print_warning(f"Could not read {decision.target_path} for context: {exc}")
                continue
            for entry in active_models:
                legacy_name = str(getattr(entry, "legacy_local_dir_name", "")).strip()
                if not legacy_name:
                    continue
                for line in existing_text.splitlines():
                    if f"/llm/models/{legacy_name}" in line:
                        # escape() prevents file content (e.g. a line-continuation
                        # backslash before this f-string's closing "[/dim]") from
                        # being misparsed as Rich markup.
                        console.print(f"  [dim]{escape(line.strip())}[/dim]")
        print_error(
            "Compose file was modified and cannot be safely auto-replaced.",
            hint="Re-run with `--force` to overwrite it (a backup is kept at <file>.bak), or edit it manually.",
        )
        raise typer.Exit(1)

    update_image = config.images.vllm in _LEGACY_VLLM_IMAGES and not keep_image
    if update_image:
        console.print(f"[dim]Will update saved image: {config.images.vllm} -> {_CURRENT_VLLM_IMAGE} (config.toml.bak kept).[/dim]")
    for decision in template_decisions:
        if decision.action != "no_op":
            console.print(f"[dim]Will refresh {decision.target_path} ({decision.action}).[/dim]")

    compose_paths = [
        decision.target_path
        for decision in template_decisions
        if decision.action != "no_op"
    ]
    backup_pairs = {
        compose_path: Path(f"{compose_path}.bak")
        for compose_path in compose_paths
    }
    file_paths_to_snapshot = [
        path
        for compose_path, backup_path in backup_pairs.items()
        for path in (compose_path, backup_path)
    ]
    file_paths_to_snapshot.extend(
        _chat_templates_dir(config) / name for name in _CHAT_TEMPLATE_FILES
    )
    config_path = get_config_dir() / "config.toml"
    config_backup_path = Path(f"{config_path}.bak")
    backup_pairs[config_path] = config_backup_path
    file_paths_to_snapshot.extend((config_path, config_backup_path))
    try:
        file_snapshots = _snapshot_files(file_paths_to_snapshot)
    except OSError as exc:
        print_error(
            "Failed to inspect existing files before upgrade.",
            hint=f"Check permissions on Compose, chat-template, and config files: {exc}",
        )
        raise typer.Exit(1)

    # ── Execute phase ───────────────────────────────────────────────────────
    succeeded, failed = _rename_model_dirs(migration_plan.renames)
    if failed:
        rollback_failed = _rollback_model_dir_renames(succeeded)
        for entry, legacy_path, canonical_path, exc in failed:
            print_warning(f"{entry.name}: migration failed ({legacy_path} -> {canonical_path}): {exc}")
        if rollback_failed:
            for entry, legacy_path, canonical_path, exc in rollback_failed:
                print_warning(f"{entry.name}: rollback failed, left as {canonical_path.name} ({exc}); rename manually to {legacy_path.name}.")
            print_error(
                "Model directory migration failed; rollback was incomplete.",
                hint="Manually rename the directories listed above back to their original names, then retry `superclaw-ctl upgrade`.",
            )
        else:
            print_error(
                "Model directory migration failed; rolled back all renames.",
                hint="Resolve the error above and retry `superclaw-ctl upgrade`.",
            )
        raise typer.Exit(1)

    template_sha256 = hashlib.sha256(template_decisions[0].bundled_content).hexdigest()
    try:
        for decision in template_decisions:
            _write_template_atomic(decision)
        _write_chat_templates(config)
        migrate_config(
            _LEGACY_VLLM_IMAGES,
            _CURRENT_VLLM_IMAGE,
            keep_image=keep_image,
            template_sha256=template_sha256,
        )
    except (OSError, SuperclawCtlError, KeyboardInterrupt) as exc:
        file_rollback_failed = _restore_files(file_snapshots, backup_pairs)
        model_rollback_failed = _rollback_model_dir_renames(succeeded)
        for path, rollback_exc in file_rollback_failed:
            message = f"{path}: file rollback failed ({rollback_exc})."
            backup_path = backup_pairs.get(path)
            if backup_path is not None and backup_path.exists():
                message = (
                    f"{path}: file rollback failed ({rollback_exc}); "
                    f"preserved recovery copy at {backup_path}."
                )
            print_warning(message)
        for entry, legacy_path, canonical_path, rollback_exc in model_rollback_failed:
            print_warning(
                f"{entry.name}: rollback failed, left as {canonical_path.name} "
                f"({rollback_exc}); rename manually to {legacy_path.name}."
            )
        message = (
            "Upgrade interrupted."
            if isinstance(exc, KeyboardInterrupt)
            else f"Upgrade failed during deployment update: {exc}"
        )
        hint = (
            "Rollback was incomplete; inspect the warnings above and recover manually before retrying."
            if file_rollback_failed or model_rollback_failed
            else "The prior configuration and deployment files were restored, and model-directory renames were rolled back. Resolve the cause and retry."
        )
        print_error(message, hint=hint)
        if isinstance(exc, KeyboardInterrupt):
            raise
        raise typer.Exit(1)

    # ── Summary ──────────────────────────────────────────────────────────────
    if succeeded:
        for entry, legacy_path, canonical_path in succeeded:
            print_success(f"{entry.name}: migrated {legacy_path.name} -> {canonical_path.name}")
    else:
        print_success("No legacy model directories needed migration.")

    for decision in template_decisions:
        if decision.action == "no_op":
            console.print(f"[dim]{decision.target_path.name}: already up to date.[/dim]")
        elif decision.action == "create_new":
            print_success(f"{decision.target_path.name}: created.")
        else:  # safe_replace, or needs_force overridden by --force
            print_success(f"{decision.target_path.name}: refreshed (previous version backed up to {decision.target_path.name}.bak).")

    models_to_download = [
        entry
        for entry in active_models
        if _model_download_status(entry, models_path)[0] != "present"
    ]
    print_success("Upgrade complete.")
    if models_to_download:
        print_warning(
            f"Download the active model(s) before starting: {', '.join(entry.name for entry in models_to_download)}."
        )
        console.print("[bold]Next:[/bold] run `superclaw-ctl models download`, then `superclaw-ctl up`.")
    else:
        print_success("All active models are present. Run `superclaw-ctl up` to apply changes.")


# ─── down ───────────────────────────────────────────────────────────────────

@app.command()
def down(verbose: Verbose = False) -> None:
    """Stop and remove containers."""
    try:
        config = load_config()
        secrets = load_secrets()
        project = _get_compose_project(config, secrets)
        console.print("[bold]Stopping containers...[/bold]")
        project.down()
        print_success("Containers stopped and removed.")
    except SuperclawCtlError as exc:
        _handle_error(exc)


# ─── restart ────────────────────────────────────────────────────────────────

@app.command()
def restart(
    service: Annotated[Optional[str], typer.Argument(help="Service to restart (vllm only).")] = None,
    verbose: Verbose = False,
) -> None:
    """Restart services."""
    try:
        config = load_config()
        secrets = load_secrets()
        project = _get_compose_project(config, secrets)
        if service and service != "vllm":
            print_error("Unknown service. Valid value: vllm")
            raise typer.Exit(1)
        services = ["vllm"]
        project.restart(services)
        print_success("Restarted vllm.")
    except SuperclawCtlError as exc:
        _handle_error(exc)


# ─── status ─────────────────────────────────────────────────────────────────

@app.command()
def status(
    router_port: Annotated[int, typer.Option(help="Router port exposed inside the vLLM container.")] = 8080,
    verbose: Verbose = False,
) -> None:
    """Show container states, health, and endpoints."""
    try:
        config = load_config()
        secrets = load_secrets()
        project = _get_compose_project(config, secrets)
        containers = project.ps()
    except SuperclawCtlError as exc:
        _handle_error(exc)
        return

    if not containers:
        other_projects = project.running_project_names()
        if other_projects:
            console.print(
                f"[yellow]No containers found for project {config.compose.project_name}; "
                f"other Compose projects are running: {', '.join(other_projects)}.[/yellow]"
            )
        else:
            console.print("[dim]No containers running.[/dim]")
        return

    print_status_table(containers)

    # GPU info
    from superclaw_ctl.gpu import detect_gpus, gpu_utilization

    util = gpu_utilization()
    if util:
        console.print(
            f"\n[bold]GPU Utilization:[/bold] (via xpu-smi, note that values may not be accurate)\n"
        )
        print_gpu_info(util)

    # Health probes
    from superclaw_ctl.health import check_router_health

    router = check_router_health(api_key=secrets.vllm_api_key, port=router_port)
    if router.healthy:
        print_success(f"Model service router: healthy ({router.latency_ms:.0f}ms)")
    else:
        print_warning(f"Model service router: {router.error or 'unhealthy'}")

    # Watchdog restart counter
    if config.vllm.watchdog.enabled:
        state_file = Path(config.paths.logs_dir).expanduser() / _WATCHDOG_STATE_FILE
        _print_watchdog_status(state_file, config.vllm.watchdog)


# ─── logs ───────────────────────────────────────────────────────────────────

def _read_watchdog_state(state_file: Path) -> tuple[int, int]:
    """Return (attempts, last_attempt_ts) from the watchdog state file, defaulting to (0, 0)."""
    if not state_file.exists():
        return 0, 0
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        return int(state.get("attempts", 0)), int(state.get("last_attempt_ts", 0))
    except Exception:
        return 0, 0


def _reset_watchdog_state(config: Config) -> None:
    """Delete watchdog state before an intentional `up`, resetting the restart budget."""
    state_file = Path(config.paths.logs_dir).expanduser() / _WATCHDOG_STATE_FILE
    attempts, _ = _read_watchdog_state(state_file)
    if attempts > 0:
        max_restarts = config.vllm.watchdog.max_restart_attempts
        if max_restarts > 0 and attempts >= max_restarts:
            print_warning(
                f"Watchdog had reached max restarts ({attempts}/{max_restarts}). "
                "Resetting counter for fresh start."
            )
        state_file.unlink(missing_ok=True)


def _print_watchdog_status(state_file: Path, watchdog_cfg: "VllmWatchdogConfig") -> None:
    """Print watchdog restart counter with actionable hints."""
    from datetime import datetime

    attempts, last_ts = _read_watchdog_state(state_file)
    max_restarts = watchdog_cfg.max_restart_attempts

    if max_restarts > 0 and attempts >= max_restarts:
        print_warning(f"Watchdog: MAX RESTARTS REACHED ({attempts}/{max_restarts})")
        console.print(
            "  [dim]Repeated chat generation failures detected - the watchdog stopped auto-restarting.[/dim]"
        )
        console.print(
            "  [cyan]→ Run:[/cyan] superclaw-ctl up  "
            "[dim](resets watchdog counter and restarts the container)[/dim]"
        )
    elif attempts > 0:
        last_str = datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d %H:%M") if last_ts else "unknown"
        limit_str = f"/{max_restarts}" if max_restarts > 0 else "/∞"
        print_warning(f"Watchdog: {attempts}{limit_str} restarts recorded (last: {last_str})")
        if max_restarts > 0:
            console.print(
                f"  [dim]Counter resets automatically after {watchdog_cfg.restart_window_minutes}m "
                "of stable operation.[/dim]"
            )
    else:
        print_success("Watchdog: no restarts recorded")



@app.command()
def logs(
    service: Annotated[Optional[str], typer.Argument(help="Service name (vllm only).")] = None,
    follow: Annotated[bool, typer.Option("--follow", "-f", help="Follow log output.")] = False,
    tail: Annotated[int, typer.Option("--tail", help="Show the last N log lines before printing.")] = 200,
    verbose: Verbose = False,
) -> None:
    """Show or follow container logs."""
    try:
        config = load_config()
        secrets = load_secrets()
        project = _get_compose_project(config, secrets)
        if service and service != "vllm":
            print_error("Unknown service. Valid value: vllm")
            raise typer.Exit(1)
        result = project.logs("vllm", follow=follow, tail=tail)
        if isinstance(result, str):
            console.print(result)
        else:
            for line in result:
                console.print(line)
    except SuperclawCtlError as exc:
        _handle_error(exc)
    except KeyboardInterrupt:
        pass


# ─── pull ───────────────────────────────────────────────────────────────────

@app.command()
def pull(
    verbose: Verbose = False,
) -> None:
    """Pull/update vLLM image."""
    try:
        config = load_config()
        secrets = load_secrets()
        project = _get_compose_project(config, secrets)
        console.print("[bold]Pulling images...[/bold]")
        project.pull(services=["vllm"])
        print_success("Images pulled successfully.")
    except SuperclawCtlError as exc:
        _handle_error(exc)


# ─── doctor ─────────────────────────────────────────────────────────────────

@app.command()
def doctor(verbose: Verbose = False) -> None:
    """Run diagnostics without changing state."""
    try:
        config = load_config()
        secrets = load_secrets()
    except SuperclawCtlError as exc:
        _handle_error(exc)
        return

    _run_doctor_checks(config, secrets, verbose)


def _run_doctor_checks(config: Config, secrets: Secrets, verbose: bool) -> None:
    from superclaw_ctl.checks import (
        CheckResult,
        check_compose,
        check_docker,
        check_image_available,
        check_model_integrity,
    )
    from superclaw_ctl.gpu import check_gpu_access
    from superclaw_ctl.registry import load_registry

    _doctor_verbose(verbose, "Checking Docker availability...")
    adapter = _get_adapter(config, secrets)
    docker_result = check_docker(adapter)
    _doctor_verbose(verbose, "Checking Docker Compose availability...")
    compose_result = check_compose(adapter)
    _doctor_verbose(verbose, f"Checking image availability: {config.images.vllm}")
    image_result = check_image_available(adapter, config.images.vllm)
    results = [docker_result, compose_result, image_result]

    # GPU check
    _doctor_verbose(verbose, "Checking GPU access...")
    gpu_warnings = check_gpu_access()
    if gpu_warnings:
        results.append(CheckResult(name="GPU access", status="warn", message="; ".join(gpu_warnings)))
    else:
        results.append(CheckResult(name="GPU access", status="pass", message="GPU devices accessible"))

    # Models dir
    models_path = Path(config.paths.models_dir).expanduser()
    registry_load_failed = False
    if models_path.is_dir():
        _doctor_verbose(verbose, f"Checking models in: {models_path}")
        try:
            _doctor_verbose(verbose, "Loading model registry...")
            registry = load_registry()
            active_models = registry.get_active_models()
        except Exception as exc:
            results.append(
                CheckResult(
                    name="Models registry",
                    status="warn",
                    message=f"Failed to load model registry: {exc}",
                    hint="Check superclaw_ctl/vllm_models.json and retry.",
                )
            )
            active_models = []
            registry_load_failed = True

        if active_models:
            for entry in active_models:
                _doctor_verbose(verbose, f"Verifying model integrity: {entry.id}")
                results.append(check_model_integrity(entry, models_path, issue_status="warn"))
        elif not registry_load_failed:
            results.append(CheckResult(name="Models directory", status="warn", message="No active models configured"))
    elif models_path.exists():
        results.append(CheckResult(name="Models directory", status="warn", message=f"Not a directory: {models_path}"))
    else:
        results.append(CheckResult(name="Models directory", status="warn", message=f"Not found: {models_path}"))

    # Secrets validation
    _doctor_verbose(verbose, "Validating secrets...")
    secret_warnings = validate_secrets(secrets)
    if secret_warnings:
        results.append(CheckResult(name="Secrets", status="warn", message="; ".join(secret_warnings)))
    else:
        results.append(CheckResult(name="Secrets", status="pass", message="All tokens valid"))

    print_check_results(results)
    _print_doctor_action_panel(results)


def _doctor_verbose(verbose: bool, message: str) -> None:
    if verbose:
        console.print(f"[dim][doctor] {message}[/dim]")


def _print_doctor_action_panel(results: list) -> None:
    problematic = [
        result
        for result in results
        if str(getattr(result, "status", "")).lower() in {"warn", "fail"}
    ]
    if not problematic:
        return

    steps: list[str] = []
    seen: set[str] = set()

    def add_step(text: str) -> None:
        if text and text not in seen:
            seen.add(text)
            steps.append(f"- {text}")

    for result in problematic:
        hint = str(getattr(result, "hint", "") or "").strip()
        if hint:
            add_step(hint)

    failed_result_names = [str(getattr(result, "name", "")).lower() for result in problematic]
    no_active_models_configured = any(
        str(getattr(result, "name", "")).lower() == "models directory"
        and "no active models configured" in str(getattr(result, "message", "")).lower()
        for result in problematic
    )
    model_integrity_issues = any(name.startswith("model:") for name in failed_result_names)
    model_directory_repair_issues = any(
        str(getattr(result, "name", "")).lower() == "models directory"
        and "no active models configured" not in str(getattr(result, "message", "")).lower()
        for result in problematic
    )
    if model_integrity_issues or model_directory_repair_issues:
        add_step("Run `superclaw-ctl models download --verify` to re-check model integrity.")
        add_step("Run `superclaw-ctl models download` to repair/download all missing model files.")
    if no_active_models_configured:
        add_step(
            "No active models are configured. Check `superclaw_ctl/vllm_models.json` "
            "and rerun `superclaw-ctl doctor`."
        )
    if any("secrets" in name for name in failed_result_names):
        add_step("Run `superclaw-ctl keys show` or `superclaw-ctl keys rotate` to refresh credentials.")
    if any("gpu" in name for name in failed_result_names):
        add_step("Check GPU drivers/device permissions, then rerun `superclaw-ctl doctor`.")
    if any("docker" in name or "compose" in name for name in failed_result_names):
        add_step("Ensure Docker/Compose are installed and running, then rerun `superclaw-ctl doctor`.")
    if any(name.startswith("image:") for name in failed_result_names):
        add_step("Run `superclaw-ctl pull` to fetch/refresh required images.")

    if not steps:
        return

    console.print(
        Panel.fit(
            "\n".join(steps),
            title="Recommended next steps",
            border_style="yellow",
        )
    )


# ─── models ─────────────────────────────────────────────────────────────────

@models_app.command("list")
def models_list(verbose: Verbose = False) -> None:
    """List available models in the models directory."""
    try:
        config = load_config()
    except SuperclawCtlError as exc:
        _handle_error(exc)
        return

    from superclaw_ctl.models import list_models

    models_path = Path(config.paths.models_dir).expanduser()
    if not models_path.exists():
        print_error(f"Models directory not found: {models_path}")
        raise typer.Exit(1)

    models = list_models(models_path)
    if not models:
        console.print("[dim]No models found.[/dim]")
        return
    print_models_table(models)


@models_app.command("info")
def models_info(
    name: Annotated[str, typer.Argument(help="Model name (subdirectory in models_dir).")],
    verbose: Verbose = False,
) -> None:
    """Show detailed info for a specific model."""
    try:
        config = load_config()
    except SuperclawCtlError as exc:
        _handle_error(exc)
        return

    from superclaw_ctl.models import get_model_info

    info = get_model_info(Path(config.paths.models_dir).expanduser(), name)
    if info is None:
        print_error(f"Model not found: {name}")
        raise typer.Exit(1)
    print_model_detail(info)


@models_app.command("download")
def models_download(
    model: Annotated[Optional[str], typer.Option("--model", help="Specific model id, name, repo, local dir name, or HuggingFace repo id (owner/name) to download/verify. Defaults to all active models.")] = None,
    verify: Annotated[bool, typer.Option("--verify", help="Verify integrity only (no download/repair).")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip download prompts; does not authorize deleting old model files.")] = False,
    verbose: Verbose = False,
) -> None:
    """Download/sync active models, or verify model integrity with --verify."""
    from superclaw_ctl.checks import check_model_integrity

    config, active_models = _load_config_and_active_models()
    selected_models = _resolve_model_selector(model, active_models)

    if not selected_models:
        print_warning("No active models configured.")
        return

    models_path = Path(config.paths.models_dir).expanduser()
    if verify:
        checks = [
            check_model_integrity(entry, models_path, issue_status="fail")
            for entry in selected_models
        ]
        print_check_results(checks)
        if any(check.status == "fail" for check in checks):
            raise typer.Exit(1)
        return

    _preflight_model_download(
        selected_models,
        models_path,
        yes=yes,
        cleanup_blocker=lambda old_directories: _old_model_cleanup_blocker(config, old_directories),
    )

    models_path.mkdir(parents=True, exist_ok=True)
    failed = False
    for entry in selected_models:
        if not yes and not _model_present_locally(entry, models_path):
            confirmed = typer.confirm(
                f"{entry.name} was not found locally. Download from Hugging Face?",
                default=False,
            )
            if not confirmed:
                print_warning(f"Skipped {entry.name}: not downloaded.")
                failed = True
                continue

        console.print(f"[bold]Downloading model[/bold] {entry.name}...")
        dl_result = _download_model_entry(
            entry,
            models_path,
            on_progress=lambda msg: console.print(f"  [dim]{msg}[/dim]"),
        )
        if dl_result.error:
            print_warning(f"{entry.name}: {dl_result.error}")

        check = check_model_integrity(entry, models_path, issue_status="fail")
        if check.status == "pass":
            print_success(f"{entry.name}: integrity verified")
        else:
            print_warning(f"{entry.name}: {check.message}")
            if check.hint:
                print_warning(check.hint)
            if check.status == "fail":
                failed = True

    if failed:
        raise typer.Exit(1)


def _model_matches_selector(entry, selector: str) -> bool:
    wanted = selector.strip().casefold()
    if not wanted:
        return False

    candidates = (
        getattr(entry, "id", ""),
        getattr(entry, "name", ""),
        getattr(entry, "repo", ""),
        getattr(entry, "local_dir_name", ""),
    )
    return any(isinstance(candidate, str) and candidate.strip().casefold() == wanted for candidate in candidates)


def _load_config_and_active_models() -> tuple[Config, list]:
    """Load config and the active model registry entries, or raise typer.Exit on failure."""
    from superclaw_ctl.registry import load_registry

    try:
        config = load_config()
    except SuperclawCtlError as exc:
        _handle_error(exc)
        raise typer.Exit(1)  # unreachable: _handle_error always raises typer.Exit

    try:
        registry = load_registry()
        active_models = registry.get_active_models()
    except Exception as exc:
        print_error(
            f"Failed to load model registry: {exc}",
            hint="Check superclaw_ctl/vllm_models.json and retry.",
        )
        raise typer.Exit(1)

    return config, active_models


def _resolve_model_selector(model: str | None, active_models: list, *, allow_adhoc: bool = True) -> list:
    """Resolve a --model selector to matching entries, or raise typer.Exit if none match.

    Returns active_models unchanged when model is None. Otherwise matches against
    id/name/repo/local-dir-name, falling back to an ad-hoc HuggingFace repo id when
    allow_adhoc is True. Ad-hoc entries have no legacy_local_dir_name, so callers that
    depend on that field (e.g. migrate-layout) should pass allow_adhoc=False.
    """
    if not model:
        return active_models

    selected_models = [entry for entry in active_models if _model_matches_selector(entry, model)]
    if selected_models:
        return selected_models

    if allow_adhoc:
        adhoc = _build_adhoc_model_entry(model)
        if adhoc is not None:
            return [adhoc]

    print_error(
        f"Unknown active model selector: {model}",
        hint="Match a model by id/name/repo/local-dir, or pass a HuggingFace repo id (owner/name).",
    )
    raise typer.Exit(1)


def _model_present_locally(entry, models_path: Path) -> bool:
    from superclaw_ctl.download import snapshot_looks_complete

    return snapshot_looks_complete(models_path / entry.local_dir_name)


@models_app.command("migrate-layout")
def models_migrate_layout(
    model: Annotated[Optional[str], typer.Option("--model", help="Specific model id, name, repo, local dir name, or HuggingFace repo id (owner/name) to migrate. Defaults to all active models.")] = None,
    apply: Annotated[bool, typer.Option("--apply", help="Rename directories on disk. Default is dry-run preview only.")] = False,
) -> None:
    """Migrate legacy model directory names to canonical owner-scoped layout."""
    config, active_models = _load_config_and_active_models()
    selected_models = _resolve_model_selector(model, active_models, allow_adhoc=False)

    if not selected_models:
        print_warning("No active models configured.")
        return

    models_path = Path(config.paths.models_dir).expanduser()
    if not models_path.is_dir():
        print_warning(f"Models directory not found: {models_path}")
        return

    migration_plan = _plan_model_dir_migration(models_path, selected_models)

    if migration_plan.conflicts:
        details = "; ".join(
            f"{legacy_name} -> {', '.join(str(getattr(entry, 'repo', getattr(entry, 'id', 'unknown'))) for entry in entries)}"
            for legacy_name, entries in migration_plan.conflicts
        )
        print_error(
            "Cannot migrate ambiguous legacy model directories.",
            hint=f"Conflicts: {details}. Migrate manually to canonical owner-scoped paths first.",
        )
        raise typer.Exit(1)

    failures = bool(migration_plan.skipped_both_exist)
    for entry, legacy_path, canonical_path in migration_plan.skipped_both_exist:
        print_warning(
            f"Skipping {entry.name}: both legacy and canonical directories exist "
            f"({legacy_path} and {canonical_path})."
        )

    plan = migration_plan.renames
    if not plan:
        if failures:
            print_warning("Some legacy model directories exist but cannot be migrated automatically.")
            if apply:
                raise typer.Exit(1)
            return
        print_success("No legacy model directories need migration.")
        return

    if not apply:
        for entry, legacy_path, canonical_path in plan:
            console.print(f"[dim]DRY-RUN[/dim] {entry.name}: {legacy_path} -> {canonical_path}")
        console.print(
            "[dim]Run `superclaw-ctl models migrate-layout --apply` to execute these renames.[/dim]"
        )
        return

    succeeded, failed = _rename_model_dirs(plan)
    for entry, legacy_path, canonical_path in succeeded:
        print_success(f"{entry.name}: migrated {legacy_path.name} -> {canonical_path.name}")
    for entry, legacy_path, canonical_path, exc in failed:
        print_warning(f"{entry.name}: migration failed ({legacy_path} -> {canonical_path}): {exc}")
        failures = True

    if failures:
        raise typer.Exit(1)


def _build_adhoc_model_entry(selector: str):
    from superclaw_ctl.registry import VllmModelEntry

    repo = selector.strip()
    if repo.count("/") != 1:
        return None
    owner, name = (part.strip() for part in repo.split("/", 1))
    if not owner or not name:
        return None
    normalized_repo = f"{owner}/{name}"
    return VllmModelEntry(
        id=normalized_repo,
        name=name,
        role="chat",
        repo=normalized_repo,
        revision="main",
        local_dir_name=_adhoc_local_dir_name(normalized_repo),
        size_bytes_approx=0,
        vllm_args={},
    )


def _adhoc_local_dir_name(repo: str) -> str:
    normalized = repo.replace("\\", "/")
    base = normalized.replace("/", "--")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-.")
    return safe or "model"


def _download_model_entry(entry, models_path: Path, *, on_progress):
    from superclaw_ctl.download import download_model

    return download_model(entry, models_path, on_progress=on_progress)


def main() -> None:
    app()


# ─── keys ───────────────────────────────────────────────────────────────────

@keys_app.command("show")
def keys_show(
    reveal: Annotated[bool, typer.Option("--reveal", help="Show full key values.")] = False,
) -> None:
    """Show stored API keys (redacted by default)."""
    try:
        secrets = load_secrets()
    except SuperclawCtlError as exc:
        _handle_error(exc)
        return
    print_keys(secrets, reveal=reveal)


@keys_app.command("rotate")
def keys_rotate() -> None:
    """Generate new API keys and save them."""
    from superclaw_ctl.secrets import generate_key

    try:
        secrets = Secrets(
            vllm_api_key=generate_key(),
        )
        save_secrets(secrets)
        print_success("Keys rotated successfully.")
        print_warning("Restart containers with `superclaw-ctl down && superclaw-ctl up` to apply new keys.")
        print_keys(secrets, reveal=True)
    except SuperclawCtlError as exc:
        _handle_error(exc)


# ─── config ─────────────────────────────────────────────────────────────────

@config_app.command("show")
def config_show() -> None:
    """Show effective configuration (secrets redacted)."""
    try:
        config = load_config()
        secrets = load_secrets() if secrets_exists() else Secrets()
    except SuperclawCtlError as exc:
        _handle_error(exc)
        return
    print_config(config, secrets)


@config_app.command("set")
def config_set(
    key: Annotated[str, typer.Argument(help="Config key in dot notation (e.g., 'paths.models_dir').")],
    value: Annotated[str, typer.Argument(help="New value.")],
) -> None:
    """Update a config value."""
    try:
        config = load_config()
    except SuperclawCtlError as exc:
        _handle_error(exc)
        return

    parts = key.split(".")
    data = config.model_dump()
    target = data
    for part in parts[:-1]:
        if part not in target or not isinstance(target[part], dict):
            print_error(f"Invalid config key: {key}")
            raise typer.Exit(1)
        target = target[part]

    if parts[-1] not in target:
        print_error(f"Unknown config key: {key}")
        raise typer.Exit(1)

    current_value = target[parts[-1]]
    if isinstance(current_value, str):
        parsed_value = value
    else:
        try:
            parsed_value = json.loads(value)
        except json.JSONDecodeError:
            expected_type = type(current_value).__name__
            print_error(f"Config key {key} expects {expected_type}; pass JSON (example: '[\"item\"]', 'true', '42').")
            raise typer.Exit(1)

    target[parts[-1]] = parsed_value
    try:
        updated = Config.model_validate(data)
        save_config(updated)
        print_success(f"Set {key} = {value}")
    except Exception as exc:
        print_error(f"Invalid value: {exc}")
        raise typer.Exit(1)


# ─── clean ──────────────────────────────────────────────────────────────────

@clean_app.command("containers")
def clean_containers(
    force: Annotated[bool, typer.Option("--force", help="Skip confirmation.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would be removed.")] = False,
) -> None:
    """Stop and remove containers."""
    if dry_run:
        console.print("[bold]Would remove:[/bold]")
        console.print("  - All superclaw containers (docker compose down)")
        return
    if not force:
        typer.confirm("Remove all superclaw containers?", abort=True)
    try:
        config = load_config()
        secrets = load_secrets()
        project = _get_compose_project(config, secrets)
        project.down()
        print_success("Containers removed.")
    except SuperclawCtlError as exc:
        _handle_error(exc)


@clean_app.command("images")
def clean_images(
    force: Annotated[bool, typer.Option("--force", help="Skip confirmation.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would be removed.")] = False,
) -> None:
    """Remove docker images."""
    try:
        config = load_config()
    except SuperclawCtlError as exc:
        _handle_error(exc)
        return

    images = [config.images.vllm]
    if dry_run:
        console.print("[bold]Would remove images:[/bold]")
        for img in images:
            console.print(f"  - {img}")
        return
    if not force:
        console.print("Will remove images:")
        for img in images:
            console.print(f"  - {img}")
        typer.confirm("Proceed?", abort=True)

    adapter = _get_adapter()
    for img in images:
        try:
            adapter.run(["rmi", img], timeout=30)
            print_success(f"Removed {img}")
        except SuperclawCtlError:
            print_warning(f"Could not remove {img} (may not exist)")


@clean_app.command("volumes")
def clean_volumes(
    force: Annotated[bool, typer.Option("--force", help="Skip confirmation.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would be removed.")] = False,
) -> None:
    """Remove docker volumes."""
    volumes: list[str] = []
    if dry_run:
        console.print("[bold]Would remove volumes:[/bold]")
        if not volumes:
            console.print("  - No managed volumes")
        for vol in volumes:
            console.print(f"  - {vol}")
        return
    if not volumes:
        console.print("[dim]No managed volumes to remove.[/dim]")
        return
    if not force:
        typer.confirm("Remove all superclaw docker volumes? This deletes persistent data.", abort=True)

    adapter = _get_adapter()
    for vol in volumes:
        try:
            adapter.run(["volume", "rm", vol], timeout=30)
            print_success(f"Removed volume {vol}")
        except SuperclawCtlError:
            print_warning(f"Could not remove volume {vol} (may not exist)")


@clean_app.command("config")
def clean_config(
    force: Annotated[bool, typer.Option("--force", help="Skip confirmation.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would be removed.")] = False,
) -> None:
    """Remove configuration directory."""
    config_dir = get_config_dir()
    if dry_run:
        console.print("[bold]Would remove:[/bold]")
        console.print(f"  - {config_dir}")
        return
    if not config_dir.exists():
        console.print("[dim]Config directory does not exist.[/dim]")
        return

    if not force:
        typer.confirm(f"Remove {config_dir} and all its contents?", abort=True)

    import shutil
    shutil.rmtree(config_dir)
    print_success(f"Removed {config_dir}")


@clean_app.command("all")
def clean_all(
    force: Annotated[bool, typer.Option("--force", help="Skip confirmation.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would be removed.")] = False,
) -> None:
    """Remove containers, images, volumes, and config."""
    if dry_run:
        console.print("[bold]Would remove:[/bold]")
        console.print("  - All superclaw containers")
        console.print("  - Docker images (vLLM)")
        console.print("  - Docker volumes (none managed)")
        console.print(f"  - Config directory ({get_config_dir()})")
        console.print("  [dim]Note: The models directory (~/.models by default) is never deleted.[/dim]")
        return

    if not force:
        typer.confirm("Remove ALL superclaw resources (containers, images, volumes, config)?", abort=True)

    clean_containers(force=True)
    clean_images(force=True)
    clean_volumes(force=True)
    clean_config(force=True)


# ─── version ────────────────────────────────────────────────────────────────

@app.command()
def version() -> None:
    """Show version info for CLI, Docker, and Compose."""
    adapter = _get_adapter()
    console.print(f"[bold]superclaw-ctl[/bold] {__version__}")
    console.print(f"Docker:  {adapter.docker_version() or '[red]not found[/red]'}")
    console.print(f"Compose: {adapter.compose_version() or '[red]not found[/red]'}")
