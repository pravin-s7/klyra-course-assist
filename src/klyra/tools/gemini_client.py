"""Direct Gemini calls for multimodal document understanding.

Deliberately independent of whichever LLM powers a CrewAI agent's own
reasoning loop: this module is called directly by document_parser_tool so
parsing quality never depends on how the orchestrating agent is configured.

Rate-limiting and retry logic is provided by ``klyra.core.retry``.
"""
from __future__ import annotations

import os
from functools import lru_cache

from klyra.core.retry import Throttle, call_with_retry, sdk_retry_options


class GeminiNotConfiguredError(RuntimeError):
    """Raised when GEMINI_API_KEY / GOOGLE_API_KEY is not set."""


# Module-level throttle — shared across all callers in this process.
_throttle = Throttle(
    float(os.environ.get("KLYRA_PARSER_MIN_INTERVAL_SECONDS", "5"))
)


@lru_cache(maxsize=1)
def _client():
    from google import genai

    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise GeminiNotConfiguredError(
            "Set GEMINI_API_KEY (or GOOGLE_API_KEY) to parse pdf/ppt/doc/docx "
            "files with Gemini's multimodal understanding."
        )
    # Keep the SDK's own internal retry budget small (our call_with_retry
    # is the outer retry loop that actually respects Google's suggested
    # backoff) so one file can't silently eat minutes before we even get
    # a chance to throttle/retry it ourselves.
    http_opts = sdk_retry_options(retry_attempts=2)
    http_opts["retry_options"]["initial_delay"] = 1.0
    http_opts["retry_options"]["max_delay"] = 10.0
    return genai.Client(
        api_key=api_key,
        http_options=http_opts,
    )


def _split_pdf_page_ranges(total_pages: int, batch_size: int) -> list[tuple[int, int]]:
    """Return inclusive 1-based `(start_page, end_page)` ranges covering `1..total_pages`."""
    if total_pages <= 0:
        return []
    step = max(1, int(batch_size))
    return [
        (start, min(total_pages, start + step - 1))
        for start in range(1, total_pages + 1, step)
    ]


def _slice_pdf_pages(pdf_bytes: bytes, start_page: int, end_page: int) -> tuple[bytes, int]:
    """Extract 1-based inclusive `[start_page, end_page]` into a sub-PDF.

    Returns ``(sub_pdf_bytes, total_pages)``. Uses PyMuPDF when available,
    falling back to ``pypdf``.
    """
    try:
        import pymupdf

        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as src:
            total = len(src)
            if total == 0:
                return pdf_bytes, 0
            if start_page == 1 and end_page >= total:
                return pdf_bytes, total
            with pymupdf.open() as dst:
                dst.insert_pdf(src, from_page=start_page - 1, to_page=min(end_page, total) - 1)
                return dst.tobytes(), total
    except ImportError:
        from io import BytesIO

        from pypdf import PdfReader, PdfWriter

        reader = PdfReader(BytesIO(pdf_bytes))
        total = len(reader.pages)
        if total == 0:
            return pdf_bytes, 0
        if start_page == 1 and end_page >= total:
            return pdf_bytes, total
        writer = PdfWriter()
        for page_idx in range(start_page - 1, min(end_page, total)):
            writer.add_page(reader.pages[page_idx])
        buf = BytesIO()
        writer.write(buf)
        return buf.getvalue(), total


def _pdf_page_count(pdf_bytes: bytes) -> int:
    try:
        import pymupdf

        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as src:
            return len(src)
    except Exception:
        try:
            from io import BytesIO

            from pypdf import PdfReader

            return len(PdfReader(BytesIO(pdf_bytes)).pages)
        except Exception:
            return 0


def describe_document(
    file_bytes: bytes,
    mime_type: str,
    source_name: str,
    *,
    pages_per_batch: int | None = None,
) -> str:
    """Send a PDF (in page batches with explicit `[[PAGE N]]` markers) or image
    to Gemini and return normalized text, with faithful inline descriptions of
    any images/diagrams/charts it contains. Retries on transient 429/503 errors."""
    from google.genai import types
    from klyra.llm_config import (
        DEFAULT_PARSER_MODEL,
        resolve_model_name,
        resolve_thinking_budget,
    )

    model = resolve_model_name(
        "KLYRA_PARSER_MODEL",
        "KLYRA_MODEL",
        "KLYRA_LLM_MODEL",
        default=DEFAULT_PARSER_MODEL,
    )
    gen_config: dict = {"max_output_tokens": 65536, "temperature": 0.0}
    thinking_budget = resolve_thinking_budget("KLYRA_PARSER_THINKING_BUDGET")
    if thinking_budget is not None:
        gen_config["thinking_config"] = {"thinking_budget": thinking_budget}

    def _call_single(payload_bytes: bytes, payload_mime: str, prompt: str) -> str:
        def _call():
            return _client().models.generate_content(
                model=model,
                contents=[
                    types.Part.from_bytes(data=payload_bytes, mime_type=payload_mime),
                    prompt,
                ],
                config=gen_config,
            )

        response = call_with_retry(_call, throttle_fn=_throttle.wait)
        return response.text or ""

    if mime_type == "application/pdf":
        if pages_per_batch is None:
            try:
                pages_per_batch = int(os.environ.get("KLYRA_PARSER_PAGES_PER_BATCH", "8"))
            except ValueError:
                pages_per_batch = 8
        total_pages = _pdf_page_count(file_bytes)
        ranges = _split_pdf_page_ranges(total_pages, pages_per_batch)
        if ranges:
            page_outputs: list[str] = []
            for start_p, end_p in ranges:
                try:
                    sub_bytes, _ = _slice_pdf_pages(file_bytes, start_p, end_p)
                except Exception:
                    sub_bytes = file_bytes
                    start_p, end_p = 1, total_pages
                prompt = (
                    f"This is a course document ('{source_name}'), covering original pages "
                    f"{start_p} through {end_p} (inclusive). Start EVERY page's content on its "
                    f"own line with the exact marker `[[PAGE N]]` using the original page number "
                    f"(starting at `[[PAGE {start_p}]]` and ending at `[[PAGE {end_p}]]`). "
                    "Extract all text content verbatim, in reading order. For every image, diagram, "
                    "chart, or figure on a page, insert a faithful plain-text description of what "
                    "it shows, written as '[Figure: ...]', inline where it appears under that "
                    "page's marker. Never summarize, omit, or alter technical content."
                )
                chunk_text = _call_single(sub_bytes, "application/pdf", prompt).strip()
                if chunk_text:
                    if "[[PAGE " not in chunk_text:
                        chunk_text = f"[[PAGE {start_p}]]\n{chunk_text}"
                    page_outputs.append(chunk_text)
                if start_p == 1 and end_p == total_pages:
                    break
            return "\n\n".join(page_outputs)

    prompt = (
        f"This is a course document ('{source_name}'). Extract all text "
        "content verbatim, in reading order. For every image, diagram, "
        "chart, or figure, insert a faithful plain-text description of what "
        "it shows, written as '[Figure: ...]', inline where it appears. "
        "Never summarize, omit, or alter technical content."
    )
    text = _call_single(file_bytes, mime_type, prompt)
    if mime_type.startswith("image/") and text.strip() and "[[PAGE " not in text:
        return f"[[PAGE 1]]\n{text.strip()}"
    return text
