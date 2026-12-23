"""Persist extracted diagrams and let the QP Creation Agent find/embed them.

Captions come from the "[Figure: ...]" descriptions the Document Parsing
Agent's Gemini call already produces inline in the normalized text (see
gemini_client.py's prompt) - reusing that means indexing images costs zero
extra Gemini calls.
"""
from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Type

from crewai.tools import BaseTool
from pydantic import BaseModel, Field

from klyra.tools import vector_store
from klyra.tools.image_extraction import ExtractedImage
from klyra.utils import fs

_FIGURE_RE = re.compile(r"\[Figure:([^\]]*)\]")
_PAGE_MARKER_RE = re.compile(r"\[\[PAGE\s+(\d+)\]\]", re.IGNORECASE)


def _figure_captions(text: str) -> list[str]:
    return [m.group(1).strip() for m in _FIGURE_RE.finditer(text) if m.group(1).strip()]


def parse_captions_by_page(parsed_text: str) -> dict[int, list[str]]:
    """Extract `[Figure: ...]` captions grouped by their preceding `[[PAGE N]]` marker."""
    markers = list(_PAGE_MARKER_RE.finditer(parsed_text or ""))
    if not markers:
        return {}
    by_page: dict[int, list[str]] = {}
    for idx, marker in enumerate(markers):
        page_num = int(marker.group(1))
        start = marker.end()
        end = markers[idx + 1].start() if idx + 1 < len(markers) else len(parsed_text)
        captions = _figure_captions(parsed_text[start:end])
        if captions:
            by_page.setdefault(page_num, []).extend(captions)
    return by_page


def save_and_index_images(
    subject: str,
    source_file: str,
    week: int | None,
    images: list[ExtractedImage],
    parsed_text: str,
) -> int:
    """Writes extracted images to docs/<subject>/.assets/<source-slug>/ and
    indexes them into `<subject>-images` paired strictly with captions from the
    same `[[PAGE N]]` section (preventing cross-page caption bleed)."""
    if not images:
        return 0

    captions_by_page = parse_captions_by_page(parsed_text)
    has_page_markers = bool(_PAGE_MARKER_RE.search(parsed_text or ""))
    global_captions = _figure_captions(parsed_text) if not has_page_markers else []

    out_dir = fs.assets_dir(subject) / fs.slugify(Path(source_file).stem)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Track per-page image ordinal so multiple figures on the same page pair 1:1
    page_ordinals: dict[int, int] = {}
    page_totals: dict[int, int] = {}
    for img in images:
        page_totals[img.page] = page_totals.get(img.page, 0) + 1

    chunks = []
    source_stem = Path(source_file).name
    for idx, image in enumerate(images):
        image_path = out_dir / f"p{image.page}-{idx}.{image.ext}"
        image_path.write_bytes(image.data)
        mime_type = f"image/{'jpeg' if image.ext in ('jpg', 'jpeg') else 'png'}"

        ordinal = page_ordinals.get(image.page, 0)
        page_ordinals[image.page] = ordinal + 1

        page_caps = captions_by_page.get(image.page, [])
        if page_caps:
            if len(page_caps) == page_totals[image.page]:
                caption_text = page_caps[ordinal]
            else:
                caption_text = " | ".join(page_caps)
        elif not has_page_markers and len(images) == 1 and global_captions:
            caption_text = " | ".join(global_captions)
        else:
            caption_text = f"Diagram from {source_stem}"

        chunks.append(
            {
                "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{source_file}::img::{idx}")),
                "text": f"{caption_text} (page {image.page})",
                "image_bytes": image.data,
                "image_mime_type": mime_type,
                "metadata": {
                    "subject": subject,
                    "week": week or 0,
                    "source_file": source_file,
                    "page": image.page,
                    "caption": caption_text,
                    "image_path": fs.markdown_image_path(subject, image_path),
                },
            }
        )
    vector_store.add_chunks(vector_store.images_collection_name(subject), chunks)
    return len(chunks)


class SearchImagesInput(BaseModel):
    subject: str
    query: str = Field(..., description="What kind of diagram/figure you need, e.g. 'B-tree insertion'")
    week: int | None = Field(default=None, description="Restrict to a specific week (1-12)")
    top_k: int = Field(default=3)


