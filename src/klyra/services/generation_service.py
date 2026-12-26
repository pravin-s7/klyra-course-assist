"""Generation phase: create + review + solve a question paper with deterministic
verification, surgical auto-repair, model escalation, and quality reporting."""
from __future__ import annotations

from collections import Counter
import json
import re
from pathlib import Path
from typing import Any

_PLACEHOLDER_TOKEN_RE = re.compile(
    r"\b(?:Alice|Bob|Charlie|Dave|John\s+Doe|Jane\s+Doe|foo|bar|baz|qux|Widget\s+A|Company\s+X)\b",
    re.IGNORECASE,
)
_IMAGE_LINK_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
_FLAGGED_Q_RE = re.compile(r"\bQ(?:uestion\s+)?(\d+)\b", re.IGNORECASE)
_OPT_LETTER_RE = re.compile(r"(?<![A-Za-z0-9])\(([a-zA-Z])\)|(?<![A-Za-z0-9])([A-Za-z])(?=[.)\s,;/]|$)")


class GenerationInputError(ValueError):
    """Raised when the request doesn't have enough info to build a QP."""


def count_diagnostic_issues(diag_text: str) -> int:
    """Count bullet-prefixed issue entries returned by `verify_on_disk_qp`."""
    return sum(1 for line in (diag_text or "").splitlines() if line.lstrip().startswith("- "))


def extract_flagged_questions(diag_text: str) -> list[int]:
    """Extract sorted unique question numbers referenced in a diagnostic report."""
    nums = {int(m.group(1)) for m in _FLAGGED_Q_RE.finditer(diag_text or "")}
    return sorted(nums)


def _extract_option_letters(answer_text: str) -> list[str]:
    """Extract single option letters (a..z) from answer tokens like '(b)' or '(a), (c)'."""
    raw = (answer_text or "").strip()
    if not raw:
        return []
    # Strip connecting words like "and" / "or" when checking option-label expressions
    cleaned = re.sub(r"\b(?:and|or|option|options)\b", " ", raw, flags=re.IGNORECASE).strip()
    # Only interpret as option letters if the remaining text is compact label syntax
    if not re.fullmatch(r"[\sA-Za-z().,;/\-]+", cleaned):
        return []
    letters: list[str] = []
    for m in _OPT_LETTER_RE.finditer(cleaned):
        ch = (m.group(1) or m.group(2) or "").lower()
        if ch and ch not in letters:
            letters.append(ch)
    return letters


