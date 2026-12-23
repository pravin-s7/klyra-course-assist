"""Blind coding-problem reader tool for independent test-case validation.

Exposes ONLY student-facing `README.md` (sanitized to strip any accidental
reference solution or private-test leak) and test-case `input.txt` files —
never `solution.*` and never `output.txt` — so `test_case_validator` derives
expected outputs and solutions independently without anchoring on the creator's
drafts.
"""
from __future__ import annotations

from pathlib import Path
from typing import Type

from crewai.tools import BaseTool
from pydantic import BaseModel, Field

from klyra.utils import fs


def _read_blind_inputs_from_dir(pdir: Path, label: str) -> list[str]:
    """Read sanitized README.md and input.txt files only (no solution.*, no output.txt)."""
    from klyra.utils.coding_verifier import _sanitize_student_readme

    sections: list[str] = [f"=== {label} ==="]
    readme = pdir / "README.md"
    if readme.exists():
        cleaned = _sanitize_student_readme(readme.read_text(encoding="utf-8", errors="replace"))
        sections.append(f"--- README.md (student-facing, sanitized) ---\n{cleaned.strip()}")
    else:
        sections.append("--- README.md ---\n(missing)")

    def _sort_key(p: Path) -> tuple[int, str]:
        suffix = p.name.rsplit("_", 1)[-1]
        return (int(suffix), p.name) if suffix.isdigit() else (999999, p.name)

    for visibility in ("public", "private"):
        vis_dir = pdir / visibility
        if not vis_dir.is_dir():
            continue
        tc_dirs = sorted(
            (d for d in vis_dir.iterdir() if d.is_dir() and d.name.startswith("test_case_")),
            key=_sort_key,
        )
        if not tc_dirs:
            continue
        sections.append(f"--- {visibility.upper()} TEST INPUTS ONLY (expected outputs withheld) ---")
        for tc_dir in tc_dirs:
            in_file = tc_dir / "input.txt"
            if in_file.exists():
                stdin_text = in_file.read_text(encoding="utf-8", errors="replace")
                sections.append(f"[{visibility}/{tc_dir.name}/input.txt]\n```text\n{stdin_text.rstrip()}\n```")
    return sections


def load_blind_coding_package(subject: str, name: str) -> str:
    """Return blind problem statements + input.txt files for a coding package."""
    pkg_root = fs.coding_package_dir(subject, name)
    if not pkg_root.exists():
        return f"Coding package directory '{pkg_root}' does not exist."

    problem_dirs: list[Path] = []
    for sub in sorted(pkg_root.iterdir()):
        if sub.is_dir() and (
            sub.name.startswith("problem")
            or (sub / "public").exists()
            or (sub / "README.md").exists()
        ):
            problem_dirs.append(sub)
    if not problem_dirs:
        problem_dirs = [pkg_root]

    all_blocks: list[str] = [
        "BLIND VALIDATION VIEW: Creator reference solutions and draft expected outputs "
        "are intentionally withheld. Derive your own reference_solution AND an independent "
        "oracle_solution from the statements below, execute both against every input via "
        "`run_code`, and verify they agree 100%."
    ]
    for pdir in problem_dirs:
        rel_label = pdir.relative_to(pkg_root).as_posix() if pdir != pkg_root else pkg_root.name
        all_blocks.extend(_read_blind_inputs_from_dir(pdir, rel_label))
    return "\n\n".join(all_blocks)


class ReadBlindCodingInputsSchema(BaseModel):
    subject: str
    name: str = Field(..., description="Coding package name/slug under docs/<subject>/generated/coding/")


class ReadBlindCodingInputsTool(BaseTool):
    name: str = "read_blind_coding_inputs"
    description: str = (
        "Read a coding package in BLIND mode: returns sanitized student-facing README.md "
        "and public/private `input.txt` files ONLY (withholding `solution.*` and `output.txt`) "
        "so you can independently solve and differentially verify every test case without "
        "anchoring bias."
    )
    args_schema: Type[BaseModel] = ReadBlindCodingInputsSchema

    def _run(self, subject: str, name: str) -> str:
        return load_blind_coding_package(subject, name)