class SearchImagesTool(BaseTool):
    name: str = "search_images"
    description: str = (
        "Search for a real extracted diagram/figure (graph, tree, B-tree, ER "
        "diagram, architecture diagram, etc.) from the subject's source "
        "material. Returns ready-to-paste markdown image syntax. Only embed "
        "a result in a question if it's actually relevant to that question - "
        "never fabricate a diagram reference when no good match exists; "
        "write the question as text-only instead."
    )
    args_schema: Type[BaseModel] = SearchImagesInput

    def _run(self, subject: str, query: str, week: int | None = None, top_k: int = 3) -> str:
        where = {"week": week} if week is not None else None
        matches = vector_store.query(
            vector_store.images_collection_name(subject), query, n_results=top_k, where=where
        )
        if not matches:
            return "No matching diagrams found - write this question as text-only."
        return "\n".join(
            f"- ![{m['text'][:70]}]({m['metadata'].get('image_path')}) "
            f"| week {m['metadata'].get('week')}, source: {m['metadata'].get('source_file')}, "
            f"page {m['metadata'].get('page')}, distance={m['distance']:.3f}"
            for m in matches
        )


def resolve_diagram_asset_path(subject: str, image_path: str, root: Path | None = None) -> Path | None:
    """Safely resolve a markdown diagram path strictly inside `docs/<subject>/`."""
    raw = (image_path or "").strip()
    if not raw or raw.startswith(("http://", "https://", "data:")):
        return None
    base_root = root if root is not None else fs.DOCS_ROOT
    subj_dir = fs.subject_dir(subject, root=base_root).resolve()
    gen_dir = fs.generated_dir(subject, root=base_root).resolve()

    candidates = [
        (gen_dir / raw).resolve(),
        (gen_dir / "coding" / raw).resolve(),
        (subj_dir / raw.lstrip("./")).resolve(),
    ]
    if raw.startswith(f"/files/{subject}/"):
        rel = raw[len(f"/files/{subject}/") :]
        candidates.insert(0, (subj_dir / rel).resolve())

    for cand in candidates:
        try:
            cand.relative_to(subj_dir)
        except ValueError:
            continue
        if cand.exists() and cand.is_file():
            return cand
    return None


class GetDiagramGroundTruthInput(BaseModel):
    subject: str
    image_path: str = Field(
        ...,
        description="Exact markdown image path from diagram_markdown, e.g. '../.assets/generated/graph-abc123.png'",
    )


class GetDiagramGroundTruthTool(BaseTool):
    name: str = "get_diagram_ground_truth"
    description: str = (
        "Deterministically retrieve the exact ground truth metadata for a generated "
        "diagram by its exact image_path (reads the `.meta.json` sidecar written "
        "at render time, with exact-path vector-store fallback). Always prefer this "
        "over fuzzy `search_images` when verifying a question's diagram."
    )
    args_schema: Type[BaseModel] = GetDiagramGroundTruthInput

    def _run(self, subject: str, image_path: str) -> str:
        import json

        resolved = resolve_diagram_asset_path(subject, image_path)
        if resolved is None:
            return f"NOT FOUND: Diagram image '{image_path}' does not exist under docs/{subject}/."

        meta_path = resolved.with_suffix(".meta.json")
        if meta_path.exists():
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
                verified = bool(data.get("verified", False))
                status = "VERIFIED" if verified else "UNVERIFIED"
                notes = data.get("unverified_notes") or []
                note_line = f"\nUnverified Notes: {'; '.join(str(n) for n in notes)}" if notes else ""
                return (
                    f"Diagram: {data.get('caption') or resolved.name}\n"
                    f"Path: {data.get('image_path') or image_path}\n"
                    f"Verification Status: {status}\n"
                    f"Ground Truth: {data.get('ground_truth') or '(empty)'}"
                    f"{note_line}"
                )
            except Exception as exc:
                return f"ERROR: Failed to read diagram sidecar '{meta_path.name}': {exc}"

        # Exact-metadata fallback in vector store (never fuzzy semantic search)
        try:
            matches = vector_store.get_by_metadata(
                vector_store.images_collection_name(subject),
                where={"image_path": image_path.strip()},
                limit=1,
            )
            if matches:
                m = matches[0]
                meta = m.get("metadata") or {}
                verified = meta.get("verified")
                status = "VERIFIED" if verified is True else ("UNVERIFIED" if verified is False else "UNKNOWN")
                return (
                    f"Path: {meta.get('image_path') or image_path}\n"
                    f"Verification Status: {status}\n"
                    f"Ground Truth: {m.get('text') or '(empty)'}"
                )
        except Exception:
            pass

        return (
            f"NOT FOUND: No exact ground-truth metadata sidecar found for '{image_path}'. "
            "Use `inspect_diagram_image` to inspect the rendered PNG directly or flag the question."
        )