def _check_qp_and_ak_deterministically(
    *,
    subject: str,
    qp_model: Any,
    ak_model: Any | None,
    expected_type_counts: dict[str, int] | None = None,
    expected_num_questions: int | None = None,
    expected_pyq_similar: int | None = None,
    docs_root: Path | None = None,
) -> list[str]:
    """Run strict, LLM-independent structural checks on `QuestionPaperOutput` and `AnswerKeyOutput`."""
    from klyra.tools.image_tools import resolve_diagram_asset_path
    from klyra.utils.format_renderer import strip_option_prefix

    issues: list[str] = []
    questions = list(getattr(qp_model, "questions", []) or [])
    if not questions:
        return ["QP has 0 questions."]

    if expected_num_questions is not None and len(questions) != expected_num_questions:
        issues.append(
            f"Question count mismatch: requested={expected_num_questions}, actual={len(questions)}."
        )

    if expected_type_counts:
        actual_counts = Counter(str(q.question_type).upper() for q in questions)
        norm_expected = {k.upper(): int(v) for k, v in expected_type_counts.items() if int(v) > 0}
        if dict(actual_counts) != norm_expected:
            issues.append(
                f"Question type mix mismatch: requested={norm_expected}, actual={dict(actual_counts)}."
            )

    if expected_pyq_similar is not None and expected_pyq_similar > 0:
        actual_pyq = sum(1 for q in questions if getattr(q, "pyq_similar", False))
        if actual_pyq < expected_pyq_similar:
            issues.append(
                f"PYQ-similar count mismatch: requested>={expected_pyq_similar}, tagged={actual_pyq}."
            )

    q_nums = [int(q.question_number) for q in questions]
    if len(set(q_nums)) != len(q_nums):
        issues.append(f"Duplicate question_number values found in QP: {q_nums}.")

    marks_sum = sum(int(q.marks) for q in questions)
    total_marks = int(getattr(qp_model, "total_marks", 0) or 0)
    if total_marks > 0 and total_marks != marks_sum:
        issues.append(
            f"Total marks mismatch: header total_marks={total_marks}, sum(question.marks)={marks_sum}."
        )

    q_by_num = {int(q.question_number): q for q in questions}
    for q in questions:
        qn = q.question_number
        qtype = str(q.question_type).upper()
        stem = str(q.stem or "")

        if _PLACEHOLDER_TOKEN_RE.search(stem):
            match = _PLACEHOLDER_TOKEN_RE.search(stem)
            issues.append(
                f"Q{qn} contains forbidden placeholder token '{match.group(0)}' in stem."
                if match
                else f"Q{qn} contains forbidden placeholder token in stem."
            )

        if qtype in {"MCQ", "MSQ"}:
            raw_opts = [str(o or "") for o in (q.options or [])]
            cleaned_opts = [strip_option_prefix(o).lower() for o in raw_opts if strip_option_prefix(o)]
            if len(cleaned_opts) < 2:
                issues.append(f"Q{qn} ({qtype}) has fewer than 2 valid non-empty options.")
            elif len(set(cleaned_opts)) != len(cleaned_opts):
                issues.append(f"Q{qn} ({qtype}) contains duplicate option texts.")
            for opt in raw_opts:
                pm = _PLACEHOLDER_TOKEN_RE.search(opt)
                if pm:
                    issues.append(
                        f"Q{qn} option contains forbidden placeholder token '{pm.group(0)}'."
                    )
                    break

        diag_md = str(getattr(q, "diagram_markdown", "") or "")
        for img_m in _IMAGE_LINK_RE.finditer(diag_md):
            rel = img_m.group(1).strip()
            if rel.startswith(("http://", "https://", "data:")):
                continue
            resolved = resolve_diagram_asset_path(subject, rel, root=docs_root)
            if resolved is None:
                issues.append(f"Q{qn} references missing diagram asset '{rel}'.")
                continue
            meta_path = resolved.with_suffix(".meta.json")
            if meta_path.exists():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if meta.get("verified") is False:
                        issues.append(
                            f"Q{qn} embeds unverified diagram '{rel}'."
                        )
                except Exception:
                    issues.append(f"Q{qn} diagram metadata sidecar '{meta_path.name}' is unreadable.")

    if ak_model is not None:
        sols = list(getattr(ak_model, "solutions", []) or [])
        sol_by_num = {int(s.question_number): s for s in sols}
        missing = sorted(set(q_by_num) - set(sol_by_num))
        if missing:
            issues.append(
                "Answer key is missing solution(s) for question(s): "
                + ", ".join(f"Q{n}" for n in missing)
                + "."
            )
        extra = sorted(set(sol_by_num) - set(q_by_num))
        if extra:
            issues.append(
                "Answer key has extra solution(s) not present in QP: "
                + ", ".join(f"Q{n}" for n in extra)
                + "."
            )
        for qn, q in sorted(q_by_num.items()):
            sol = sol_by_num.get(qn)
            if sol is None:
                continue
            ans = str(sol.correct_answer or "").strip()
            deriv = str(sol.derivation or "").strip()
            qtype = str(q.question_type).upper()
            if not ans or not deriv:
                issues.append(f"Q{qn} answer key entry is missing correct_answer or derivation.")
                continue
            if qtype == "NAT" and not re.search(r"\d", ans):
                issues.append(f"Q{qn} (NAT) answer '{ans}' does not contain a numeric value.")
            elif qtype in {"MCQ", "MSQ"} and q.options:
                letters = _extract_option_letters(ans)
                max_letter = chr(ord("a") + len(q.options) - 1)
                valid_set = {chr(ord("a") + i) for i in range(len(q.options))}
                if qtype == "MCQ":
                    if len(letters) > 1:
                        issues.append(
                            f"Q{qn} (MCQ) answer '{ans}' selects multiple options {letters}."
                        )
                    elif len(letters) == 1 and letters[0] not in valid_set:
                        issues.append(
                            f"Q{qn} (MCQ) answer '{ans}' is out of range (valid: (a)-({max_letter}))."
                        )
                elif qtype == "MSQ" and letters:
                    bad = [ch for ch in letters if ch not in valid_set]
                    if bad:
                        issues.append(
                            f"Q{qn} (MSQ) answer '{ans}' contains out-of-range option(s) {bad} (valid: (a)-({max_letter}))."
                        )

    return issues


