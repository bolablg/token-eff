"""Prepare project runtime storage and keep it out of Git."""

from __future__ import annotations

import subprocess
import warnings
from pathlib import Path

from tokeneff.config import CONFIG_DIR_NAME


def ensure_project_storage(project_root: Path) -> Path:
    """Ignore runtime state, reusing an ancestor repository or initializing Git.

    A .git file also counts as a repository (worktrees and submodules). Global
    storage must use its own initialization path rather than this helper.
    """
    root = project_root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    ignore_path = root / ".gitignore"
    rule = f"/{CONFIG_DIR_NAME}/"
    # Append so existing negations cannot override the runtime directory rule.
    existing = ignore_path.read_bytes() if ignore_path.exists() else b""
    covered = False
    for line in reversed(existing.splitlines()):
        if line.startswith(b"!"):
            break
        if line in (rule.encode(), f"{CONFIG_DIR_NAME}/".encode()):
            covered = True
            break
    if not covered:
        with ignore_path.open("ab") as stream:
            if existing and not existing.endswith(b"\n"):
                stream.write(b"\n")
            stream.write((rule + "\n").encode())

    if not any((parent / ".git").exists() for parent in (root, *root.parents)):
        try:
            subprocess.run(
                ["git", "init", "--quiet", str(root)],
                check=True, capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            warnings.warn(
                f"tokeneff could not initialize Git in {root}: {exc}. "
                f"The {rule} ignore rule is in place; runtime storage remains available.",
                RuntimeWarning, stacklevel=2,
            )

    runtime_dir = root / CONFIG_DIR_NAME
    runtime_dir.mkdir(parents=True, exist_ok=True)
    return runtime_dir
