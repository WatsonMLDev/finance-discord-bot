"""Idempotent Vault bootstrapping from Method templates."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path

from finance_bot.config import default_templates_dir


@dataclass
class VaultInitResult:
    vault_dir: Path
    created: list[Path] = field(default_factory=list)
    skipped: list[Path] = field(default_factory=list)


def init_vault(
    vault_dir: str | Path,
    *,
    templates_dir: str | Path | None = None,
) -> VaultInitResult:
    """Idempotently bootstrap an external private Vault from Method templates.

    Creates missing directories and template files without ever overwriting
    existing user files.
    """
    target_root = Path(vault_dir).expanduser().resolve()
    source_root = (
        Path(templates_dir).expanduser().resolve()
        if templates_dir is not None
        else default_templates_dir()
    )

    if not source_root.is_dir():
        raise FileNotFoundError(f"Method templates directory not found: {source_root}")

    target_root.mkdir(parents=True, exist_ok=True)
    result = VaultInitResult(vault_dir=target_root)

    # Ensure every template subdirectory exists (e.g. _meta/, budget/, patterns/)
    for src_path in sorted(source_root.rglob("*")):
        rel_path = src_path.relative_to(source_root)
        dst_path = target_root / rel_path

        if src_path.is_dir():
            dst_path.mkdir(parents=True, exist_ok=True)
            continue

        if src_path.name == ".gitkeep":
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            continue

        dst_path.parent.mkdir(parents=True, exist_ok=True)
        if dst_path.exists():
            result.skipped.append(rel_path)
        else:
            shutil.copy2(src_path, dst_path)
            result.created.append(rel_path)

    return result
