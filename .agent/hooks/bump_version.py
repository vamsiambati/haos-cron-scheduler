#!/usr/bin/env python3
"""Stop hook: ensure watchalert version is bumped once per uncommitted change set."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path


ADDON_DIR = "watchalert"
CONFIG_REL = "watchalert/config.yaml"
INIT_REL = "watchalert/app/__init__.py"
CONFIG_VER_RE = re.compile(r'^(version:\s*")(\d+\.\d+\.\d+)(")', re.MULTILINE)
INIT_VER_RE = re.compile(r'^(__version__\s*=\s*")(\d+\.\d+\.\d+)(")', re.MULTILINE)


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )


def _extract_version(text: str, pattern: re.Pattern[str]) -> str | None:
    match = pattern.search(text)
    return match.group(2) if match else None


def _bump_patch(version: str) -> str:
    major, minor, patch = (int(part) for part in version.split("."))
    return f"{major}.{minor}.{patch + 1}"


def _set_version(path: Path, pattern: re.Pattern[str], new_version: str) -> None:
    text = path.read_text(encoding="utf-8")
    updated, count = pattern.subn(rf"\g<1>{new_version}\g<3>", text, count=1)
    if count:
        path.write_text(updated, encoding="utf-8")


def main() -> None:
    raw_in = sys.stdin.read().strip()
    hook_input = json.loads(raw_in) if raw_in else {}
    if hook_input.get("terminationReason") in ("USER_CANCELED", "ERROR"):
        print("{}")
        return

    fallback_root = Path(__file__).resolve().parents[2]
    repo_root = Path(hook_input.get("cwd") or fallback_root)
    config_path = repo_root / CONFIG_REL
    init_path = repo_root / INIT_REL
    if not config_path.is_file() or not init_path.is_file():
        print("{}")
        return

    status = _git(repo_root, "status", "--porcelain", "--", ADDON_DIR)
    if status.returncode != 0 or not status.stdout.strip():
        print("{}")
        return

    head_cfg = _git(repo_root, "show", f"HEAD:{CONFIG_REL}")
    head_init = _git(repo_root, "show", f"HEAD:{INIT_REL}")
    if head_cfg.returncode != 0 or head_init.returncode != 0:
        print("{}")
        return

    head_cfg_ver = _extract_version(head_cfg.stdout, CONFIG_VER_RE)
    head_init_ver = _extract_version(head_init.stdout, INIT_VER_RE)
    cur_cfg_ver = _extract_version(config_path.read_text(encoding="utf-8"), CONFIG_VER_RE)
    cur_init_ver = _extract_version(init_path.read_text(encoding="utf-8"), INIT_VER_RE)
    if not all((head_cfg_ver, head_init_ver, cur_cfg_ver, cur_init_ver)):
        print("{}")
        return

    # Already bumped in uncommitted changes and in sync -> leave untouched.
    if cur_cfg_ver != head_cfg_ver and cur_init_ver == cur_cfg_ver:
        print("{}")
        return

    if cur_cfg_ver != head_cfg_ver:
        target_ver = cur_cfg_ver
    elif cur_init_ver != head_init_ver:
        target_ver = cur_init_ver
    else:
        target_ver = _bump_patch(head_cfg_ver)

    if cur_cfg_ver != target_ver:
        _set_version(config_path, CONFIG_VER_RE, target_ver)
    if cur_init_ver != target_ver:
        _set_version(init_path, INIT_VER_RE, target_ver)

    print("{}")


if __name__ == "__main__":
    main()
