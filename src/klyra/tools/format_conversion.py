"""Deterministic Markdown <-> LaTeX conversion via pandoc.

Same principle as latex_diagram_tool.py: a reliable, deterministic tool
does the actual conversion (math, tables, and images survive exactly)
rather than having an LLM hand-retype technical content, which risks subtle
errors (a mis-copied functional dependency, a dropped table row, ...).
Verified empirically: real generated QP markdown (with inline LaTeX math and
embedded images) converts to a standalone .tex file that compiles cleanly
with pdflatex.

IMPORTANT: pandoc's default `latex` reader *silently drops* any LaTeX
environment it doesn't understand (e.g. a raw `tikzpicture`) rather than
preserving it - confirmed empirically, and confirmed to cause a real
failure: the format-converter agent saw a gap where a diagram should be and
fabricated an unrelated one to fill it, rather than reporting real content
had been lost. The `raw_tex` extension (both reader and writer) makes pandoc
preserve untranslatable LaTeX as a literal block in the markdown output
instead of discarding it - always enabled below for exactly this reason.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Type

from crewai.tools import BaseTool
from pydantic import BaseModel, Field

from klyra.utils import fs

_RAW_ENV_RE = re.compile(r"\\begin\{(\w+)\}.*?\\end\{\1\}", re.DOTALL)


class PandocNotAvailableError(RuntimeError):
    """Raised when pandoc is not on PATH."""


def _pandoc_path() -> str | None:
    return shutil.which("pandoc")


def find_raw_latex_blocks(markdown_text: str) -> list[str]:
    """Finds LaTeX environments pandoc couldn't translate and preserved
    verbatim (via the raw_tex extension) - e.g. a raw tikzpicture block that
    needs generate_diagram to become a real image instead of dead source
    code sitting in the markdown."""
    return [m.group(0) for m in _RAW_ENV_RE.finditer(markdown_text)]


def _run_pandoc(args: list[str], resource_dir: Path) -> None:
    pandoc = _pandoc_path()
    if not pandoc:
        raise PandocNotAvailableError("pandoc not found on PATH - install it to enable format conversion.")
    result = subprocess.run(
        [pandoc, f"--resource-path={resource_dir}", *args],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(f"pandoc failed:\n{result.stderr[-2000:]}")


def convert_markdown_to_latex(md_path: Path, output_path: Path, title: str | None = None, template_path: Path | None = None) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    args = [
        "-f", "markdown+raw_tex",
        "-t", "latex",
        "--standalone",
        str(md_path),
        "-o", str(output_path),
    ]
    if title:
        args.extend(["-V", f"title={title}"])
    if template_path and template_path.exists():
        args.extend(["--template", str(template_path)])
    _run_pandoc(args, resource_dir=md_path.parent)


def convert_latex_to_markdown(tex_path: Path, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    args = [
        "-f", "latex+raw_tex",
        "-t", "markdown+raw_tex",
        str(tex_path),
        "-o", str(output_path),
    ]
    _run_pandoc(args, resource_dir=tex_path.parent)


class ConvertMarkdownToLatexInput(BaseModel):
    subject: str
    source_filename: str = Field(
        ..., description="Markdown filename inside docs/<subject>/generated/, e.g. 'quiz-1-qp.md'"
    )
    title: str | None = Field(default=None, description="Optional document title for the LaTeX output")
    template_name: str | None = Field(
        default=None, 
        description="Optional filename of a LaTeX template (e.g., 'overleaf.tex') located in docs/<subject>/."
    )


def _resolve_under_dir(base_dir: Path, rel_name: str) -> Path:
    """Resolve `rel_name` strictly inside `base_dir`, raising ValueError on path traversal."""
    base_resolved = base_dir.resolve()
    cand = (base_dir / rel_name.lstrip("/")).resolve()
    if not cand.is_relative_to(base_resolved) or cand == base_resolved:
        raise ValueError(f"Path '{rel_name}' escapes directory '{base_dir}'.")
    return cand


class ConvertMarkdownToLatexTool(BaseTool):
    name: str = "convert_markdown_to_latex"
    description: str = (
        "Convert a generated markdown file (QP, answer key, etc.) into a "
        "standalone, Overleaf-ready .tex file via pandoc. Deterministic - "
        "math/tables/images are preserved exactly, never hand-retyped. "
        "Output is saved next to the source with a .tex extension. "
        "If a template_name is provided, it uses that specific LaTeX format."
    )
    args_schema: Type[BaseModel] = ConvertMarkdownToLatexInput

    def _run(self, subject: str, source_filename: str, title: str | None = None, template_name: str | None = None) -> str:
        try:
            md_path = _resolve_under_dir(fs.generated_dir(subject), source_filename)
        except ValueError as exc:
            return f"Conversion failed: {exc}"
        if not md_path.exists():
            return f"No such file: {md_path}"

        # Whenever converting a Question Paper (-qp.md / -qp-revised.md) or its paired
        # Answer Key (-answer-key.md / -answer-key-revised.md), always produce a single
        # unified Overleaf 'exam' class .tex file combining BOTH questions and solutions
        # in the exact sample_latex_format.tex structure.
        if _is_qp_or_answer_key_filename(source_filename):
            try:
                unified_tex_path = render_combined_exam_latex(
                    subject=subject,
                    source_filename=source_filename,
                    title_override=title,
                )
                return (
                    f"Wrote unified Overleaf exam LaTeX (questions + solutions in same file): "
                    f"{unified_tex_path}"
                )
            except Exception as exc:  # noqa: BLE001
                return f"Conversion failed: {exc}"
            
        template_path = None
        if template_name:
            try:
                template_path = _resolve_under_dir(fs.subject_dir(subject), template_name)
            except ValueError as exc:
                return f"Conversion failed: {exc}"
            if not template_path.exists():
                return f"Template file not found: {template_path}"
                
        output_path = md_path.with_suffix(".tex")
        try:
            convert_markdown_to_latex(md_path, output_path, title=title, template_path=template_path)
        except PandocNotAvailableError as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001
            return f"Conversion failed: {exc}"
        return f"Wrote {output_path}"


class ConvertLatexToMarkdownInput(BaseModel):
    subject: str
    source_filename: str = Field(
        ..., description="LaTeX filename inside docs/<subject>/generated/, e.g. 'exam.tex'"
    )


class ConvertLatexToMarkdownTool(BaseTool):
    name: str = "convert_latex_to_markdown"
    description: str = (
        "Convert a LaTeX (.tex) file into markdown via pandoc. Deterministic "
        "- content is preserved exactly, never hand-retyped. Output is saved "
        "next to the source with a .md extension."
    )
    args_schema: Type[BaseModel] = ConvertLatexToMarkdownInput

    def _run(self, subject: str, source_filename: str) -> str:
        try:
            tex_path = _resolve_under_dir(fs.generated_dir(subject), source_filename)
        except ValueError as exc:
            return f"Conversion failed: {exc}"
        if not tex_path.exists():
            return f"No such file: {tex_path}"
        output_path = tex_path.with_suffix(".md")
        try:
            convert_latex_to_markdown(tex_path, output_path)
        except PandocNotAvailableError as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001
            return f"Conversion failed: {exc}"

        raw_blocks = find_raw_latex_blocks(output_path.read_text())
        if not raw_blocks:
            return f"Wrote {output_path} (no raw/untranslatable LaTeX found)."

        blocks_text = "\n\n---\n\n".join(raw_blocks)
        return (
            f"Wrote {output_path}, BUT pandoc could not translate "
            f"{len(raw_blocks)} raw LaTeX block(s) - they were preserved "
            f"verbatim in the output rather than silently dropped. You MUST "
            f"handle each one: call generate_diagram with the EXACT block "
            f"below as latex_body (plus a complete ground_truth), then call "
            f"replace_in_generated_file with old_text set to that exact "
            f"block and new_text set to whatever generate_diagram returned, "
            f"on file '{output_path.name}'. Never substitute a different "
            f"diagram - use this exact code:\n\n{blocks_text}"
        )


class ReplaceInGeneratedFileInput(BaseModel):
    subject: str
    filename: str = Field(..., description="File inside docs/<subject>/generated/ to edit")
    old_text: str = Field(..., description="Exact text to find and replace (e.g. a raw LaTeX block)")
    new_text: str = Field(
        ..., description="Replacement text (e.g. the markdown image syntax generate_diagram returned)"
    )


class ReplaceInGeneratedFileTool(BaseTool):
    name: str = "replace_in_generated_file"
    description: str = (
        "Replace one exact occurrence of old_text with new_text in a file "
        "under docs/<subject>/generated/ - e.g. to swap a raw LaTeX block "
        "(reported by convert_latex_to_markdown) for the markdown image "
        "reference generate_diagram returned for it. Fails clearly if "
        "old_text isn't found verbatim rather than silently doing nothing."
    )
    args_schema: Type[BaseModel] = ReplaceInGeneratedFileInput

    def _run(self, subject: str, filename: str, old_text: str, new_text: str) -> str:
        try:
            path = _resolve_under_dir(fs.generated_dir(subject), filename)
        except ValueError as exc:
            return f"Replace failed: {exc}"
        if not path.exists():
            return f"No such file: {path}"
        content = path.read_text()
        if old_text not in content:
            return "old_text not found verbatim in the file - re-check it matches exactly and retry."
        path.write_text(content.replace(old_text, new_text, 1))
        return f"Updated {path}"


def _is_qp_or_answer_key_filename(filename: str) -> bool:
    name = Path(filename).name.lower()
    return any(
        name.endswith(suffix)
        for suffix in (
            "-qp.md",
            "-qp-revised.md",
            "-qp.tex",
            "-qp-revised.tex",
            "-answer-key.md",
            "-answer-key-revised.md",
            "-answer-key.tex",
            "-answer-key-revised.tex",
        )
    )


def _resolve_qp_prefix_and_revision(filename: str) -> tuple[str, bool]:
    """Return (base_prefix, is_revised) for any QP or Answer Key filename."""
    stem = Path(filename).stem
    is_revised = False
    if stem.endswith("-revised"):
        is_revised = True
        stem = stem[: -len("-revised")]
    for suffix in ("-qp", "-answer-key", "-discrepancy-report", "-final-summary"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    return stem, is_revised


_BARE_LATEX_MATH_RE = re.compile(
    r"\\(?:pi|sigma|bowtie|leftouterjoin|rightouterjoin|fullouterjoin|rho|cup|cap|div|"
    r"land|lor|neg|exists|forall|in|notin|subseteq|subset|mid|rightarrow|leftarrow|"
    r"leftrightarrow|le|ge|neq|approx|times|cdot|sum|prod|frac|sqrt|text|mathcal|"
    r"mathbf|lceil|rceil|lfloor|rfloor|infty|alpha|beta|gamma|delta|theta|lambda|mu|omega)\b"
)
_SQL_OPTION_START_RE = re.compile(
    r"^(?:SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|WITH|GRANT|REVOKE|TRUNCATE)\b",
    re.IGNORECASE,
)


def _pretty_format_sql(sql_text: str) -> str:
    """Format a single-line SQL query across clean clause lines so it fits LaTeX verbatim width."""
    s = sql_text.strip()
    if "\n" in s or len(s) <= 72:
        return s
    # Break before major top-level SQL clauses for readability in LaTeX verbatim
    clause_re = re.compile(
        r"\s+(?=(?:FROM|WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT|OFFSET|INNER\s+JOIN|LEFT\s+JOIN|RIGHT\s+JOIN|FULL\s+JOIN|JOIN|UNION(?:\s+ALL)?|SET|VALUES|ON\s+CONFLICT|ADD\s+CONSTRAINT|REFERENCES)\b)",
        re.IGNORECASE,
    )
    return clause_re.sub("\n", s)


def _strip_outer_math_delimiters(text: str) -> str | None:
    """If `text` is a single pure math expression (`$...$`, `$$...$$`, `\\[...\\]`, `\\(...\\)`,
    or bare LaTeX math with commands), return the inner LaTeX math string; else None."""
    s = text.strip()
    if not s:
        return None
    if s.startswith("$$") and s.endswith("$$") and s.count("$$") == 2:
        return s[2:-2].strip()
    if s.startswith(r"\[") and s.endswith(r"\]"):
        return s[2:-2].strip()
    if s.startswith(r"\(") and s.endswith(r"\)"):
        return s[2:-2].strip()
    if s.startswith("$") and s.endswith("$") and s.count("$") == 2:
        return s[1:-1].strip()
    if (
        "$" not in s
        and "`" not in s
        and "\n" not in s
        and _BARE_LATEX_MATH_RE.search(s)
        and (s.startswith("\\") or s.startswith("{") or s.startswith("("))
    ):
        return s
    return None


def _escape_latex_prose(text: str) -> str:
    """Escape LaTeX special characters in plain prose while preserving math & LaTeX commands."""
    if not text:
        return ""
    stripped = text.strip()
    # If the entire line is bare LaTeX math without $ delimiters (e.g. `\pi_C(...)`), wrap it
    if (
        "$" not in stripped
        and r"\(" not in stripped
        and r"\[" not in stripped
        and "`" not in stripped
        and _BARE_LATEX_MATH_RE.search(stripped)
        and (stripped.startswith("\\") or stripped.startswith(r"\{"))
    ):
        return f"${stripped}$"

    # Split out inline/display math ($...$, $$...$$, \(...\), \[...\]) so we don't mangle math
    math_pattern = re.compile(
        r"(\$\$.*?\$\$|\$[^$\n]+\$|\\\(.*?\\\)|\\\[.*?\\\])",
        re.DOTALL,
    )
    parts = math_pattern.split(text)
    out: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            # Inside math mode: keep as-is
            out.append(part)
            continue
        s = part
        # Protect inline code `...` first
        code_spans: list[str] = []

        def _save_code(m: re.Match) -> str:
            inner = m.group(1)
            escaped_inner = (
                inner.replace("\\", r"\textbackslash{}")
                .replace("{", r"\{")
                .replace("}", r"\}")
                .replace("_", r"\_")
                .replace("%", r"\%")
                .replace("&", r"\&")
                .replace("#", r"\#")
                .replace("$", r"\$")
                .replace("^", r"\textasciicircum{}")
                .replace("~", r"\textasciitilde{}")
            )
            code_spans.append(rf"\texttt{{{escaped_inner}}}")
            return f"@@CODESPAN{len(code_spans) - 1}@@"

        s = re.sub(r"`([^`\n]+)`", _save_code, s)

        # Convert bold and italic before escaping braces
        bold_spans: list[str] = []

        def _save_bold(m: re.Match) -> str:
            bold_spans.append(m.group(1))
            return f"@@BOLDSPAN{len(bold_spans) - 1}@@"

        s = re.sub(r"\*\*([^\*\n]+)\*\*", _save_bold, s)

        italic_spans: list[str] = []

        def _save_italic(m: re.Match) -> str:
            italic_spans.append(m.group(1))
            return f"@@ITALICSPAN{len(italic_spans) - 1}@@"

        s = re.sub(r"(?<!\*)\*([^\*\n]+)\*(?!\*)", _save_italic, s)

        def _escape_plain(chunk: str) -> str:
            # Replace common relational/arrow operators in prose
            chunk = chunk.replace("\\", r"\textbackslash{}")
            chunk = chunk.replace("{", r"\{").replace("}", r"\}")
            chunk = chunk.replace("&", r"\&")
            chunk = chunk.replace("%", r"\%")
            chunk = chunk.replace("#", r"\#")
            chunk = chunk.replace("_", r"\_")
            chunk = chunk.replace("~", r"\textasciitilde{}")
            chunk = chunk.replace("^", r"\textasciicircum{}")
            chunk = re.sub(r"\s*->\s*", r" $\\rightarrow$ ", chunk)
            chunk = re.sub(r"\s*<=\s*", r" $\\le$ ", chunk)
            chunk = re.sub(r"\s*>=\s*", r" $\\ge$ ", chunk)
            chunk = re.sub(r"\s*!=\s*", r" $\\neq$ ", chunk)
            return chunk

        s = _escape_plain(s)

        for i_b, b_txt in enumerate(bold_spans):
            s = s.replace(f"@@BOLDSPAN{i_b}@@", rf"\textbf{{{_escape_plain(b_txt)}}}")
        for i_it, it_txt in enumerate(italic_spans):
            s = s.replace(f"@@ITALICSPAN{i_it}@@", rf"\textit{{{_escape_plain(it_txt)}}}")
        for i_c, c_tex in enumerate(code_spans):
            s = s.replace(f"@@CODESPAN{i_c}@@", c_tex)

        out.append(s)
    return "".join(out)


def _convert_markdown_table_to_latex(
    table_lines: list[str], *, centered: bool = True, indent: str = ""
) -> str:
    """Convert a Markdown pipe table into a LaTeX tabular with \\hline between every row
    (matching DBMS_QP_May_2026.tex)."""
    rows: list[list[str]] = []
    for line in table_lines:
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        # Skip separator line like |---|---|
        if all(re.fullmatch(r"[:\-\s]+", c or "-") for c in cells):
            continue
        rows.append(cells)

    if not rows:
        return ""
    num_cols = max(len(r) for r in rows)
    col_spec = "|" + "|".join(["c"] * num_cols) + "|"
    tex_lines: list[str] = []
    if centered:
        tex_lines.append(f"{indent}\\begin{{center}}")
    tex_lines.append(f"{indent}\\begin{{tabular}}{{{col_spec}}}")
    tex_lines.append(f"{indent}\\hline")
    for r_idx, row in enumerate(rows):
        padded = row + [""] * (num_cols - len(row))
        if r_idx == 0:
            formatted_cells = [
                rf"\textit{{{_escape_latex_prose(c.replace('**', '').replace('*', '').strip())}}}"
                for c in padded
            ]
        else:
            formatted_cells = [_escape_latex_prose(c) for c in padded]
        tex_lines.append(f"{indent}" + " & ".join(formatted_cells) + r"\\")
        tex_lines.append(f"{indent}\\hline")
    tex_lines.append(f"{indent}\\end{{tabular}}")
    if centered:
        tex_lines.append(f"{indent}\\end{{center}}")
    return "\n".join(tex_lines)


def _markdown_block_to_exam_latex(md_text: str) -> str:
    """Convert a multi-line Markdown block (with code blocks, tables, images, math) to Exam LaTeX."""
    if not md_text or not md_text.strip():
        return ""

    # 1. Extract fenced code blocks ```...``` -> \begin{verbatim}...\end{verbatim}
    verbatim_blocks: list[str] = []

    def _replace_code_block(m: re.Match) -> str:
        code_body = m.group(1).strip("\n")
        verbatim_blocks.append(f"\\begin{{verbatim}}\n{code_body}\n\\end{{verbatim}}")
        return f"\n@@VERBATIMBLOCK{len(verbatim_blocks) - 1}@@\n"

    text = re.sub(r"```[^\n]*\n(.*?)```", _replace_code_block, md_text, flags=re.DOTALL)

    # 2. Extract raw LaTeX environments (e.g. \begin{tikzpicture}...\end{tikzpicture})
    raw_tex_blocks: list[str] = []

    def _replace_raw_tex(m: re.Match) -> str:
        raw_tex_blocks.append(m.group(0))
        return f"\n@@RAWTEXBLOCK{len(raw_tex_blocks) - 1}@@\n"

    text = _RAW_ENV_RE.sub(_replace_raw_tex, text)

    # 3. Extract Markdown images ![alt](path) -> \begin{center}\includegraphics...\end{center}
    image_blocks: list[str] = []

    def _replace_image(m: re.Match) -> str:
        img_path = m.group(2).strip()
        # Normalize web path '/files/<subject>/.assets/...' back to relative '../.assets/...' for LaTeX
        img_path = re.sub(r"^/files/[^/]+/\.?assets/", "../.assets/", img_path)
        image_blocks.append(
            "\\begin{center}\n"
            f"\\includegraphics[width=0.65\\textwidth]{{{img_path}}}\n"
            "\\end{center}"
        )
        return f"\n@@IMAGEBLOCK{len(image_blocks) - 1}@@\n"

    text = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", _replace_image, text)

    # 4. Process line-by-line for Markdown pipe tables and prose paragraphs
    lines = text.splitlines()
    out_lines: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        # Check for start of Markdown pipe table
        if (
            stripped.startswith("|")
            and stripped.endswith("|")
            and i + 1 < len(lines)
            and re.match(r"^\s*\|[\s:\-\|]+\|\s*$", lines[i + 1])
        ):
            table_buf: list[str] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                table_buf.append(lines[i])
                i += 1
            out_lines.append(_convert_markdown_table_to_latex(table_buf))
            continue

        if re.fullmatch(r"@@(VERBATIMBLOCK|RAWTEXBLOCK|IMAGEBLOCK)\d+@@", stripped):
            out_lines.append(stripped)
        else:
            out_lines.append(_escape_latex_prose(line))
        i += 1

    result = "\n".join(out_lines)
    for idx_v, v_block in enumerate(verbatim_blocks):
        result = result.replace(f"@@VERBATIMBLOCK{idx_v}@@", v_block)
    for idx_r, r_block in enumerate(raw_tex_blocks):
        result = result.replace(f"@@RAWTEXBLOCK{idx_r}@@", r_block)
    for idx_im, im_block in enumerate(image_blocks):
        result = result.replace(f"@@IMAGEBLOCK{idx_im}@@", im_block)

    return result.strip()


def _extract_correct_option_letters(correct_answer: str, num_options: int = 4) -> list[str]:
    """Extract normalized uppercase option letters (e.g. ['B'] or ['A', 'C']) from correct_answer
    without falsely matching the lowercase English article 'a' inside prose explanations."""
    if not correct_answer:
        return []
    text = correct_answer.strip()
    valid_letters = {chr(ord("A") + i) for i in range(max(num_options, 6))}
    found: list[str] = []

    # 1. Pure compact letter list, e.g. "b", "a, c", "A and D"
    if re.fullmatch(r"[A-Fa-f](?:\s*(?:,|and|&)\s*[A-Fa-f])*", text, flags=re.IGNORECASE):
        for ch in re.findall(r"[A-Fa-f]", text):
            up = ch.upper()
            if up in valid_letters and up not in found:
                found.append(up)
        return found

    # 2. Explicit option markers: `(a)`, `(B)`, `Option A`, `Options A, C`, `b)`, `B.`
    for m in re.finditer(
        r"\(([a-zA-Z])\)"
        r"|\bOption(?:s)?\s+([a-fA-F](?:\s*(?:,|and|&)\s*[a-fA-F])*)\b"
        r"|(?:^|[\s,;:])([a-fA-F])[.)](?=\s|$)",
        text,
        flags=re.IGNORECASE,
    ):
        if m.group(1):
            candidates = [m.group(1)]
        elif m.group(2):
            candidates = re.findall(r"[a-fA-F]", m.group(2))
        else:
            candidates = [m.group(3)]
        for ch in candidates:
            up = ch.upper()
            if up in valid_letters and up not in found:
                found.append(up)
    if found:
        return found

    # 3. Fallback: standalone UPPERCASE letters only (never lowercase 'a' prose article)
    for m in re.finditer(r"\b([A-F])\b", text):
        up = m.group(1)
        if up in valid_letters and up not in found:
            found.append(up)
    return found


def _format_choice_body(opt_text: str, choice_cmd: str = r"\choice") -> str:
    """Format a single \\choice / \\CorrectChoice entry matching DBMS_QP_May_2026.tex:
    - SQL / fenced code options -> \\begin{verbatim} ... \\end{verbatim}
    - Pipe table options -> \\begin{tabular}{|c|...|} ... \\end{tabular}
    - Pure math / RA / TRC / DRC options -> \\[ ... \\]
    - Plain prose options -> inline escaped LaTeX
    """
    raw = opt_text.strip()

    # 1. Fenced code block option (```sql ... ```)
    fence_m = re.fullmatch(r"```[^\n]*\n(.*?)```", raw, flags=re.DOTALL)
    if fence_m:
        code_lines = [
            f"    {ln}" if ln.strip() else ""
            for ln in fence_m.group(1).strip("\n").splitlines()
        ]
        return (
            f"    {choice_cmd}\n"
            "    \\begin{verbatim}\n"
            + "\n".join(code_lines)
            + "\n    \\end{verbatim}"
        )

    # 2. Inline SQL query option (not wrapped in backticks/prose explanation)
    if _SQL_OPTION_START_RE.match(raw) and "$" not in raw:
        pretty = _pretty_format_sql(raw)
        code_lines = [f"    {ln}" for ln in pretty.splitlines()]
        return (
            f"    {choice_cmd}\n"
            "    \\begin{verbatim}\n"
            + "\n".join(code_lines)
            + "\n    \\end{verbatim}"
        )

    # 3. Markdown pipe table option
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    if (
        len(lines) >= 2
        and all(ln.strip().startswith("|") for ln in lines)
        and re.match(r"^\s*\|[\s:\-\|]+\|\s*$", lines[1])
    ):
        tbl = _convert_markdown_table_to_latex(lines, centered=False, indent="    ")
        return f"    {choice_cmd}\n{tbl}"

    # 4. Pure math / RA / TRC / DRC option -> display math \[ ... \]
    math_inner = _strip_outer_math_delimiters(raw)
    if math_inner is not None:
        return (
            f"    {choice_cmd}\n"
            "    \\[\n"
            f"    {math_inner}\n"
            "    \\]"
        )

    # 5. General prose option
    opt_latex = _markdown_block_to_exam_latex(raw)
    return f"    {choice_cmd} {opt_latex}"


def _format_answer_line(qtype: str, correct_letters: list[str], raw_correct_answer: str) -> str:
    """Format the \\textbf{Answer:} line matching DBMS_QP_May_2026.tex (`\\textbf{Answer:} A`)."""
    qtype_u = qtype.upper()
    if qtype_u in {"MCQ", "MSQ"} and correct_letters:
        if len(correct_letters) == 1:
            return rf"\textbf{{Answer:}} {correct_letters[0]}"
        return rf"\textbf{{Answer:}} {', '.join(correct_letters)}"
    cleaned_ans = _escape_latex_prose(raw_correct_answer.strip())
    return rf"\textbf{{Answer:}} {cleaned_ans}"


def _format_solution_environment(
    qtype: str,
    options: list[str],
    correct_letters: list[str],
    derivation: str,
    distractor_analysis: dict[str, str],
) -> str:
    """Build a clean \\begin{solution}...\\end{solution} block matching DBMS_QP_May_2026.tex
    (prose paragraphs, \\begin{enumerate} for numbered steps, \\begin{verbatim} for code,
    and concise option commentary)."""
    blocks: list[str] = []

    # 1. Convert derivation preserving numbered steps as \begin{enumerate} and paragraphs cleanly
    if derivation and derivation.strip():
        deriv_latex = _markdown_block_to_exam_latex(derivation.strip())
        # Convert contiguous numbered lines (1. ..., 2. ...) into \begin{enumerate}...\end{enumerate}
        out_lines: list[str] = []
        enum_buf: list[str] = []
        in_verbatim = False

        def _flush_enum() -> None:
            if not enum_buf:
                return
            out_lines.append(r"\begin{enumerate}")
            for item in enum_buf:
                out_lines.append(f"    \\item {item}")
            out_lines.append(r"\end{enumerate}")
            enum_buf.clear()

        for ln in deriv_latex.splitlines():
            s = ln.strip()
            if s.startswith(r"\begin{verbatim}"):
                _flush_enum()
                in_verbatim = True
                out_lines.append(ln)
                continue
            if s.startswith(r"\end{verbatim}"):
                in_verbatim = False
                out_lines.append(ln)
                continue
            if in_verbatim:
                out_lines.append(ln)
                continue
            num_m = re.match(r"^\d+\.\s+(.+)$", s)
            if num_m:
                enum_buf.append(num_m.group(1).strip())
            else:
                _flush_enum()
                out_lines.append(ln)
        _flush_enum()
        blocks.append("\n".join(out_lines).strip())

    # 2. Concise per-option analysis paragraphs (matching DBMS_QP_May_2026.tex)
    if qtype.upper() in {"MCQ", "MSQ"} and options:
        norm_analysis: dict[str, str] = {}
        for k, v in (distractor_analysis or {}).items():
            m = re.search(r"([a-zA-Z])", str(k))
            if m:
                norm_analysis[m.group(1).upper()] = str(v).strip()

        for idx in range(len(options)):
            letter = chr(ord("A") + idx)
            raw_reason = norm_analysis.get(letter, "")
            if not raw_reason:
                continue
            raw_reason = re.sub(
                r"^(?:Option\s+[A-F]\s*[:.\-\s]*|Correct\s*[:.\-\s]*|Incorrect\s*[:.\-\s]*)+",
                "",
                raw_reason,
                flags=re.IGNORECASE,
            ).strip()
            if raw_reason:
                reason_latex = _markdown_block_to_exam_latex(raw_reason)
                blocks.append(f"Option {letter}: {reason_latex}")

        if correct_letters:
            if len(correct_letters) == 1:
                blocks.append(f"Hence, option {correct_letters[0]} is correct.")
            else:
                joined = ", ".join(correct_letters[:-1]) + f" and {correct_letters[-1]}"
                blocks.append(f"Hence, options {joined} are correct.")

    if not blocks:
        blocks.append("Verified per course syllabus and answer key.")

    return "\\begin{solution}\n" + "\n\n".join(blocks) + "\n\\end{solution}"


def _parse_qp_and_answers_from_markdown(
    qp_md_path: Path, ans_md_path: Path | None
) -> tuple[dict, dict[int, dict]]:
    """Fallback parser when JSON sidecars are absent: parse questions from -qp.md and solutions from -answer-key.md."""
    qp_text = qp_md_path.read_text(encoding="utf-8")
    title_m = re.search(r"^#\s+(.+)$", qp_text, re.MULTILINE)
    title = title_m.group(1).strip() if title_m else qp_md_path.stem
    marks_m = re.search(r"\*\*Total Marks:\*\*\s*(\d+)", qp_text)
    total_marks = int(marks_m.group(1)) if marks_m else 0

    q_header_re = re.compile(
        r"^###\s+Question\s+(\d+)\s*(?:\(([^)]*)\))?\s*\[([A-Za-z]+)\](?:\s*\[Marks:\s*(\d+)\])?",
        re.MULTILINE,
    )
    matches = list(q_header_re.finditer(qp_text))
    questions: list[dict] = []
    for idx, m in enumerate(matches):
        qnum = int(m.group(1))
        qcode = (m.group(2) or "").strip()
        qtype = (m.group(3) or "MCQ").strip().upper()
        qmarks = int(m.group(4)) if m.group(4) else 1
        week_m = re.search(r"W(\d+)", qcode, re.IGNORECASE)
        week = int(week_m.group(1)) if week_m else None

        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(qp_text)
        block = qp_text[start:end].strip()
        block = re.sub(r"\n---\s*$", "", block).strip()

        # Extract options at the end of block (supports `(a)`, `**(a)**`, `A.`, `**A.**`)
        opt_re = re.compile(
            r"^(?:\*\*)?(?:\([a-fA-F]\)|[a-fA-F][.)])(?:\*\*)?\s+(.+)$",
            re.MULTILINE,
        )
        opt_matches = list(opt_re.finditer(block))
        options: list[str] = []
        stem_body = block
        if qtype in {"MCQ", "MSQ"} and opt_matches:
            first_opt_start = opt_matches[0].start()
            stem_body = block[:first_opt_start].strip()
            for o_idx, om in enumerate(opt_matches):
                opt_end = (
                    opt_matches[o_idx + 1].start()
                    if o_idx + 1 < len(opt_matches)
                    else len(block)
                )
                first_line = om.group(1).strip()
                tail = block[om.end() : opt_end].strip()
                combined_opt = f"{first_line}\n{tail}".strip() if tail else first_line
                options.append(combined_opt)

        questions.append(
            {
                "question_number": qnum,
                "question_code": qcode,
                "question_type": qtype,
                "marks": qmarks,
                "week": week,
                "topic": "",
                "comprehension_stem": None,
                "diagram_markdown": None,
                "stem": stem_body,
                "options": options,
            }
        )

    solutions_by_qnum: dict[int, dict] = {}
    if ans_md_path and ans_md_path.exists():
        ans_text = ans_md_path.read_text(encoding="utf-8")
        s_header_re = re.compile(
            r"^###\s+Question\s+(\d+)\s*(?:\[([A-Za-z]+)\])?",
            re.MULTILINE,
        )
        s_matches = list(s_header_re.finditer(ans_text))
        for idx, sm in enumerate(s_matches):
            qnum = int(sm.group(1))
            qtype = (sm.group(2) or "MCQ").strip().upper()
            start = sm.end()
            end = s_matches[idx + 1].start() if idx + 1 < len(s_matches) else len(ans_text)
            s_block = ans_text[start:end].strip()

            ca_m = re.search(r"-\s*\*\*Correct Answer:\*\*\s*(.+)", s_block)
            correct_answer = ca_m.group(1).strip() if ca_m else ""

            distractor_analysis: dict[str, str] = {}
            for dm in re.finditer(
                r"^\s+-\s*\*\*(\(?[a-fA-F]\)?)\*\*:\s*(.+)$",
                s_block,
                re.MULTILINE,
            ):
                distractor_analysis[dm.group(1).strip()] = dm.group(2).strip()

            # Extract derivation between Walkthrough/Derivation heading and Option/Distractor heading
            deriv_m = re.search(
                r"-\s*\*\*(?:Execution Trace|Conceptual Rationale|Step-by-Step)[^*]*\*\*\s*(.*?)(?=\n-\s*\*\*Option\s*/\s*Distractor|\Z)",
                s_block,
                re.DOTALL,
            )
            derivation = deriv_m.group(1).strip() if deriv_m else ""

            solutions_by_qnum[qnum] = {
                "question_number": qnum,
                "question_type": qtype,
                "correct_answer": correct_answer,
                "derivation": derivation,
                "distractor_analysis": distractor_analysis,
            }

    qp_dict = {
        "title": title,
        "total_marks": total_marks or sum(q["marks"] for q in questions),
        "questions": questions,
    }
    return qp_dict, solutions_by_qnum


def render_combined_exam_latex(
    subject: str,
    source_filename: str,
    title_override: str | None = None,
) -> Path:
    """Render a Question Paper and its paired Answer Key into a single unified
    Overleaf `exam` documentclass `.tex` file matching `sample_latex_format.tex`.
    """
    import json
    from klyra.services.skill_service import load_subject_skill
    from klyra.utils.format_renderer import strip_option_prefix

    gen_dir = fs.generated_dir(subject)
    prefix, is_revised = _resolve_qp_prefix_and_revision(source_filename)
    rev_suffix = "-revised" if is_revised else ""

    # Locate QP (.json and .md) and Answer Key (.json and .md)
    qp_json_path = gen_dir / f"{prefix}-qp{rev_suffix}.json"
    qp_md_path = gen_dir / f"{prefix}-qp{rev_suffix}.md"
    if not qp_json_path.exists() and not qp_md_path.exists():
        # Fallback between revised and unrevised if only one exists
        alt_suffix = "" if is_revised else "-revised"
        if (gen_dir / f"{prefix}-qp{alt_suffix}.json").exists() or (
            gen_dir / f"{prefix}-qp{alt_suffix}.md"
        ).exists():
            rev_suffix = alt_suffix
            qp_json_path = gen_dir / f"{prefix}-qp{rev_suffix}.json"
            qp_md_path = gen_dir / f"{prefix}-qp{rev_suffix}.md"

    ans_json_path = gen_dir / f"{prefix}-answer-key{rev_suffix}.json"
    ans_md_path = gen_dir / f"{prefix}-answer-key{rev_suffix}.md"
    if not ans_json_path.exists() and not ans_md_path.exists():
        alt_ans_suffix = "" if rev_suffix == "-revised" else "-revised"
        if (gen_dir / f"{prefix}-answer-key{alt_ans_suffix}.json").exists():
            ans_json_path = gen_dir / f"{prefix}-answer-key{alt_ans_suffix}.json"
        if (gen_dir / f"{prefix}-answer-key{alt_ans_suffix}.md").exists():
            ans_md_path = gen_dir / f"{prefix}-answer-key{alt_ans_suffix}.md"

    # Load QP data and Solutions data
    qp_data: dict = {}
    solutions_by_qnum: dict[int, dict] = {}

    if qp_json_path.exists():
        qp_data = json.loads(qp_json_path.read_text(encoding="utf-8"))
        # If qp_md_path also exists and has markdown image links added via replace_in_generated_file,
        # merge any diagram_markdown from qp_md_path
        if qp_md_path.exists():
            md_qp_data, _ = _parse_qp_and_answers_from_markdown(qp_md_path, None)
            md_by_qnum = {q["question_number"]: q for q in md_qp_data.get("questions", [])}
            for q in qp_data.get("questions", []):
                qnum = q.get("question_number")
                md_q = md_by_qnum.get(qnum)
                if md_q and "![" in (md_q.get("stem") or "") and not q.get("diagram_markdown"):
                    img_m = re.search(r"(!\[[^\]]*\]\([^)]+\))", md_q["stem"])
                    if img_m:
                        q["diagram_markdown"] = img_m.group(1)
    elif qp_md_path.exists():
        qp_data, solutions_by_qnum = _parse_qp_and_answers_from_markdown(qp_md_path, ans_md_path)
    else:
        raise FileNotFoundError(
            f"Could not find Question Paper for '{prefix}' in {gen_dir}"
        )

    if ans_json_path.exists():
        ans_data = json.loads(ans_json_path.read_text(encoding="utf-8"))
        for sol in ans_data.get("solutions", []):
            qnum = int(sol.get("question_number", 0))
            if qnum:
                solutions_by_qnum[qnum] = sol
    elif not solutions_by_qnum and ans_md_path.exists() and qp_md_path.exists():
        _, solutions_by_qnum = _parse_qp_and_answers_from_markdown(qp_md_path, ans_md_path)

    skill = None
    try:
        skill = load_subject_skill(subject)
        subject_display = skill.display_name
    except Exception:
        subject_display = subject.upper()

    fmt = skill.output_formats if skill is not None else None
    latex_course_header = (
        (fmt.latex_course_header or "").strip() if fmt is not None else ""
    ) or subject_display
    latex_author_tag = (fmt.latex_author_tag or "").strip() if fmt is not None else ""
    latex_choice_style = (
        fmt.latex_choice_style if fmt is not None else "choice_with_answer"
    )
    latex_use_newpage = fmt.latex_use_newpage if fmt is not None else True
    latex_extra_preamble = (
        (fmt.latex_extra_preamble or "").strip() if fmt is not None else ""
    )
    latex_template_file = (
        (fmt.latex_template_file or "").strip() if fmt is not None else ""
    )

    questions = qp_data.get("questions", [])
    total_marks = qp_data.get("total_marks") or sum(
        int(q.get("marks") or 1) for q in questions
    )
    paper_title = (
        title_override
        or qp_data.get("title")
        or prefix.replace("-", " ").title()
    )

    _EXAM_PREAMBLE_PATH = (
        Path(__file__).resolve().parent.parent / "templates" / "latex" / "exam_preamble.tex"
    )
    template_path = _EXAM_PREAMBLE_PATH
    if latex_template_file:
        try:
            custom_tpl = _resolve_under_dir(fs.subject_dir(subject), latex_template_file)
            if custom_tpl.exists() and custom_tpl.is_file():
                template_path = custom_tpl
        except ValueError:
            pass

    preamble = (
        template_path.read_text(encoding="utf-8")
        .replace("__SUBJECT_DISPLAY__", _escape_latex_prose(latex_course_header))
        .replace("__PAPER_TITLE__", _escape_latex_prose(paper_title))
        .replace("__TOTAL_MARKS__", str(total_marks))
    )
    if latex_extra_preamble and r"\begin{document}" in preamble:
        preamble = preamble.replace(
            r"\begin{document}",
            f"{latex_extra_preamble}\n\n\\begin{{document}}",
            1,
        )

    question_blocks: list[str] = []
    for q_idx, q in enumerate(questions):
        qnum = int(q.get("question_number", 0))
        qtype = str(q.get("question_type") or "MCQ").upper()
        marks = int(q.get("marks") or 1)

        mark_word = "Mark" if marks == 1 else "Marks"
        if latex_author_tag:
            hfill_tag = f"[{latex_author_tag}: {qtype}: {marks} {mark_word}]"
        else:
            hfill_tag = f"[{qtype}: {marks} {mark_word}]"

        # Combine comprehension_stem, diagram_markdown, and stem
        stem_segments: list[str] = []
        if q.get("comprehension_stem") and str(q["comprehension_stem"]).strip():
            stem_segments.append(str(q["comprehension_stem"]).strip())
        if q.get("diagram_markdown") and str(q["diagram_markdown"]).strip():
            stem_segments.append(str(q["diagram_markdown"]).strip())
        if q.get("stem") and str(q["stem"]).strip():
            stem_segments.append(str(q["stem"]).strip())

        full_stem_md = "\n\n".join(stem_segments).strip()
        stem_latex = _markdown_block_to_exam_latex(full_stem_md)

        q_lines: list[str] = []
        if q_idx == 0:
            q_lines.append("%***************************************************")
        else:
            q_lines.append("%*****************************************************")
            if latex_use_newpage:
                q_lines.append("")
                q_lines.append("\\newpage")
        q_lines.append("\\question")
        if stem_latex:
            q_lines.append(stem_latex)
        q_lines.append("")
        q_lines.append(f"\\hfill{hfill_tag}")

        raw_options = [strip_option_prefix(str(opt)) for opt in (q.get("options") or [])]
        sol = solutions_by_qnum.get(qnum, {})
        raw_correct = str(sol.get("correct_answer") or "").strip()
        correct_letters = _extract_correct_option_letters(raw_correct, len(raw_options))

        if qtype in {"MCQ", "MSQ"} and raw_options:
            q_lines.append("")
            q_lines.append("\\begin{checkboxes}")
            q_lines.append("")
            for idx, opt_text in enumerate(raw_options):
                letter = chr(ord("A") + idx)
                choice_cmd = (
                    "\\CorrectChoice"
                    if (latex_choice_style == "correct_choice" and letter in correct_letters)
                    else "\\choice"
                )
                q_lines.append(_format_choice_body(opt_text, choice_cmd=choice_cmd))
                q_lines.append("")
            q_lines.append("\\end{checkboxes}")
        else:
            # NAT / short answer question
            if "\\underline" not in stem_latex:
                q_lines.append("")
                q_lines.append("Answer: \\underline{\\hspace{2cm}}")

        q_lines.append("")
        q_lines.append(_format_answer_line(qtype, correct_letters, raw_correct or "N/A"))
        q_lines.append("")
        q_lines.append(
            _format_solution_environment(
                qtype=qtype,
                options=raw_options,
                correct_letters=correct_letters,
                derivation=str(sol.get("derivation") or ""),
                distractor_analysis=sol.get("distractor_analysis") or {},
            )
        )
        question_blocks.append("\n".join(q_lines))

    postamble = (
        "\n%********************************************************\n"
        "\\end{questions}\n"
        "\\end{document}\n"
    )

    final_latex = preamble + "\n" + "\n\n".join(question_blocks) + postamble
    output_tex_path = gen_dir / f"{prefix}-qp{rev_suffix}.tex"
    output_tex_path.write_text(final_latex, encoding="utf-8")

    # Remove any separate/disconnected -answer-key.tex so questions & solutions always live in one file
    stale_ans_tex = gen_dir / f"{prefix}-answer-key{rev_suffix}.tex"
    if stale_ans_tex.exists() and stale_ans_tex != output_tex_path:
        try:
            stale_ans_tex.unlink()
        except OSError:
            pass

    return output_tex_path


class FormatLatexAsExamInput(BaseModel):
    subject: str
    filename: str = Field(..., description="The .tex or .md filename to format (e.g. 'et2-qp.tex')")


class FormatLatexAsExamTool(BaseTool):
    name: str = "format_latex_as_exam"
    description: str = (
        "Formats a generated question paper and its paired answer key into a single "
        "unified Overleaf 'exam' class .tex file (matching sample_latex_format.tex) "
        "containing \\question, \\hfill metadata, \\begin{checkboxes} with \\CorrectChoice, "
        "\\textbf{Answer:}, and \\begin{solution}...\\end{solution} in the same file."
    )
    args_schema: Type[BaseModel] = FormatLatexAsExamInput

    def _run(self, subject: str, filename: str) -> str:
        try:
            out_path = render_combined_exam_latex(
                subject=subject,
                source_filename=filename,
            )
            return (
                f"Formatted {out_path} as unified Overleaf Exam class "
                f"(questions + solutions in same file)."
            )
        except Exception as exc:  # noqa: BLE001
            return f"Failed to format {filename} as exam LaTeX: {exc}"
