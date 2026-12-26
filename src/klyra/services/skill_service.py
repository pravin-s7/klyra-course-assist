"""Dynamic per-subject `skill.md` loader, generator, and prompt-input builder."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from klyra.models.subject_skill import SubjectOutputFormats, SubjectSkillConfig
from klyra.utils.fs import DOCS_ROOT, subject_dir, subject_skill_path, validate_subject

_REPO_DOCS_ROOT = Path(__file__).resolve().parents[3] / "docs"
_FRONTMATTER_RE = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)(.*)\Z", re.DOTALL)
_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)


def _extract_markdown_sections_ordered(markdown_body: str) -> tuple[str, list[tuple[str, str]]]:
    """Return `(preamble_without_h1, [(original_heading, content), ...])` split by `## ` headings."""
    matches = list(_HEADING_RE.finditer(markdown_body))
    if not matches:
        # Pure freeform skill.md with no `##` headings: strip leading `# H1` if present
        lines = markdown_body.strip().splitlines()
        if lines and lines[0].lstrip().startswith("# ") and not lines[0].lstrip().startswith("## "):
            lines = lines[1:]
        return "\n".join(lines).strip(), []

    raw_preamble = markdown_body[: matches[0].start()].strip()
    preamble_lines = [
        ln for ln in raw_preamble.splitlines()
        if not (ln.lstrip().startswith("# ") and not ln.lstrip().startswith("## "))
    ]
    preamble = "\n".join(preamble_lines).strip()

    ordered: list[tuple[str, str]] = []
    for idx, match in enumerate(matches):
        heading = match.group(1).strip()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(markdown_body)
        ordered.append((heading, markdown_body[start:end].strip()))
    return preamble, ordered


def _extract_markdown_sections(markdown_body: str) -> dict[str, str]:
    """Split a Markdown document by level-2 headings (`## Heading`)."""
    _, ordered = _extract_markdown_sections_ordered(markdown_body)
    return {heading.lower(): content for heading, content in ordered}


def _generic_subject_skill(subject: str) -> SubjectSkillConfig:
    """Create a generic fallback `SubjectSkillConfig` for an unknown subject."""
    clean = validate_subject(subject)
    display_name = clean.replace("_", " ").replace("-", " ").title()
    return SubjectSkillConfig(
        subject_id=clean,
        display_name=display_name,
        domain="general",
        allowed_question_types=["MCQ", "MSQ", "NAT"],
        default_type_counts="MCQ:5,MSQ:3,NAT:2",
        coding_languages=["python"],
        default_coding_language="python",
        diagram_style="flowchart",
        strict_syllabus_grounding=True,
        output_formats=SubjectOutputFormats(),
        domain_pedagogical_rules=(
            f"- Ground all content strictly in the indexed syllabus for **{display_name}**.\n"
            "- Ensure questions test conceptual understanding and analytical application rather than rote recall.\n"
            "- Distractors in MCQ/MSQ items must correspond to plausible student misconceptions.\n"
            "- **REALISTIC DATA & REAL-TIME SCENARIOS (MANDATORY):** Always use authentic, real-world scenarios and realistic data (e.g., realistic names like Aarav, Diya, Karthik, Meera, Rohan, Priya, Vikram; real Indian/global cities, institutions, courses, products, timestamps, and non-trivial numeric values). NEVER use cliché AI/textbook placeholder tokens like `Alice`, `Bob`, `Charlie`, `Dave`, `Eve`, `John Doe`, `foo`, `bar`, `baz`, `Widget A`, or `Company X`."
        ),
        diagram_visual_conventions=(
            "- Use clean, high-contrast diagrams with explicit node labels and legends where helpful.\n"
            "- **COURSE & PYQ NOTATION FIDELITY (MANDATORY):** Always use the exact same notation, symbols, vertex/node labels, operator symbols, and diagram shapes as used in the course lectures and Previous Year Questions (PYQs). Never substitute different textbook symbols that have the same meaning."
        ),
        qp_output_format_rules=(
            "- Format every question with `### Question N (WNN-QNN) [TYPE] [Marks: M]`.\n"
            "- List options on separate lines using `(a)`, `(b)`, `(c)`, `(d)`.\n"
            "- Never include answers, hints, or solutions in the Question Paper."
        ),
        answer_key_output_format_rules=(
            "- Provide the exact answer token/value first, followed by a step-by-step derivation and per-option distractor analysis."
        ),
        coding_output_format_rules=(
            "- Include `Problem Statement`, `Input Format`, `Output Format`, `Constraints`, and `Sample Test Cases` in `README.md`."
        ),
        teaching_output_format_rules=(
            "- Structure study material into `Learning Objectives`, `Concept Breakdown`, `Worked Examples`, `Common Pitfalls`, and `Practice Questions`."
        ),
    )


def default_subject_skill(subject: str) -> SubjectSkillConfig:
    """Create a `SubjectSkillConfig` for `subject`, using bundled repo presets when available."""
    clean = validate_subject(subject)
    preset_path = _REPO_DOCS_ROOT / clean / "skill.md"
    if preset_path.exists():
        return parse_subject_skill(preset_path, fallback_subject=clean, _use_preset=False)
    return _generic_subject_skill(clean)


def render_subject_skill_markdown(config: SubjectSkillConfig) -> str:
    """Render a `SubjectSkillConfig` into a `docs/<subject>/skill.md` document."""
    frontmatter_data: dict[str, Any] = {
        "subject_id": config.subject_id,
        "display_name": config.display_name,
        "domain": config.domain,
        "allowed_question_types": config.allowed_question_types,
        "default_type_counts": config.default_type_counts,
        "coding_languages": config.coding_languages,
        "default_coding_language": config.default_coding_language,
        "diagram_style": config.diagram_style,
        "strict_syllabus_grounding": config.strict_syllabus_grounding,
        "output_formats": config.output_formats.model_dump(),
    }
    yaml_block = yaml.safe_dump(
        frontmatter_data,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    ).strip()

    body = (
        f"# {config.display_name} — Subject Skill & Output Format Specification\n\n"
        f"## Domain & Pedagogical Rules\n{config.domain_pedagogical_rules.strip()}\n\n"
        f"## Diagram & Visual Conventions\n{config.diagram_visual_conventions.strip()}\n\n"
        f"## Question Paper Output Format\n{config.qp_output_format_rules.strip()}\n\n"
        + (
            f"## LaTeX Output Format\n{config.latex_output_format_rules.strip()}\n\n"
            if config.latex_output_format_rules.strip()
            else ""
        )
        + f"## Answer Key Output Format\n{config.answer_key_output_format_rules.strip()}\n\n"
        + f"## Coding Problem Output Format\n{config.coding_output_format_rules.strip()}\n\n"
        f"## Teaching Material Output Format\n{config.teaching_output_format_rules.strip()}\n"
        + (
            f"\n{config.custom_instructions.strip()}\n"
            if config.custom_instructions.strip()
            else ""
        )
    )
    return f"---\n{yaml_block}\n---\n\n{body}"


def parse_subject_skill(
    source: Path | str,
    fallback_subject: str | None = None,
    _use_preset: bool = True,
) -> SubjectSkillConfig:
    """Parse a `skill.md` file (or raw markdown string) with YAML frontmatter and Markdown sections."""
    if isinstance(source, Path):
        raw_text = source.read_text(encoding="utf-8")
        subject_id = fallback_subject or source.parent.name
    else:
        raw_text = source
        subject_id = fallback_subject or "general"

    default_cfg = (
        default_subject_skill(subject_id)
        if _use_preset
        else _generic_subject_skill(subject_id)
    )

    frontmatter: dict[str, Any] = {}
    markdown_body = raw_text

    fm_match = _FRONTMATTER_RE.match(raw_text)
    if fm_match:
        fm_raw, markdown_body = fm_match.group(1), fm_match.group(2)
        loaded = yaml.safe_load(fm_raw)
        if isinstance(loaded, dict):
            frontmatter = loaded

    preamble_prose, ordered_sections = _extract_markdown_sections_ordered(markdown_body)
    matched_indices: set[int] = set()

    def _find_section(*keywords: str, default: str = "") -> str:
        for idx, (orig_title, content) in enumerate(ordered_sections):
            low = orig_title.lower()
            if all(k in low for k in keywords):
                matched_indices.add(idx)
                return content
        for idx, (orig_title, content) in enumerate(ordered_sections):
            low = orig_title.lower()
            if any(k in low for k in keywords):
                matched_indices.add(idx)
                return content
        return default

    output_formats_raw = frontmatter.get("output_formats")
    output_formats = (
        SubjectOutputFormats.model_validate(output_formats_raw)
        if isinstance(output_formats_raw, dict)
        else default_cfg.output_formats
    )

    domain_rules = _find_section(
        "domain", "pedagogical", default=default_cfg.domain_pedagogical_rules
    )
    diagram_rules = _find_section(
        "diagram", "visual", default=default_cfg.diagram_visual_conventions
    )
    qp_rules = _find_section(
        "question paper", default=default_cfg.qp_output_format_rules
    )
    latex_rules = _find_section(
        "latex", default=default_cfg.latex_output_format_rules
    )
    answer_rules = _find_section(
        "answer key", default=default_cfg.answer_key_output_format_rules
    )
    coding_rules = _find_section(
        "coding", default=default_cfg.coding_output_format_rules
    )
    teaching_rules = _find_section(
        "teaching", default=default_cfg.teaching_output_format_rules
    )

    # Capture ALL freeform prose (preamble or no-heading skill.md) AND any custom `##` sections
    # so instructors are never forced to use rigid Markdown headings.
    custom_chunks: list[str] = []
    if preamble_prose:
        custom_chunks.append(preamble_prose)
    for idx, (orig_title, content) in enumerate(ordered_sections):
        if idx not in matched_indices and content:
            custom_chunks.append(f"## {orig_title}\n{content}")
    custom_instructions = "\n\n".join(custom_chunks).strip()

    return SubjectSkillConfig(
        subject_id=str(frontmatter.get("subject_id") or default_cfg.subject_id),
        display_name=str(frontmatter.get("display_name") or default_cfg.display_name),
        domain=str(frontmatter.get("domain") or default_cfg.domain),
        allowed_question_types=list(
            frontmatter.get("allowed_question_types")
            or default_cfg.allowed_question_types
        ),
        default_type_counts=str(
            frontmatter.get("default_type_counts") or default_cfg.default_type_counts
        ),
        coding_languages=list(
            frontmatter.get("coding_languages") or default_cfg.coding_languages
        ),
        default_coding_language=str(
            frontmatter.get("default_coding_language")
            or default_cfg.default_coding_language
        ),
        diagram_style=str(
            frontmatter.get("diagram_style") or default_cfg.diagram_style
        ),
        strict_syllabus_grounding=bool(
            frontmatter.get(
                "strict_syllabus_grounding", default_cfg.strict_syllabus_grounding
            )
        ),
        output_formats=output_formats,
        domain_pedagogical_rules=domain_rules,
        diagram_visual_conventions=diagram_rules,
        qp_output_format_rules=qp_rules,
        latex_output_format_rules=latex_rules,
        answer_key_output_format_rules=answer_rules,
        coding_output_format_rules=coding_rules,
        teaching_output_format_rules=teaching_rules,
        custom_instructions=custom_instructions,
        raw_markdown=raw_text,
    )


def ensure_subject_skill(
    subject: str,
    root: Path = DOCS_ROOT,
    force: bool = False,
    overwrite: bool = False,
) -> SubjectSkillConfig:
    """Ensure `docs/<subject>/skill.md` exists on disk and return its parsed config."""
    path = subject_skill_path(subject, root=root)
    if path.exists() and not (force or overwrite):
        return parse_subject_skill(path, fallback_subject=subject)

    cfg = default_subject_skill(subject)
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = render_subject_skill_markdown(cfg)
    path.write_text(rendered, encoding="utf-8")
    cfg.raw_markdown = rendered
    return cfg


def load_subject_skill(subject: str, root: Path = DOCS_ROOT) -> SubjectSkillConfig:
    """Load `docs/<subject>/skill.md` if present, auto-creating it if the subject dir exists."""
    path = subject_skill_path(subject, root=root)
    if path.exists():
        return parse_subject_skill(path, fallback_subject=subject)
    sdir = subject_dir(subject, root=root)
    if sdir.exists() and sdir.is_dir():
        return ensure_subject_skill(subject, root=root, force=False)
    return default_subject_skill(subject)


def build_skill_prompt_inputs(subject: str, root: Path = DOCS_ROOT) -> dict[str, str]:
    """Build CrewAI prompt interpolation variables from the subject's `skill.md`."""
    skill = load_subject_skill(subject, root=root)
    fmt = skill.output_formats

    marks_str = ", ".join(f"{k}:{v}" for k, v in fmt.default_marks_by_type.items())
    req_blocks = (
        ", ".join(fmt.required_question_blocks)
        if fmt.required_question_blocks
        else "None mandatory"
    )

    realistic_data_mandate = (
        "REALISTIC DATA & REAL-TIME SCENARIO MANDATE (ALL SUBJECTS):\n"
        "- Every question, table, dataset, code snippet, and test case MUST use realistic, real-time domain scenarios and authentic data (e.g., realistic names such as Aarav, Diya, Karthik, Meera, Rohan, Ananya, Vikram, Priya; real cities/stations such as Chennai, Bengaluru, Mumbai, Delhi, Hyderabad; realistic product/course/sensor/log/financial records and non-trivial values).\n"
        "- STRICTLY FORBIDDEN PLACEHOLDERS: NEVER use AI-cliché or textbook dummy names/tokens such as `Alice`, `Bob`, `Charlie`, `Dave`, `Eve`, `John Doe`, `Jane Doe`, `foo`, `bar`, `baz`, `qux`, `Widget A`, `Item 1`, or `Company X`."
    )

    course_notation_mandate = (
        "COURSE & PYQ NOTATION & SYMBOL FIDELITY MANDATE (ALL SUBJECTS):\n"
        "- Different textbooks and AI models often use different symbols or visual conventions to represent the same concept. You MUST strictly use the EXACT notation, symbols, vertex/node labels, variable names, operator syntax, and diagram conventions used in THIS course's lectures and PYQs (retrieved via `search_syllabus`, `search_pyq`, `fetch_pyq_chunks`, `search_images`, and `skill.md`).\n"
        "- Whenever a question or diagram is inspired by or references a PYQ, inspect the PYQ text and figures first and preserve the exact same symbol system (for example, in Computational Thinking (`ct`): 0-indexed integer graph vertices `0, 1, 2, 3, 4, 5` with adjacency matrix `M` / `H` / `A` (`M[i][j] == 1`) and vertex list `ListV`, list helpers `first(L)`, `last(L)`, `rest(L)`, `init(L)`, `++`, and flowchart blocks `Start`/`End` ovals + `Read Card X from Pile 1` / `Table 1` rectangles + `Yes`/`No` condition diamonds; in `dbms`: Chen ER rectangles/diamonds/ovals with underlined primary keys and transaction schedule graphs with `T_1, T_2, ...`).\n"
        "- Maintain 100% symbol and notation consistency between the question text, code/pseudocode, options, answer key, and generated diagram (`latex_body` and `ground_truth`)."
    )

    custom_block = (
        f"\nCUSTOM INSTRUCTOR STYLE, WRITING & QUESTION GUIDELINES (FOLLOW CLOSELY):\n"
        f"{skill.custom_instructions}\n"
        if skill.custom_instructions.strip()
        else ""
    )

    subject_skill_rules = (
        f"Subject: {skill.display_name} ({skill.subject_id}) | Domain: {skill.domain}\n"
        f"Allowed Question Types: {', '.join(skill.allowed_question_types)}\n"
        f"Strict Syllabus Grounding: {skill.strict_syllabus_grounding}\n"
        f"{custom_block}"
        f"Domain & Pedagogical Rules:\n{skill.domain_pedagogical_rules}\n"
        f"{realistic_data_mandate}\n"
        f"{course_notation_mandate}"
    )

    universal_diagram_quality_mandate = (
        "UNIVERSAL DIAGRAM VISUAL QUALITY & COURSE NOTATION RULES (GRAPHS, FLOWCHARTS, CIRCUITS, ER DIAGRAMS, TREES):\n"
        "- **EXACT COURSE & PYQ NOTATION:** Every generated diagram MUST use the exact symbols, node labels, edge representations, gate/ER shapes, and variable names used in the course syllabus and PYQs. Never invent alternative symbols that have the same meaning (e.g., do NOT use `S_1, S_2` or `v_1, v_2` when the course and PYQs use `0, 1, 2, 3, 4, 5` with `ListV` and `M[i][j]`; do NOT use Crow's Foot when the course uses Chen ER rectangles/diamonds/ovals).\n"
        "- For GRAPHS: Use clean black-and-white textbook circular vertices (`circle, draw=black, fill=white, thick, minimum size=8.5mm`) — NEVER use blue/colored circles. Arrange vertices in a non-collinear convex polygon (e.g. pentagon/hexagon layout such as `(0,1.8)`, `(2.0,3.6)`, `(4.8,3.6)`, `(4.8,0.0)`, `(2.0,0.0)`) so NO straight or curved edge ever cuts through or touches another node's circle. Place edge weights with `fill=white, inner sep=1.5pt` or `pos=0.35` so crossing edges never collide with weights.\n"
        "- For FLOWCHARTS / PROCEDURE FLOWS / ER DIAGRAMS / CIRCUITS: ALWAYS use border-to-border relative positioning (`below=1.5cm of prev`, `right=2.4cm of prev` from `\\usetikzlibrary{positioning}`) instead of cramped `(x,y)` coordinates, and use `diamond, aspect=2.0, draw=black, thick, align=center, inner sep=2pt` for decision diamonds so shapes NEVER overlap and every connecting arrow has a long (>= 1.5cm), clearly visible shaft. Place branch labels ('Yes', 'No') with `fill=white, inner sep=2pt` or clear `above`/`left`/`right` offsets so lines NEVER strike through text."
    )

    subject_diagram_rules = (
        f"Preferred Diagram Style: {skill.diagram_style}\n"
        f"{skill.diagram_visual_conventions}\n"
        f"{universal_diagram_quality_mandate}"
    )

    latex_format_block = (
        f"\nLaTeX Output Format Rules:\n{skill.latex_output_format_rules}"
        if skill.latex_output_format_rules.strip()
        else ""
    )

    subject_qp_format = (
        f"QP Style: {fmt.qp_style} | Option Labels: {fmt.option_label_style} | "
        f"Group By Section: {fmt.group_by_section} | "
        f"Include Marks: {fmt.include_marks_per_question} ({marks_str}) | "
        f"Required Context Blocks: {req_blocks}\n"
        f"{skill.qp_output_format_rules}"
        f"{latex_format_block}"
    )

    subject_answer_key_format = (
        f"Answer Key Style: {fmt.answer_key_style}\n"
        f"{skill.answer_key_output_format_rules}"
        + (
            f"\nInstructor Custom Style & Answer Notes:\n{skill.custom_instructions}"
            if skill.custom_instructions.strip()
            else ""
        )
    )

    subject_coding_format = (
        f"Allowed Coding Languages: {', '.join(skill.coding_languages)} "
        f"(default: {skill.default_coding_language})\n"
        f"Required README Sections: {', '.join(fmt.coding_readme_sections)}\n"
        f"{skill.coding_output_format_rules}"
    )

    subject_teaching_format = (
        f"Required Teaching Sections: {', '.join(fmt.teaching_sections)}\n"
        f"{skill.teaching_output_format_rules}"
    )

    return {
        "subject_display_name": skill.display_name,
        "subject_domain": skill.domain,
        "subject_allowed_types": ", ".join(skill.allowed_question_types),
        "subject_skill_rules": subject_skill_rules,
        "subject_diagram_rules": subject_diagram_rules,
        "subject_qp_format": subject_qp_format,
        "subject_answer_key_format": subject_answer_key_format,
        "subject_coding_format": subject_coding_format,
        "subject_teaching_format": subject_teaching_format,
    }
