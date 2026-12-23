"""Automated evaluation harness for Klyra retrieval, exam paper, and coding quality."""
from klyra.eval.harness import (
    CodingEvalCase,
    EvalSuiteReport,
    QPEvalCase,
    RetrievalEvalCase,
    compute_mrr,
    compute_recall_at_k,
    run_eval_suite,
)

__all__ = [
    "RetrievalEvalCase",
    "QPEvalCase",
    "CodingEvalCase",
    "EvalSuiteReport",
    "compute_recall_at_k",
    "compute_mrr",
    "run_eval_suite",
]