class InspectDiagramImageInput(BaseModel):
    subject: str
    image_path: str = Field(
        ...,
        description="Exact markdown image path from diagram_markdown, e.g. '../.assets/generated/graph-abc123.png'",
    )
    question: str = Field(
        default=(
            "List every node label, directed or undirected edge, edge weight, arrow direction, "
            "flowchart branch, gate, or table cell visible in this rendered diagram. Note any "
            "overlap, clipping, missing arrowhead, or ambiguity."
        ),
        description="Specific verification question to answer directly from the rendered PNG pixels.",
    )


class InspectDiagramImageTool(BaseTool):
    name: str = "inspect_diagram_image"
    description: str = (
        "Inspect the actual rendered PNG pixels of a diagram using Gemini Vision "
        "so reviewers and solvers can verify visual contents directly instead of "
        "trusting text descriptions alone."
    )
    args_schema: Type[BaseModel] = InspectDiagramImageInput

    def _run(
        self,
        subject: str,
        image_path: str,
        question: str = (
            "List every node label, directed or undirected edge, edge weight, arrow direction, "
            "flowchart branch, gate, or table cell visible in this rendered diagram. Note any "
            "overlap, clipping, missing arrowhead, or ambiguity."
        ),
    ) -> str:
        import logging
        import os

        logger = logging.getLogger(__name__)
        resolved = resolve_diagram_asset_path(subject, image_path)
        if resolved is None:
            return f"ERROR: Diagram image '{image_path}' does not exist under docs/{subject}/."

        api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
        if not api_key:
            return "UNVERIFIED: Missing GEMINI_API_KEY/GOOGLE_API_KEY; cannot inspect diagram pixels."

        suffix = resolved.suffix.lower()
        mime_map = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
        }
        mime_type = mime_map.get(suffix)
        if not mime_type:
            return f"UNVERIFIED: Unsupported image format '{suffix}' for multimodal inspection."

        try:
            from google import genai
            from google.genai import types
            from klyra.core.retry import call_with_retry, sdk_retry_options
            from klyra.llm_config import resolve_thinking_budget, vision_candidate_models

            img_bytes = resolved.read_bytes()
            client = genai.Client(
                api_key=api_key,
                http_options=sdk_retry_options(retry_attempts=2),
            )
            gen_config: dict = {"temperature": 0.0}
            thinking_budget = resolve_thinking_budget("KLYRA_VERIFIER_THINKING_BUDGET")
            if thinking_budget is not None:
                gen_config["thinking_config"] = {"thinking_budget": thinking_budget}

            prompt = (
                "You are an independent multimodal exam verifier inspecting a rendered diagram PNG. "
                "Report ONLY what is visibly drawn in the image — never guess or assume missing labels.\n\n"
                f"Question: {question}"
            )
            for model_name in vision_candidate_models():
                try:
                    resp = call_with_retry(
                        lambda m=model_name: client.models.generate_content(
                            model=m,
                            contents=[
                                types.Part.from_bytes(data=img_bytes, mime_type=mime_type),
                                types.Part.from_text(text=prompt),
                            ],
                            config=gen_config,
                        ),
                        max_retries=2,
                    )
                    text = (getattr(resp, "text", None) or "").strip()
                    if text:
                        return text
                except Exception as exc:
                    msg = str(exc).lower()
                    if "not found" in msg or "404" in msg or "not supported" in msg:
                        continue
                    raise
            return "UNVERIFIED: No candidate vision model returned an inspection response."
        except Exception as exc:
            logger.warning("Multimodal diagram inspection failed for %s: %s", image_path, exc)
            return f"UNVERIFIED: Multimodal diagram inspection failed ({exc})."

