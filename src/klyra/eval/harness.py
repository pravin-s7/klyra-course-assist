"""Golden evaluation harness measuring retrieval quality, deterministic QP quality,
and coding verification/strength metrics without requiring human proofreading."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(frozen=True)
class RetrievalEvalCase:
    name: str
    query: str
    relevant_ids: frozenset[str]
    k: int = 5


@dataclass(frozen=True)
class QPEvalCase:
    name: str
    subject: str
    qp_model: Any
    ak_model: Any | None = None
    expected_type_counts: dict[str, int] | None = None
    expected_num_questions: int | None = None
    expected_pyq_similar: int | None = None


@dataclass(frozen=True)
class CodingEvalCase:
    name: str
    validation_output: Any
    require_differential: bool = False


@dataclass
class EvalSuiteReport:
    overall_passed: bool
    retrieval_metrics: dict[str, float] = field(default_factory=dict)
    qp_metrics: dict[str, float] = field(default_factory=dict)
    coding_metrics: dict[str, float] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_passed": self.overall_passed,
            "retrieval_metrics": self.retrieval_metrics,
            "qp_metrics": self.qp_metrics,
            "coding_metrics": self.coding_metrics,
            "failures": self.failures,
        }


def compute_recall_at_k(retrieved_ids: list[str], relevant_ids: set[str] | frozenset[str], k: int) -> float:
    """Fraction of ground-truth relevant IDs present in the top-`k` retrieved results."""
    if not relevant_ids:
        return 1.0
    top_k = set(retrieved_ids[: max(0, k)])
    return len(top_k & set(relevant_ids)) / len(relevant_ids)


def compute_mrr(retrieved_ids: list[str], relevant_ids: set[str] | frozenset[str]) -> float:
    """Reciprocal rank of the first relevant result (0.0 if none found)."""
    if not relevant_ids:
        return 1.0
    rel = set(relevant_ids)
    for rank, doc_id in enumerate(retrieved_ids, start=1):
        if doc_id in rel:
            return 1.0 / rank
    return 0.0


def run_eval_suite(
    *,
    retrieval_cases: list[RetrievalEvalCase] | None = None,
    retrieve_fn: Callable[[str, int], list[str]] | None = None,
    qp_cases: list[QPEvalCase] | None = None,
    coding_cases: list[CodingEvalCase] | None = None,
    min_recall_at_k: float = 0.8,
    min_mrr: float = 0.6,
    min_qp_pass_rate: float = 1.0,
    min_coding_pass_rate: float = 1.0,
) -> EvalSuiteReport:
    """Evaluate retrieval, QP generation, and coding validation quality against thresholds."""
    failures: list[str] = []
    retrieval_metrics: dict[str, float] = {}
    qp_metrics: dict[str, float] = {}
    coding_metrics: dict[str, float] = {}

    if retrieval_cases and retrieve_fn is not None:
        recalls: list[float] = []
        mrrs: list[float] = []
        for case in retrieval_cases:
            got_ids = retrieve_fn(case.query, case.k)
            r = compute_recall_at_k(got_ids, case.relevant_ids, case.k)
            m = compute_mrr(got_ids, case.relevant_ids)
            recalls.append(r)
            mrrs.append(m)
            if r < min_recall_at_k:
                failures.append(
                    f"[retrieval:{case.name}] Recall@{case.k}={r:.3f} < {min_recall_at_k:.3f}"
                )
        avg_recall = sum(recalls) / len(recalls)
        avg_mrr = sum(mrrs) / len(mrrs)
        retrieval_metrics = {
            "cases": float(len(retrieval_cases)),
            "mean_recall_at_k": round(avg_recall, 4),
            "mrr": round(avg_mrr, 4),
        }
        if avg_mrr < min_mrr:
            failures.append(f"[retrieval] MRR={avg_mrr:.3f} < {min_mrr:.3f}")

    if qp_cases:
        from klyra.services.generation_service import _check_qp_and_ak_deterministically

        passed = 0
        for case in qp_cases:
            issues = _check_qp_and_ak_deterministically(
                subject=case.subject,
                qp_model=case.qp_model,
                ak_model=case.ak_model,
                expected_type_counts=case.expected_type_counts,
                expected_num_questions=case.expected_num_questions,
                expected_pyq_similar=case.expected_pyq_similar,
            )
            if not issues:
                passed += 1
            else:
                failures.append(f"[qp:{case.name}] {'; '.join(issues)}")
        rate = passed / len(qp_cases)
        qp_metrics = {
            "cases": float(len(qp_cases)),
            "pass_rate": round(rate, 4),
        }
        if rate < min_qp_pass_rate:
            failures.append(f"[qp] pass_rate={rate:.3f} < {min_qp_pass_rate:.3f}")

    if coding_cases:
        from klyra.utils.coding_verifier import validate_test_suite_strength

        exec_ok = 0
        diff_ok = 0
        strength_ok = 0
        passed = 0
        for case in coding_cases:
            vps = list(getattr(case.validation_output, "validated_problems", []) or [])
            case_issues: list[str] = []
            if not vps:
                case_issues.append("0 validated_problems")
            else:
                all_exec = all(bool(getattr(vp, "execution_verified", False)) for vp in vps)
                all_diff = all(bool(getattr(vp, "differential_verified", False)) for vp in vps)
                weak: list[str] = []
                for vp in vps:
                    weak.extend(validate_test_suite_strength(vp.public_tests, vp.private_tests))
                if all_exec:
                    exec_ok += 1
                else:
                    case_issues.append("execution_verified=False")
                if all_diff:
                    diff_ok += 1
                elif case.require_differential:
                    case_issues.append("differential_verified=False")
                if not weak:
                    strength_ok += 1
                else:
                    case_issues.extend(weak)
            if not case_issues:
                passed += 1
            else:
                failures.append(f"[coding:{case.name}] {'; '.join(case_issues)}")
        n = len(coding_cases)
        rate = passed / n
        coding_metrics = {
            "cases": float(n),
            "pass_rate": round(rate, 4),
            "execution_verified_rate": round(exec_ok / n, 4),
            "differential_verified_rate": round(diff_ok / n, 4),
            "strength_pass_rate": round(strength_ok / n, 4),
        }
        if rate < min_coding_pass_rate:
            failures.append(f"[coding] pass_rate={rate:.3f} < {min_coding_pass_rate:.3f}")

    return EvalSuiteReport(
        overall_passed=not failures,
        retrieval_metrics=retrieval_metrics,
        qp_metrics=qp_metrics,
        coding_metrics=coding_metrics,
        failures=failures,
    )