def verify_on_disk_qp(
    subject: str,
    qp_name: str,
    *,
    use_revised_only: bool = False,
    use_canonical_only: bool = False,
    expected_type_counts: dict[str, int] | None = None,
    expected_num_questions: int | None = None,
    expected_pyq_similar: int | None = None,
) -> tuple[bool, str]:
    """Inspect structured JSON sidecars and rendered Markdown for a generated QP.

    Never allows an LLM Finalizer `APPROVED` verdict to silence structured
    `DiscrepancyReportOutput` findings, `AnswerKeyOutput` `ambiguity_flag`s, or
    deterministic QP/answer-key/diagram checks.

    Returns ``(is_ready, diagnostic_report)``.
    """
    from klyra.models.task_outputs import (
        AnswerKeyOutput,
        DiscrepancyReportOutput,
        FinalReviewSummaryOutput,
        QuestionPaperOutput,
    )
    from klyra.services.skill_service import load_subject_skill
    from klyra.utils import fs
    from klyra.utils.format_renderer import verify_rendered_markdown

    slug = fs.slugify(qp_name)
    gen_dir = fs.generated_dir(subject)
    issues: list[str] = []

    def _pick(rev_name: str, orig_name: str):
        if use_revised_only:
            return gen_dir / rev_name
        if use_canonical_only:
            return gen_dir / orig_name
        rev_path = gen_dir / rev_name
        return rev_path if rev_path.exists() else (gen_dir / orig_name)

    # 1. Check FinalReviewSummaryOutput
    final_json = _pick(f"{slug}-final-summary-revised.json", f"{slug}-final-summary.json")
    if final_json.exists():
        try:
            summary = FinalReviewSummaryOutput.model_validate_json(
                final_json.read_text(encoding="utf-8")
            )
            if summary.overall_verdict == "NEEDS_REVISION":
                for v in summary.verdicts:
                    if v.verdict == "NEEDS_REVISION":
                        issues.append(
                            f"Q{v.question_number} flagged NEEDS_REVISION: {v.rationale}"
                            + (f" (Fix: {v.required_change})" if v.required_change else "")
                        )
                for item in summary.consolidated_action_items:
                    if item and item not in issues:
                        issues.append(f"Action item: {item}")
                if not issues:
                    issues.append("Final review summary marked overall_verdict as NEEDS_REVISION.")
        except Exception as exc:
            issues.append(f"Invalid final-summary JSON ({final_json.name}): {exc}")

    # 2. Check DiscrepancyReportOutput (NEVER skipped even if Finalizer said APPROVED)
    disc_json = _pick(f"{slug}-discrepancy-report-revised.json", f"{slug}-discrepancy-report.json")
    if disc_json.exists():
        try:
            disc = DiscrepancyReportOutput.model_validate_json(
                disc_json.read_text(encoding="utf-8")
            )
            if not disc.mix_compliance.is_compliant:
                issues.append(
                    f"Question type mix mismatch: requested={disc.mix_compliance.requested_mix}, "
                    f"actual={disc.mix_compliance.actual_mix}"
                )
            for qr in disc.question_reviews:
                if qr.status == "DISCREPANCY":
                    detail = "; ".join(qr.issues) if qr.issues else "Discrepancy flagged"
                    fix = f" (Suggested fix: {qr.suggested_fix})" if qr.suggested_fix else ""
                    issues.append(f"Q{qr.question_number} discrepancy: {detail}{fix}")
        except Exception as exc:
            issues.append(f"Invalid discrepancy-report JSON ({disc_json.name}): {exc}")

    # 3. Check AnswerKeyOutput (NEVER skipped even if Finalizer said APPROVED)
    ak_json = _pick(f"{slug}-answer-key-revised.json", f"{slug}-answer-key.json")
    ak_model = None
    if ak_json.exists():
        try:
            ak_model = AnswerKeyOutput.model_validate_json(
                ak_json.read_text(encoding="utf-8")
            )
            for sol in ak_model.solutions:
                flag = (sol.ambiguity_flag or "").strip()
                if flag and flag.lower() not in {"none", "n/a", "no", "null", "ok"}:
                    issues.append(f"Q{sol.question_number} solver ambiguity flag: {flag}")
                if not (sol.correct_answer or "").strip():
                    issues.append(f"Q{sol.question_number} has an empty correct_answer in the answer key.")
        except Exception as exc:
            issues.append(f"Invalid answer-key JSON ({ak_json.name}): {exc}")

    # 4. Check rendered QP markdown format + deterministic QP/AK structural checks
    qp_md = _pick(f"{slug}-qp-revised.md", f"{slug}-qp.md")
    qp_json = _pick(f"{slug}-qp-revised.json", f"{slug}-qp.json")
    qp_model = None
    if qp_json.exists():
        try:
            qp_model = QuestionPaperOutput.model_validate_json(
                qp_json.read_text(encoding="utf-8")
            )
        except Exception as exc:
            issues.append(f"Invalid qp JSON ({qp_json.name}): {exc}")

    if qp_model is not None:
        if qp_md.exists():
            skill = load_subject_skill(subject)
            fmt_errors = verify_rendered_markdown(
                qp_md.read_text(encoding="utf-8"), qp_model, skill
            )
            issues.extend(f"QP format violation: {err}" for err in fmt_errors)
        det_issues = _check_qp_and_ak_deterministically(
            subject=subject,
            qp_model=qp_model,
            ak_model=ak_model,
            expected_type_counts=expected_type_counts,
            expected_num_questions=expected_num_questions,
            expected_pyq_similar=expected_pyq_similar,
        )
        issues.extend(det_issues)

    if issues:
        return False, "\n".join(f"- {i}" for i in issues)
    return True, f"Question paper '{slug}' passed all review, solver, deterministic, and format checks."


