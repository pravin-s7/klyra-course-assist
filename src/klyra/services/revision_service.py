"""Revision: fix a generated QP's flagged issues (plus optional manual edits)
with model escalation and best-version rollback for automated repair passes."""
from __future__ import annotations

import logging
import shutil
from typing import Any

logger = logging.getLogger(__name__)

_QP_COMPANION_PAIRS = (
    ("qp", "qp-revised"),
    ("answer-key", "answer-key-revised"),
    ("discrepancy-report", "discrepancy-report-revised"),
    ("final-summary", "final-summary-revised"),
)


def run_revision(
    subject: str,
    qp_name: str,
    notes: str | None = None,
    *,
    is_auto_repair: bool = False,
    escalation_level: int = 0,
    expected_type_counts: dict[str, int] | None = None,
    expected_num_questions: int | None = None,
    expected_pyq_similar: int | None = None,
) -> Any:
    from klyra.crews.revision_crew.revision_crew import RevisionCrew
    from klyra.llm_config import llm_escalation_context
    from klyra.services.generation_service import (
        count_diagnostic_issues,
        verify_on_disk_qp,
    )
    from klyra.services.skill_service import build_skill_prompt_inputs
    from klyra.utils import fs

    fs.check_subject_exists(subject)

    slug = fs.slugify(qp_name)
    generated = fs.generated_dir(subject)

    def _read(suffix: str) -> str:
        path = generated / f"{slug}-{suffix}.md"
        if not path.exists():
            return f"(no {suffix} file found at {path})"
        return path.read_text()

    before_ok, before_diag = verify_on_disk_qp(
        subject,
        qp_name,
        use_canonical_only=True,
        expected_type_counts=expected_type_counts,
        expected_num_questions=expected_num_questions,
        expected_pyq_similar=expected_pyq_similar,
    )
    before_issues = 0 if before_ok else count_diagnostic_issues(before_diag)

    inputs = {
        "subject": subject,
        "qp_name": slug,
        "qp_content": _read("qp"),
        "discrepancy_content": _read("discrepancy-report"),
        "answer_key_content": _read("answer-key"),
        "final_summary_content": _read("final-summary"),
        "manual_instructions": notes or "(none - just fix what the automated review flagged)",
        **build_skill_prompt_inputs(subject),
    }

    with fs.crewai_storage_context(f".memories/{subject}/{slug}"):
        with llm_escalation_context(escalation_level):
            result = RevisionCrew().crew().kickoff(inputs=inputs)

    # Score candidate revised output before promoting over canonical files
    after_ok, after_diag = verify_on_disk_qp(
        subject,
        qp_name,
        use_revised_only=True,
        expected_type_counts=expected_type_counts,
        expected_num_questions=expected_num_questions,
        expected_pyq_similar=expected_pyq_similar,
    )
    after_issues = 0 if after_ok else count_diagnostic_issues(after_diag)

    should_rollback = (
        is_auto_repair
        and not after_ok
        and (before_ok or after_issues >= before_issues)
    )
    if should_rollback:
        logger.warning(
            "Rolling back auto-repair revision for %s/%s (issues %d -> %d; escalation=%d).",
            subject,
            slug,
            before_issues,
            after_issues,
            escalation_level,
        )
        for _base, revised in _QP_COMPANION_PAIRS:
            for ext in (".md", ".json"):
                rev_path = generated / f"{slug}-{revised}{ext}"
                if rev_path.exists():
                    rev_path.unlink(missing_ok=True)
        return {
            "rolled_back": True,
            "before_issues": before_issues,
            "after_issues": after_issues,
            "diagnostics": after_diag,
        }

    if not after_ok and not is_auto_repair and after_issues > before_issues:
        logger.warning(
            "Manual revision for %s/%s increased diagnostic issues (%d -> %d); applying as requested.",
            subject,
            slug,
            before_issues,
            after_issues,
        )

    # Promote verified/improved revised companion files (.md and .json) to canonical paths
    for base, revised in _QP_COMPANION_PAIRS:
        for ext in (".md", ".json"):
            rev_path = generated / f"{slug}-{revised}{ext}"
            base_path = generated / f"{slug}-{base}{ext}"
            if rev_path.exists():
                shutil.copy2(rev_path, base_path)

    return result
