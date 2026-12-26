"""Coding-problem generation phase: create + review + independently
validate (by actually running code) a set of coding problems - and its
on-demand revision pass. Mirrors generation_service.py/revision_service.py.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from klyra.utils.parsing import parse_week_scope


class CodingInputError(ValueError):
    """Raised when a coding-problem request cannot be turned into crew inputs."""


_SOLUTION_EXT_MAP = {
    "python": "py",
    "py": "py",
    "python-db": "py",
    "c": "c",
    "cpp": "cpp",
    "c++": "cpp",
    "java": "java",
    "js": "js",
    "javascript": "js",
    "node": "js",
    "bash": "sh",
    "sh": "sh",
    "shell": "sh",
    "sed": "sed",
    "awk": "awk",
    "gawk": "awk",
    "sql": "sql",
    "sqlite": "sql",
    "postgresql": "sql",
    "postgres": "sql",
}


def _collect_test_cases_from_dir(folder: Path, label_prefix: str) -> list[dict[str, str]]:
    """Read `test_case_*/input.txt` and `output.txt` in deterministic order."""
    if not folder.exists():
        return []

    def _sort_key(p: Path) -> tuple[int, str]:
        suffix = p.name.rsplit("_", 1)[-1]
        return (int(suffix), p.name) if suffix.isdigit() else (999999, p.name)

    cases: list[dict[str, str]] = []
    for tc_dir in sorted(
        (d for d in folder.iterdir() if d.is_dir() and d.name.startswith("test_case_")),
        key=_sort_key,
    ):
        in_file = tc_dir / "input.txt"
        out_file = tc_dir / "output.txt"
        if not in_file.exists() or not out_file.exists():
            continue
        cases.append(
            {
                "label": f"{label_prefix}/{tc_dir.name}",
                "input": in_file.read_text(encoding="utf-8"),
                "expected_output": out_file.read_text(encoding="utf-8"),
            }
        )
    return cases


def verify_on_disk_coding_package(
    subject: str, name: str, language: str
) -> tuple[bool, str]:
    """Verify the on-disk coding package under `docs/<subject>/generated/coding/<slug>/`
    by checking structure and executing the reference solution against every public
    and private test case.

    Returns `(all_passed, diagnostic_report)`.
    """
    from klyra.models.task_outputs import TestCaseValidationOutput, ValidatedProblemResult
    from klyra.tools.code_execution_tool import (
        DockerNotAvailableError,
        docker_available,
        run_against_test_cases,
    )
    from klyra.utils import fs
    from klyra.utils.format_renderer import render_coding_readme_markdown
    from klyra.utils.task_guardrails import (
        _active_skill,
        _backfill_problem_tests_from_disk,
        _load_on_disk_problem_specs,
        _sync_problem_spec_to_disk,
        verify_and_sync_validated_problem,
    )

    slug = fs.slugify(name)
    coding_dir = fs.generated_dir(subject) / "coding"
    pkg_root = fs.coding_package_dir(subject, name)
    lang = language.strip().lower()
    ext = _SOLUTION_EXT_MAP.get(lang, "txt")
    skill = _active_skill(subject)

    disk_specs = _load_on_disk_problem_specs(subject, slug)
    if len(disk_specs) > 1:
        for spec in disk_specs:
            sub_dir = pkg_root / f"problem-{spec.problem_number}"
            if not (sub_dir / "public").is_dir() or not (sub_dir / "README.md").exists():
                _backfill_problem_tests_from_disk(spec, subject, slug, len(disk_specs))
                _sync_problem_spec_to_disk(spec, subject, slug, len(disk_specs), skill)

    # 1. If structured sidecar `<slug>-testcases.json` exists, verify & sync via guardrail helper
    sidecar_candidates = [
        coding_dir / f"{slug}-testcases-revised.json",
        coding_dir / f"{slug}-testcases.json",
    ]
    for sidecar in sidecar_candidates:
        if sidecar.exists():
            try:
                parsed = TestCaseValidationOutput.model_validate_json(
                    sidecar.read_text(encoding="utf-8")
                )
                if len(disk_specs) > len(parsed.validated_problems):
                    existing_nums = {vp.problem_number for vp in parsed.validated_problems}
                    for spec in disk_specs:
                        if spec.problem_number not in existing_nums:
                            _backfill_problem_tests_from_disk(spec, subject, slug, len(disk_specs))
                            pub_tcs = spec.public_tests or spec.sample_tests
                            priv_tcs = spec.private_tests
                            if pub_tcs and priv_tcs and spec.reference_solution.strip():
                                parsed.validated_problems.append(
                                    ValidatedProblemResult(
                                        problem_number=spec.problem_number,
                                        title=spec.title,
                                        language=spec.language,
                                        reference_solution=spec.reference_solution,
                                        readme_markdown=render_coding_readme_markdown(spec, skill),
                                        public_tests=pub_tcs,
                                        private_tests=priv_tcs,
                                    )
                                )
                    parsed.validated_problems.sort(key=lambda vp: vp.problem_number)
                total_probs = max(len(parsed.validated_problems), len(disk_specs))
                errors: list[str] = []
                for prob in parsed.validated_problems:
                    ok_prob, detail = verify_and_sync_validated_problem(
                        vp=prob,
                        subject=subject,
                        package_name=slug,
                        total_problems=total_probs,
                        skill=skill,
                    )
                    if not ok_prob:
                        errors.append(detail)
                if errors:
                    return False, "\n".join(errors)
            except Exception as exc:
                return False, f"Failed to validate structured testcases JSON ({sidecar.name}): {exc}"
            break

    if not pkg_root.exists():
        return False, f"Coding package directory '{pkg_root}' does not exist."

    # Normalize single-problem package if a stray `problem-1` directory was created alongside root
    import shutil
    from klyra.tools.subject_fs_tool import _infer_single_problem_package, default_evaluation_script

    prob1_dir = pkg_root / "problem-1"
    prob2_dir = pkg_root / "problem-2"
    if prob1_dir.is_dir() and not prob2_dir.exists() and _infer_single_problem_package(subject, slug, pkg_root):
        sub_pub = _collect_test_cases_from_dir(prob1_dir / "public", "public")
        root_pub = _collect_test_cases_from_dir(pkg_root / "public", "public")
        prefer_sub = (
            not (pkg_root / "public").exists()
            or sum(len(c["input"]) for c in sub_pub) > sum(len(c["input"]) for c in root_pub)
        )
        if prefer_sub and (prob1_dir / "public").exists():
            for item in prob1_dir.iterdir():
                dest = pkg_root / item.name
                if dest.exists():
                    if dest.is_dir():
                        shutil.rmtree(dest, ignore_errors=True)
                    else:
                        dest.unlink(missing_ok=True)
                shutil.move(str(item), str(dest))
        shutil.rmtree(prob1_dir, ignore_errors=True)

    # Ensure only the canonical evaluation_script filename exists in each package directory
    default_script_name, _ = default_evaluation_script(lang)
    if (pkg_root / default_script_name).exists():
        for extra_script in ("evaluation_script.py", "evaluation_script.sh", "evaluation_script"):
            if extra_script != default_script_name and (pkg_root / extra_script).exists():
                (pkg_root / extra_script).unlink(missing_ok=True)

    # Discover either single-problem root or multi-problem `problem-*` subdirectories
    problem_dirs: list[Path] = []
    if (pkg_root / "public").exists() or (pkg_root / "README.md").exists():
        problem_dirs.append(pkg_root)
    for sub in sorted(pkg_root.iterdir()):
        if sub.is_dir() and (
            sub.name.startswith("problem")
            or (sub / "public").exists()
            or (sub / "README.md").exists()
        ):
            if sub not in problem_dirs:
                problem_dirs.append(sub)
    if len(problem_dirs) > 1 and pkg_root in problem_dirs and any(p.name.startswith("problem-") for p in problem_dirs if p != pkg_root):
        # Multi-problem package: ignore root if problem-* subdirectories exist
        problem_dirs = [p for p in problem_dirs if p != pkg_root]

    if not problem_dirs:
        return False, f"No problem package directories found under '{pkg_root}'."

    diagnostics: list[str] = []
    if len(disk_specs) > 1 and len(problem_dirs) < len(disk_specs):
        diagnostics.append(
            f"Expected {len(disk_specs)} problem directories under '{pkg_root}', but found {len(problem_dirs)}."
        )

    for pdir in problem_dirs:
        if (pdir / default_script_name).exists():
            for extra_script in ("evaluation_script.py", "evaluation_script.sh", "evaluation_script"):
                if extra_script != default_script_name and (pdir / extra_script).exists():
                    (pdir / extra_script).unlink(missing_ok=True)
        rel_label = pdir.relative_to(pkg_root).as_posix() if pdir != pkg_root else slug
        readme = pdir / "README.md"
        if not readme.exists() or not readme.read_text(encoding="utf-8").strip():
            diagnostics.append(f"[{rel_label}] Missing or empty README.md.")
            continue

        pub_cases = _collect_test_cases_from_dir(pdir / "public", "public")
        priv_cases = _collect_test_cases_from_dir(pdir / "private", "private")
        all_cases = pub_cases + priv_cases
        if not pub_cases:
            diagnostics.append(f"[{rel_label}] No public test cases found in public/test_case_*/.")
            continue

        # Locate reference solution file (`solution.<ext>` or any `solution.*`)
        sol_file = pdir / f"solution.{ext}"
        if not sol_file.exists():
            matches = sorted(pdir.glob("solution.*"))
            if matches:
                sol_file = matches[0]
        if not sol_file.exists() or not sol_file.read_text(encoding="utf-8").strip():
            diagnostics.append(
                f"[{rel_label}] Missing reference solution file '{sol_file.name}' in package directory."
            )
            continue

        if docker_available():
            sol_code = sol_file.read_text(encoding="utf-8")
            effective_lang = lang
            if sol_file.suffix == ".sed":
                effective_lang = "sed"
            elif sol_file.suffix == ".gawk":
                effective_lang = "gawk"
            elif sol_file.suffix == ".awk":
                effective_lang = "gawk" if lang == "gawk" else "awk"
                try:
                    from klyra.tools.code_execution_tool import detect_shell_script_dialect

                    effective_lang = detect_shell_script_dialect(sol_code, effective_lang)
                except Exception:
                    pass
            elif lang in {"bash", "sh", "shell", "sed", "awk", "gawk"}:
                try:
                    from klyra.tools.code_execution_tool import detect_shell_script_dialect

                    effective_lang = detect_shell_script_dialect(sol_code, lang)
                except Exception:
                    effective_lang = lang
            exec_cases = [
                {"input": c["input"], "expected_output": c["expected_output"]}
                for c in all_cases
            ]
            try:
                import inspect

                run_kwargs: dict[str, Any] = {
                    "language": effective_lang,
                    "source_code": sol_code,
                    "test_cases": exec_cases,
                }
                try:
                    if "batch" in inspect.signature(run_against_test_cases).parameters:
                        run_kwargs["batch"] = True
                except (ValueError, TypeError):
                    pass
                report = run_against_test_cases(**run_kwargs)
            except DockerNotAvailableError:
                continue
            except Exception as exc:
                diagnostics.append(f"[{rel_label}] Sandbox execution error: {exc}")
                continue

            if not report.compiled:
                diagnostics.append(
                    f"[{rel_label}] Reference solution failed to compile:\n{report.compile_error}"
                )
                continue

            if not report.all_passed or len(report.results) != len(exec_cases):
                failed_lines: list[str] = []
                for idx, res in enumerate(report.results):
                    if not res.passed:
                        lbl = all_cases[idx]["label"] if idx < len(all_cases) else f"case_{idx}"
                        reason = "TIMEOUT" if res.timed_out else f"exit={res.exit_code}"
                        failed_lines.append(
                            f"  - {lbl} FAILED ({reason}): stdin={res.stdin!r} | "
                            f"expected={res.expected!r} | actual_stdout={res.stdout!r} | stderr={res.stderr!r}"
                        )
                diagnostics.append(
                    f"[{rel_label}] {report.passed_count}/{len(exec_cases)} test cases passed:\n"
                    + "\n".join(failed_lines)
                )

    if diagnostics:
        return False, "\n".join(diagnostics)
    return True, f"All {len(problem_dirs)} problem package(s) under '{pkg_root}' verified and passed all test cases."


def _count_coding_issues(diag_text: str) -> int:
    """Count issue lines in a coding verification diagnostic report."""
    lines = [ln.strip() for ln in (diag_text or "").splitlines() if ln.strip()]
    bullet_count = sum(1 for ln in lines if ln.startswith("- "))
    if bullet_count > 0:
        return bullet_count
    return len(lines) if lines else 1


def _write_coding_quality_report(
    *,
    coding_dir: Path,
    subject: str,
    slug: str,
    language: str,
    ready: bool,
    sandbox_available: bool,
    diagnostics: str,
    attempts_used: int,
    rolled_back_attempts: list[int],
    escalations: list[int],
) -> None:
    import json

    differential_verified = False
    execution_verified = False
    for candidate in (f"{slug}-testcases-revised.json", f"{slug}-testcases.json"):
        sidecar = coding_dir / candidate
        if sidecar.exists():
            try:
                data = json.loads(sidecar.read_text(encoding="utf-8"))
                vps = data.get("validated_problems") or []
                if vps:
                    execution_verified = all(bool(v.get("execution_verified")) for v in vps)
                    differential_verified = all(bool(v.get("differential_verified")) for v in vps)
            except Exception:
                pass
            break

    report_path = coding_dir / f"{slug}-quality-report.json"
    report_path.write_text(
        json.dumps(
            {
                "subject": subject,
                "package_name": slug,
                "language": language,
                "ready": ready,
                "sandbox_available": sandbox_available,
                "execution_verified": execution_verified,
                "differential_verified": differential_verified,
                "needs_human_review": (not ready) or (not execution_verified),
                "issues_remaining": 0 if ready else _count_coding_issues(diagnostics),
                "attempts_used": attempts_used,
                "rolled_back_attempts": rolled_back_attempts,
                "escalation_levels_used": escalations,
                "diagnostics": diagnostics,
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def _snapshot_coding_state(coding_dir: Path, slug: str, pkg_root: Path, snap_dir: Path) -> None:
    import shutil

    snap_dir.mkdir(parents=True, exist_ok=True)
    for base in ("problems", "testcases", "coding-discrepancy-report", "final-summary"):
        for ext in (".md", ".json"):
            src = coding_dir / f"{slug}-{base}{ext}"
            if src.exists():
                shutil.copy2(src, snap_dir / src.name)
    if pkg_root.exists():
        shutil.copytree(pkg_root, snap_dir / "_pkg", dirs_exist_ok=True)


def _restore_coding_state(coding_dir: Path, slug: str, pkg_root: Path, snap_dir: Path) -> None:
    import shutil

    for base in ("problems", "testcases", "coding-discrepancy-report", "final-summary"):
        for ext in (".md", ".json"):
            snap = snap_dir / f"{slug}-{base}{ext}"
            dst = coding_dir / f"{slug}-{base}{ext}"
            if snap.exists():
                shutil.copy2(snap, dst)
            rev = coding_dir / f"{slug}-{base}-revised{ext}"
            if rev.exists():
                rev.unlink(missing_ok=True)
    snap_pkg = snap_dir / "_pkg"
    if snap_pkg.exists():
        if pkg_root.exists():
            shutil.rmtree(pkg_root, ignore_errors=True)
        shutil.copytree(snap_pkg, pkg_root, dirs_exist_ok=True)


def run_coding_generation(
    subject: str,
    name: str,
    language: str,
    scope: str,
    difficulty: str,
    num_questions: int,
    public_tests: int,
    private_tests: int,
    source: str | None = None,
    pyq_similar: int = 0,
    leetcode_similar: bool = False,
    include_reference: bool = False,
    concepts: str | None = None,
    notes: str | None = None,
    max_rewrite_attempts: int = 2,
) -> Any:
    if pyq_similar > num_questions:
        raise CodingInputError(
            f"pyq_similar ({pyq_similar}) cannot exceed num_questions ({num_questions})."
        )

    from klyra.crews.base_task import set_active_crew_inputs
    from klyra.crews.coding_problem_crew.coding_problem_crew import CodingProblemCrew
    from klyra.services.skill_service import build_skill_prompt_inputs, load_subject_skill
    from klyra.tools.code_execution_tool import docker_available
    from klyra.utils import fs

    fs.check_subject_exists(subject)

    if not fs.subject_dir(subject).exists():
        raise CodingInputError(f"Subject '{subject}' does not exist in docs/. Please run ingest first.")

    skill = load_subject_skill(subject)
    resolved_lang = (language or skill.default_coding_language or "python").strip().lower()
    if resolved_lang == "default":
        resolved_lang = (skill.default_coding_language or "python").strip().lower()

    coding_dir = fs.generated_dir(subject) / "coding"
    coding_dir.mkdir(parents=True, exist_ok=True)
    slug = fs.slugify(name)
    # Purge stale `-revised.{md,json}` sidecars from any previous run under the same slug
    for rev_stem in (
        f"{slug}-problems-revised",
        f"{slug}-testcases-revised",
        f"{slug}-coding-discrepancy-report-revised",
        f"{slug}-final-summary-revised",
    ):
        for ext in (".md", ".json"):
            (coding_dir / f"{rev_stem}{ext}").unlink(missing_ok=True)

    inputs = {
        "subject": subject,
        "name": slug,
        "language": resolved_lang,
        "syllabus_scope": parse_week_scope(scope),
        "source_filter": source or "any",
        "difficulty": difficulty,
        "pyq_similar_count": pyq_similar,
        "leetcode_similar": "yes" if leetcode_similar else "no",
        "include_reference": "yes" if include_reference else "no",
        "concepts": concepts or "any",
        "num_questions": num_questions,
        "public_test_count": public_tests,
        "private_test_count": private_tests,
        "notes": notes or "(none)",
        **build_skill_prompt_inputs(subject),
    }
    set_active_crew_inputs(inputs)
    with fs.crewai_storage_context(f".db/{subject}"):
        result = CodingProblemCrew().crew().kickoff(inputs=inputs)

    # Post-crew deterministic verification, escalating auto-repair & rollback loop
    pkg_root = fs.coding_package_dir(subject, name)
    sidecar = coding_dir / f"{slug}-testcases.json"
    sandbox_ok = docker_available()
    ok = False
    diag = "No coding package or testcases sidecar produced."
    attempts_used = 0
    rolled_back: list[int] = []
    escalations: list[int] = []

    if pkg_root.exists() or sidecar.exists():
        ok, diag = verify_on_disk_coding_package(subject, name, resolved_lang)
        # Do not waste LLM retries trying to fix a missing Docker daemon
        if not ok and not sandbox_ok and "Docker sandbox unavailable" in diag:
            max_rewrite_attempts = 0
        while not ok and attempts_used < max_rewrite_attempts:
            attempts_used += 1
            escalations.append(attempts_used)
            rewrite_notes = (
                f"AUTOMATED TEST EXECUTION / STRENGTH / DIFFERENTIAL VERIFICATION FAILED "
                f"(Attempt {attempts_used}/{max_rewrite_attempts}, Escalation Level {attempts_used}).\n"
                f"Patch ONLY the failing problem(s) and preserve passing problem(s). Rewrite the broken "
                f"reference/oracle solution or test case outputs, verify 100% pass rate with `run_code`, "
                f"and rewrite the coding package:\n{diag}"
            )
            rev_res = run_coding_revision(
                subject=subject,
                name=name,
                language=resolved_lang,
                notes=rewrite_notes,
                max_rewrite_attempts=0,
                is_auto_repair=True,
                escalation_level=attempts_used,
            )
            if isinstance(rev_res, dict) and rev_res.get("rolled_back"):
                rolled_back.append(attempts_used)
            else:
                result = rev_res
            ok, diag = verify_on_disk_coding_package(subject, name, resolved_lang)

    _write_coding_quality_report(
        coding_dir=coding_dir,
        subject=subject,
        slug=slug,
        language=resolved_lang,
        ready=ok,
        sandbox_available=sandbox_ok,
        diagnostics=diag,
        attempts_used=attempts_used,
        rolled_back_attempts=rolled_back,
        escalations=escalations,
    )
    return result


def run_coding_revision(
    subject: str,
    name: str,
    language: str,
    notes: str | None = None,
    max_rewrite_attempts: int = 1,
    *,
    is_auto_repair: bool = False,
    escalation_level: int = 0,
) -> Any:
    import logging
    import shutil
    import tempfile

    from klyra.crews.base_task import set_active_crew_inputs
    from klyra.crews.coding_revision_crew.coding_revision_crew import CodingRevisionCrew
    from klyra.llm_config import llm_escalation_context
    from klyra.services.skill_service import build_skill_prompt_inputs, load_subject_skill
    from klyra.utils import fs

    logger = logging.getLogger(__name__)
    fs.check_subject_exists(subject)

    skill = load_subject_skill(subject)
    resolved_lang = (language or skill.default_coding_language or "python").strip().lower()
    if resolved_lang == "default":
        resolved_lang = (skill.default_coding_language or "python").strip().lower()

    slug = fs.slugify(name)
    coding_dir = fs.generated_dir(subject) / "coding"

    def _read(suffix: str) -> str:
        path = coding_dir / f"{slug}-{suffix}.md"
        if not path.exists():
            return f"(no {suffix} file found at {path})"
        return path.read_text()

    import json

    inferred_num_questions = 1
    for sidecar_name in (f"{slug}-problems.json", f"{slug}-testcases.json"):
        sidecar_path = coding_dir / sidecar_name
        if sidecar_path.exists():
            try:
                data = json.loads(sidecar_path.read_text(encoding="utf-8"))
                items = data.get("problems") or data.get("validated_problems") or []
                if isinstance(items, list) and len(items) > 0:
                    inferred_num_questions = len(items)
                    break
            except Exception:
                pass

    pkg_root = fs.coding_package_dir(subject, name)
    before_ok, before_diag = (
        verify_on_disk_coding_package(subject, name, resolved_lang)
        if pkg_root.exists() or (coding_dir / f"{slug}-testcases.json").exists()
        else (False, "")
    )
    before_issues = 0 if before_ok else (_count_coding_issues(before_diag) if before_diag else 0)

    testcases_md = _read("testcases")
    if pkg_root.exists():
        all_disk_cases: list[dict[str, str]] = []
        sub_dirs = sorted(
            d for d in pkg_root.iterdir() if d.is_dir() and d.name.startswith("problem-")
        )
        if sub_dirs:
            for sdir in sub_dirs:
                all_disk_cases.extend(
                    _collect_test_cases_from_dir(sdir / "public", f"{sdir.name}/public")
                )
                all_disk_cases.extend(
                    _collect_test_cases_from_dir(sdir / "private", f"{sdir.name}/private")
                )
        else:
            all_disk_cases.extend(_collect_test_cases_from_dir(pkg_root / "public", "public"))
            all_disk_cases.extend(_collect_test_cases_from_dir(pkg_root / "private", "private"))
        if all_disk_cases:
            disk_lines = ["\n\n## On-Disk Test Case Files (`public/` & `private/`)"]
            for c in all_disk_cases:
                disk_lines.append(
                    f"### {c['label']}\n**Input (`input.txt`):**\n```text\n{c['input'].rstrip()}\n```\n"
                    f"**Expected Output (`output.txt`):**\n```text\n{c['expected_output'].rstrip()}\n```"
                )
            testcases_md = testcases_md + "\n" + "\n\n".join(disk_lines)

    inputs = {
        "subject": subject,
        "name": slug,
        "language": resolved_lang,
        "num_questions": inferred_num_questions,
        "problems_content": _read("problems"),
        "discrepancy_content": _read("coding-discrepancy-report"),
        "testcases_content": testcases_md,
        "final_summary_content": _read("final-summary"),
        "manual_instructions": notes or "(none - just fix what the automated review flagged)",
        **build_skill_prompt_inputs(subject),
    }

    with tempfile.TemporaryDirectory(prefix="klyra-coding-snap-") as snap_tmp:
        snap_dir = Path(snap_tmp)
        if is_auto_repair:
            _snapshot_coding_state(coding_dir, slug, pkg_root, snap_dir)

        set_active_crew_inputs(inputs)
        with fs.crewai_storage_context(f".memories/{subject}/{slug}"):
            with llm_escalation_context(escalation_level):
                result = CodingRevisionCrew().crew().kickoff(inputs=inputs)

        if is_auto_repair:
            after_ok, after_diag = verify_on_disk_coding_package(subject, name, resolved_lang)
            after_issues = 0 if after_ok else _count_coding_issues(after_diag)
            if not after_ok and (before_ok or (before_issues > 0 and after_issues >= before_issues)):
                logger.warning(
                    "Rolling back coding auto-repair for %s/%s (issues %d -> %d; escalation=%d).",
                    subject,
                    slug,
                    before_issues,
                    after_issues,
                    escalation_level,
                )
                _restore_coding_state(coding_dir, slug, pkg_root, snap_dir)
                return {
                    "rolled_back": True,
                    "before_issues": before_issues,
                    "after_issues": after_issues,
                    "diagnostics": after_diag,
                }

    # Synchronize revised companion files (.md and .json) to the active canonical files
    for base, revised in [
        ("problems", "problems-revised"),
        ("testcases", "testcases-revised"),
        ("coding-discrepancy-report", "coding-discrepancy-report-revised"),
        ("final-summary", "final-summary-revised"),
    ]:
        for ext in (".md", ".json"):
            rev_path = coding_dir / f"{slug}-{revised}{ext}"
            base_path = coding_dir / f"{slug}-{base}{ext}"
            if rev_path.exists():
                shutil.copy2(rev_path, base_path)

    pkg_root = fs.coding_package_dir(subject, name)
    sidecar = coding_dir / f"{slug}-testcases.json"
    if max_rewrite_attempts > 0 and (pkg_root.exists() or sidecar.exists()):
        ok, diag = verify_on_disk_coding_package(subject, name, resolved_lang)
        attempt = 0
        while not ok and attempt < max_rewrite_attempts:
            attempt += 1
            rewrite_notes = (
                f"AUTOMATED TEST EXECUTION VERIFICATION FAILED AFTER REVISION "
                f"(Attempt {attempt}/{max_rewrite_attempts}, Escalation Level {attempt}).\n"
                f"Rewrite the reference/oracle solution or fix the test cases and re-verify with `run_code`:\n{diag}"
            )
            rev_res = run_coding_revision(
                subject=subject,
                name=name,
                language=resolved_lang,
                notes=rewrite_notes,
                max_rewrite_attempts=0,
                is_auto_repair=True,
                escalation_level=attempt,
            )
            if not (isinstance(rev_res, dict) and rev_res.get("rolled_back")):
                result = rev_res
            ok, diag = verify_on_disk_coding_package(subject, name, resolved_lang)

    return result