def _write_qp_quality_report(
    *,
    subject: str,
    slug: str,
    ready: bool,
    diagnostics: str,
    attempts_used: int,
    rolled_back_attempts: list[int],
    escalations: list[int],
) -> None:
    from klyra.utils import fs

    report_path = fs.generated_dir(subject) / f"{slug}-quality-report.json"
    payload = {
        "subject": subject,
        "qp_name": slug,
        "ready": ready,
        "needs_human_review": not ready,
        "issues_remaining": 0 if ready else count_diagnostic_issues(diagnostics),
        "flagged_questions": [] if ready else extract_flagged_questions(diagnostics),
        "attempts_used": attempts_used,
        "rolled_back_attempts": rolled_back_attempts,
        "escalation_levels_used": escalations,
        "diagnostics": diagnostics,
    }
    report_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def run_generation(
    subject: str,
    qp_name: str,
    scope: str,
    difficulty: str,
    source: str | None = None,
    pyq_similar: int = 0,
    concepts: str | None = None,
    type_counts: str | None = None,
    types: str | None = None,
    num_questions: int | None = None,
    notes: str | None = None,
    max_rewrite_attempts: int = 2,
) -> Any:
    from klyra.crews.generation_crew.generation_crew import GenerationCrew
    from klyra.services.revision_service import run_revision
    from klyra.services.skill_service import build_skill_prompt_inputs, load_subject_skill
    from klyra.utils import fs

    fs.check_subject_exists(subject)
    from klyra.utils.parsing import parse_type_counts, parse_week_scope

    skill = load_subject_skill(subject)
    expected_counts: dict[str, int] | None = None
    if type_counts and type_counts.strip().lower() == "default":
        counts = parse_type_counts(skill.default_type_counts)
        expected_counts = dict(counts)
        question_types = ", ".join(f"{qtype} x{count}" for qtype, count in counts.items())
        resolved_num_questions = sum(counts.values())
    elif type_counts:
        counts = parse_type_counts(type_counts)
        expected_counts = dict(counts)
        question_types = ", ".join(f"{qtype} x{count}" for qtype, count in counts.items())
        resolved_num_questions = sum(counts.values())
    elif types and num_questions:
        question_types = types
        resolved_num_questions = num_questions
    else:
        raise GenerationInputError(
            "generate needs either type_counts (e.g. 'MCQ:5,MSQ:3,NAT:2') or both types and num_questions."
        )

    if not fs.subject_dir(subject).exists():
        raise GenerationInputError(f"Subject '{subject}' does not exist in docs/. Please run ingest first.")

    slug = fs.slugify(qp_name)
    gen_dir = fs.generated_dir(subject)
    gen_dir.mkdir(parents=True, exist_ok=True)
    # Remove any stale `-revised.{md,json}` sidecars left over from an earlier run
    # under the same `qp_name` so `verify_on_disk_qp` evaluates the fresh paper.
    for rev_stem in (
        f"{slug}-qp-revised",
        f"{slug}-answer-key-revised",
        f"{slug}-discrepancy-report-revised",
        f"{slug}-final-summary-revised",
    ):
        for ext in (".md", ".json"):
            (gen_dir / f"{rev_stem}{ext}").unlink(missing_ok=True)
    inputs = {
        "subject": subject,
        "qp_name": slug,
        "syllabus_scope": parse_week_scope(scope),
        "source_filter": source or "any",
        "difficulty": difficulty,
        "pyq_similar_count": pyq_similar,
        "concepts": concepts or "any",
        "question_types": question_types,
        "num_questions": resolved_num_questions,
        "notes": notes or "(none)",
        **build_skill_prompt_inputs(subject),
    }
    with fs.crewai_storage_context(f".db/{subject}"):
        result = GenerationCrew().crew().kickoff(inputs=inputs)

    # Validation: Ensure the generation didn't fail due to empty context
    qp_file = fs.generated_dir(subject) / f"{slug}-qp.md"
    if qp_file.exists() and len(qp_file.read_text().strip()) < 150:
        raise GenerationInputError(
            f"Generation failed: The generated file is suspiciously short. "
            f"This usually means the vector store returned no context for the requested scope ({scope}). "
            f"Please ensure you have ingested content for this scope before generating."
        )

    # Post-generation self-healing loop with surgical directives, model escalation,
    # and best-version rollback on regression.
    ok, diag = verify_on_disk_qp(
        subject,
        qp_name,
        expected_type_counts=expected_counts,
        expected_num_questions=resolved_num_questions,
        expected_pyq_similar=pyq_similar,
    )
    attempts_used = 0
    rolled_back: list[int] = []
    escalations: list[int] = []

    while not ok and attempts_used < max_rewrite_attempts:
        attempts_used += 1
        escalations.append(attempts_used)
        flagged = extract_flagged_questions(diag)
        surgical_hint = (
            f"SURGICAL PATCH MODE: Modify ONLY question(s) {', '.join(f'Q{n}' for n in flagged)} "
            "(plus any missing/extra mix items) and leave every other question EXACTLY verbatim.\n"
            if flagged
            else ""
        )
        rewrite_notes = (
            f"AUTOMATED REVIEW / SOLVER / DETERMINISTIC VERIFICATION FLAGGED ISSUES "
            f"(Attempt {attempts_used}/{max_rewrite_attempts}, Escalation Level {attempts_used}).\n"
            f"{surgical_hint}"
            f"Fix every flagged issue below while preserving all compliant questions and the subject's format:\n{diag}"
        )
        rev_res = run_revision(
            subject=subject,
            qp_name=qp_name,
            notes=rewrite_notes,
            is_auto_repair=True,
            escalation_level=attempts_used,
            expected_type_counts=expected_counts,
            expected_num_questions=resolved_num_questions,
            expected_pyq_similar=pyq_similar,
        )
        if isinstance(rev_res, dict) and rev_res.get("rolled_back"):
            rolled_back.append(attempts_used)
        else:
            result = rev_res
        ok, diag = verify_on_disk_qp(
            subject,
            qp_name,
            expected_type_counts=expected_counts,
            expected_num_questions=resolved_num_questions,
            expected_pyq_similar=pyq_similar,
        )

    _write_qp_quality_report(
        subject=subject,
        slug=slug,
        ready=ok,
        diagnostics=diag,
        attempts_used=attempts_used,
        rolled_back_attempts=rolled_back,
        escalations=escalations,
    )
    return result
