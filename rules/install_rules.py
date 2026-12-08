#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Antigravity Global Rule Installer — Concise Progress Narration (Codex Style)
-----------------------------------------------------------------------------
Idempotently installs or cleanly removes the `# 精简阶段播报（Codex 风格）` section
in `~/.gemini/config/GEMINI.md` (and `~/.gemini/antigravity-cli/GEMINI.md` if CLI
is installed), preserving 100% of existing user rules.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import shutil
import sys

SECTION_HEADER = "# 精简阶段播报（Codex 风格）"
RULE_SRC = Path(__file__).resolve().parent / "concise-progress.md"

_SECTION_RE = re.compile(
    r"(?:\r?\n)*^#\s*精简阶段播报（Codex\s*风格）\s*$.*?(?=^#\s|\Z)",
    re.MULTILINE | re.DOTALL,
)


def _target_gemini_files(home: Path) -> list[Path]:
    targets = [home / ".gemini" / "config" / "GEMINI.md"]
    cli_dir = home / ".gemini" / "antigravity-cli"
    if cli_dir.is_dir():
        targets.append(cli_dir / "GEMINI.md")
    return targets


def install_rule(home: Path | None = None) -> None:
    user_home = home or Path.home()
    rule_text = RULE_SRC.read_text(encoding="utf-8").strip()

    # 1. Copy standalone rule file into ~/.gemini/config/rules/
    rules_dir = user_home / ".gemini" / "config" / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(RULE_SRC, rules_dir / "concise-progress.md")

    # 2. Idempotently upsert section into GEMINI.md (preserving all existing user rules)
    for gmd in _target_gemini_files(user_home):
        gmd.parent.mkdir(parents=True, exist_ok=True)
        if gmd.is_file():
            existing = gmd.read_text(encoding="utf-8", errors="ignore")
            if _SECTION_RE.search(existing):
                updated = _SECTION_RE.sub("\n\n" + rule_text + "\n", existing, count=1).lstrip("\r\n")
            else:
                sep = "\n\n" if existing.strip() else ""
                updated = existing.rstrip() + sep + rule_text + "\n"
        else:
            updated = rule_text + "\n"
        gmd.write_text(updated, encoding="utf-8", newline="\n")
        print(f"[OK] 已写入全局精简阶段播报规则 -> {gmd}")


def uninstall_rule(home: Path | None = None) -> None:
    user_home = home or Path.home()
    standalone = user_home / ".gemini" / "config" / "rules" / "concise-progress.md"
    if standalone.is_file():
        standalone.unlink()
        print(f"[OK] 已移除规则文件 -> {standalone}")

    for gmd in _target_gemini_files(user_home):
        if not gmd.is_file():
            continue
        existing = gmd.read_text(encoding="utf-8", errors="ignore")
        if not _SECTION_RE.search(existing):
            continue
        cleaned = _SECTION_RE.sub("\n", existing).strip()
        if cleaned:
            gmd.write_text(cleaned + "\n", encoding="utf-8", newline="\n")
        else:
            gmd.write_text("", encoding="utf-8", newline="\n")
        print(f"[OK] 已从全局规则中移除精简阶段播报段落（保留其他规则） -> {gmd}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Install/uninstall Antigravity Codex-style concise progress narration rule")
    parser.add_argument("--uninstall", action="store_true", help="Remove only the concise progress narration rule")
    parser.add_argument("--home", type=str, default="", help="Override user home directory (for testing)")
    args = parser.parse_args()

    home = Path(args.home) if args.home else None
    if args.uninstall:
        uninstall_rule(home=home)
    else:
        install_rule(home=home)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
