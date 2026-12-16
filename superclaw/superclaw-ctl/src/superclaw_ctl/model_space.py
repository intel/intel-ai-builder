from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

import click
import typer

from .display import console, print_error, print_success, print_warning
from .registry import VllmModelEntry

_QWEN38_FLASH_NEXT_MODEL_ID = "qwen3.8-flash-next"
_OLD_QWEN3_CODER_NEXT_MODEL_DIRS = ("Qwen--Qwen3-Coder-Next", "Qwen3-Coder-Next")


def model_download_status(entry: VllmModelEntry, models_dir: Path) -> tuple[str, int]:
    """Return local presence status and an approximate number of bytes still needed."""
    from .download import snapshot_looks_complete
    from .models import get_dir_size

    approx = getattr(entry, "size_bytes_approx", 0)
    local_dir = models_dir / entry.local_dir_name

    if not local_dir.exists():
        return "missing", approx

    snapshot_complete = snapshot_looks_complete(local_dir)
    if approx <= 0:
        return ("present", 0) if snapshot_complete else ("incomplete", 0)

    actual = get_dir_size(local_dir)
    bytes_to_download = max(0, approx - actual)
    if not snapshot_complete or actual < approx * 0.85:
        return "incomplete", bytes_to_download
    return "present", 0


def estimate_model_download(entries: list[VllmModelEntry], models_dir: Path) -> tuple[int, list[str]]:
    """Estimate bytes still needed and identify models with no registry size."""
    required_bytes = 0
    unknown_size_models: list[str] = []
    for entry in entries:
        status, bytes_to_download = model_download_status(entry, models_dir)
        required_bytes += bytes_to_download
        if status != "present" and entry.size_bytes_approx <= 0:
            unknown_size_models.append(entry.name)
    return required_bytes, unknown_size_models


def _old_qwen3_coder_next_directories(models_dir: Path) -> list[Path]:
    root = models_dir.resolve()
    old_directories: list[Path] = []
    for directory_name in _OLD_QWEN3_CODER_NEXT_MODEL_DIRS:
        candidate = models_dir / directory_name
        if not candidate.is_dir():
            continue
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            print_warning(f"Cannot safely inspect old model directory {candidate}: {exc}")
            continue
        if candidate.is_symlink() or resolved != root / directory_name:
            print_warning(
                f"Will not remove old model path {candidate}: it is a link or resolves outside its expected location."
            )
            continue
        old_directories.append(candidate)
    return old_directories


def _remove_old_model_for_space(
    models_dir: Path,
    required_bytes: int,
    *,
    yes: bool,
    cleanup_blocker: Callable[[list[Path]], str | None],
) -> bool:
    old_directories = _old_qwen3_coder_next_directories(models_dir)
    if not old_directories:
        return False
    if yes:
        print_warning("`--yes` does not authorize deleting model files; run without `--yes` to review cleanup.")
        return False

    blocker = cleanup_blocker(old_directories)
    if blocker:
        print_warning(f"Cannot safely offer old-model cleanup: {blocker}.")
        return False

    from .models import format_size, get_dir_size

    sizes = {directory: get_dir_size(directory) for directory in old_directories}
    old_model_size = sum(sizes.values())
    directory_summary = ", ".join(
        f"{directory.name} ({format_size(sizes[directory])})" for directory in old_directories
    )
    try:
        confirmed = typer.confirm(
            f"Remove old Qwen3-Coder-Next model directories {directory_summary} "
            f"to make room for the {format_size(required_bytes)} download? "
            "This permanently deletes these files and cannot be undone. "
            "Confirm no other service uses this models directory.",
            default=False,
        )
    except click.Abort:
        confirmed = False
    if not confirmed:
        print_warning("Kept the old Qwen3-Coder-Next model.")
        return False

    for directory in old_directories:
        try:
            shutil.rmtree(directory)
        except OSError as exc:
            print_error(
                f"Failed to remove old model directory {directory}: {exc}",
                hint="The old model may be partially removed; inspect the directory and free space manually.",
            )
            raise typer.Exit(1) from exc
    print_success(
        f"Removed old Qwen3-Coder-Next model directories ({format_size(old_model_size)} on disk); "
        "checking available space again."
    )
    return True


def preflight_model_download(
    entries: list[VllmModelEntry],
    models_dir: Path,
    *,
    yes: bool,
    cleanup_blocker: Callable[[list[Path]], str | None],
) -> None:
    """Require sufficient estimated space before downloading selected models."""
    from .checks import check_disk_space

    required_bytes, unknown_size_models = estimate_model_download(entries, models_dir)
    if unknown_size_models:
        print_warning(
            "Could not estimate download size for: "
            f"{', '.join(unknown_size_models)}. Ensure enough free space before downloading."
        )
    if required_bytes <= 0:
        return

    try:
        disk_check = check_disk_space(models_dir, required_bytes)
    except OSError as exc:
        print_error(
            f"Could not determine available disk space: {exc}",
            hint="Ensure the models directory is on an accessible filesystem, then retry.",
        )
        raise typer.Exit(1) from exc

    removed_old_model = False
    if disk_check.status == "fail" and any(
        entry.id == _QWEN38_FLASH_NEXT_MODEL_ID for entry in entries
    ):
        removed_old_model = _remove_old_model_for_space(
            models_dir,
            required_bytes,
            yes=yes,
            cleanup_blocker=cleanup_blocker,
        )
        if removed_old_model:
            try:
                disk_check = check_disk_space(models_dir, required_bytes)
            except OSError as exc:
                print_error(
                    f"Could not recheck available disk space after removing the old model: {exc}",
                    hint="The old model was removed; inspect available space and retry the download.",
                )
                raise typer.Exit(1) from exc

    if disk_check.status == "fail":
        hint = (
            "The old model was removed, but more space is still required. "
            "Free additional space and retry."
            if removed_old_model
            else disk_check.hint or "Free up space and retry the download."
        )
        print_error(disk_check.message, hint=hint)
        raise typer.Exit(1)
    console.print(f"[dim]{disk_check.message}[/dim]")
