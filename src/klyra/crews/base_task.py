"""Custom CrewAI Task subclass (`KlyraTask`) for structured + subject-formatted outputs."""
from __future__ import annotations

import contextvars
from pathlib import Path
from typing import Any

from crewai import Task
from pydantic import BaseModel, PrivateAttr

from klyra.services.skill_service import build_skill_prompt_inputs, load_subject_skill
from klyra.utils.format_renderer import render_task_output_markdown, save_dual_output

_ACTIVE_CREW_INPUTS: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "_ACTIVE_CREW_INPUTS", default=None
)


def get_active_crew_inputs() -> dict[str, Any]:
    """Return the active crew inputs dictionary for the current task execution."""
    ctx = _ACTIVE_CREW_INPUTS.get()
    if ctx:
        return dict(ctx)
    return {}


def set_active_crew_inputs(inputs: dict[str, Any]) -> None:
    """Set the active crew inputs dictionary for the current execution context."""
    copied = dict(inputs or {})
    _ACTIVE_CREW_INPUTS.set(copied)


def _infer_subject_from_path(output_file: str | None) -> str:
    if not output_file:
        return ""
    parts = Path(output_file).parts
    # Expected pattern: docs/<subject>/generated/...
    for idx, part in enumerate(parts):
        if part == "docs" and idx + 1 < len(parts):
            return parts[idx + 1]
    return ""


class KlyraTask(Task):
    """CrewAI `Task` subclass that persists both structured JSON (`.json`) and
    per-subject formatted Markdown (`.md`) when `output_pydantic` is configured.
    """

    guardrail_max_retries: int = 3
    _crew_inputs: dict[str, Any] = PrivateAttr(default_factory=dict)
    _orig_guardrail: Any = PrivateAttr(default=None)
    _guardrail_wrapped: bool = PrivateAttr(default=False)

    def interpolate_inputs_and_add_conversation_history(
        self, inputs: dict[str, Any]
    ) -> None:
        import re

        merged = dict(inputs or {})
        subj = str(merged.get("subject") or _infer_subject_from_path(self.output_file) or "general")
        try:
            skill_inputs = build_skill_prompt_inputs(subj)
            for k, v in skill_inputs.items():
                merged.setdefault(k, v)
        except Exception:
            for k in (
                "subject_skill_rules",
                "subject_diagram_rules",
                "subject_qp_format",
                "subject_answer_key_format",
                "subject_coding_format",
                "subject_teaching_format",
            ):
                merged.setdefault(k, "")

        # Guard against literal `{identifier}` tokens (e.g. LaTeX `\begin{checkboxes}`
        # or C/pseudocode blocks) in task descriptions/expected_output/agent fields
        # crashing CrewAI's `interpolate_only` when they aren't input variables.
        texts_to_scan = [self.description or "", self.expected_output or ""]
        if self.agent is not None:
            texts_to_scan.extend(
                [
                    getattr(self.agent, "role", "") or "",
                    getattr(self.agent, "goal", "") or "",
                    getattr(self.agent, "backstory", "") or "",
                ]
            )
        for text_block in texts_to_scan:
            for ident in re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", text_block):
                merged.setdefault(ident, f"{{{ident}}}")

        if isinstance(inputs, dict):
            for k, v in merged.items():
                inputs.setdefault(k, v)

        self._crew_inputs = merged
        set_active_crew_inputs(self._crew_inputs)

        # Ensure async_execution=True worker threads inherit this task's crew inputs & log streamer
        if self.guardrail is not None and not self._guardrail_wrapped:
            orig_guardrail = self.guardrail
            self._orig_guardrail = orig_guardrail
            task_ref = self
            try:
                from klyra.voice.tool_executor import _ACTIVE_LOG_STREAMER

                captured_streamer = _ACTIVE_LOG_STREAMER.get()
            except Exception:
                captured_streamer = None

            def _bound_guardrail(result: Any) -> tuple[bool, Any]:
                token = _ACTIVE_CREW_INPUTS.set(dict(task_ref._crew_inputs))
                stream_token = None
                if captured_streamer is not None:
                    try:
                        from klyra.voice.tool_executor import _ACTIVE_LOG_STREAMER

                        stream_token = _ACTIVE_LOG_STREAMER.set(captured_streamer)
                    except Exception:
                        stream_token = None
                try:
                    return orig_guardrail(result)
                finally:
                    if stream_token is not None:
                        try:
                            from klyra.voice.tool_executor import _ACTIVE_LOG_STREAMER

                            _ACTIVE_LOG_STREAMER.reset(stream_token)
                        except Exception:
                            pass
                    _ACTIVE_CREW_INPUTS.reset(token)

            self.guardrail = _bound_guardrail
            self._guardrail_wrapped = True

        super().interpolate_inputs_and_add_conversation_history(merged)

    def _resolve_subject(self, model: BaseModel | None = None) -> str:
        subj = (
            self._crew_inputs.get("subject")
            or get_active_crew_inputs().get("subject")
            or (getattr(model, "subject", "") if model is not None else "")
            or _infer_subject_from_path(self.output_file)
            or "general"
        )
        return str(subj)

    def _save_file(self, result: dict[str, Any] | str | Any) -> None:
        """Save structured `.json` sidecar and rendered subject-specific `.md`."""
        if self.output_file is None:
            raise ValueError("output_file is not set.")

        pydantic_model: BaseModel | None = None
        if self.output is not None and isinstance(self.output.pydantic, BaseModel):
            pydantic_model = self.output.pydantic
        elif isinstance(result, BaseModel):
            pydantic_model = result
        elif self.output_pydantic is not None and isinstance(result, str):
            try:
                pydantic_model = self.output_pydantic.model_validate_json(result)
            except Exception:
                pydantic_model = None

        out_path = Path(self.output_file).expanduser().resolve()

        if pydantic_model is not None and out_path.suffix.lower() == ".md":
            subj = self._resolve_subject(pydantic_model)
            try:
                skill = load_subject_skill(subj)
            except Exception:
                skill = None

            context_md, _ = save_dual_output(
                pydantic_model, out_path, subject=subj, skill=skill
            )
            if self.output is not None:
                self.output.raw = context_md
                self.output.pydantic = pydantic_model
            return

        super()._save_file(result)
