"""Pre/post-process Markdown between Pandoc GFM output and MkDocs Python-Markdown.

Handles two incompatibilities between Pandoc 3.x GFM output and Python-Markdown:
1. Preserves MkDocs Material admonition (!!! ...) and pymdownx.details (???/???+)
   blocks across Pandoc using Base64-header HTML comment sentinels.
2. Normalizes Pandoc's 2-space bullet list indentation (nested lists, task lists,
   continuation paragraphs, and indented code blocks) to Python-Markdown's required
   4-space indentation, and strips Pandoc's extra space on opening code fences.
"""

from __future__ import annotations

import base64
import re
import sys
from dataclasses import dataclass
from pathlib import Path

# Match MkDocs admonition (!!! ...) and pymdownx.details (??? / ???+ ...) headers.
ADMONITION_HEADER_RE = re.compile(
    r"^(?:"
    r'!!! ?[\w\-]+(?: +[\w\-]+)*(?: +".*?")?'
    r"|"
    r'\?{3}\+? ?(?:(?:[\w\-]+(?: +[\w\-]+)*)? +".*?"|[\w\-]+(?: +[\w\-]+)*)'
    r") *$"
)
FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")
START_MARKER_RE = re.compile(r"^<!-- GURPLE_ADMONITION_START ([A-Za-z0-9+/=]+) -->\s*$")
END_MARKER_RE = re.compile(r"^<!-- GURPLE_ADMONITION_END -->\s*$")
THEMATIC_BREAK_RE = re.compile(r"^(?:(?:-[ ]*){3,}|(?:\*[ ]*){3,}|(?:_[ ]*){3,})$")
BULLET_ITEM_RE = re.compile(r"^([-*+])(?:( +)(.*))?$")
ORDERED_ITEM_RE = re.compile(r"^(\d+[.)])(?:( +)(.*))?$")


@dataclass(frozen=True)
class _ListFrame:
    in_marker_col: int
    in_content_col: int
    out_marker_col: int
    out_content_col: int


def _parse_fence_open(text: str) -> tuple[str, int, str] | None:
    match = FENCE_OPEN_RE.match(text)
    if not match:
        return None
    marker, info = match.group(1), match.group(2)
    char = marker[0]
    if char == "`" and "`" in info:
        return None
    return (char, len(marker), info)


def _is_fence_close(text: str, char: str, length: int) -> bool:
    return bool(re.match(rf"^ {{0,3}}{re.escape(char)}{{{length},}}\s*$", text))


def _update_fence(line: str, fence: tuple[str, int] | None) -> tuple[str, int] | None:
    if fence is None:
        stripped = line.lstrip(" ")
        if len(line) - len(stripped) > 3:
            return None
        parsed = _parse_fence_open(stripped)
        if parsed is None:
            return None
        return (parsed[0], parsed[1])

    char, length = fence
    if _is_fence_close(line, char, length):
        return None
    return fence


def _dedent_admonition_line(line: str) -> str | None:
    if line.startswith("    "):
        return line[4:]
    if line.startswith("\t"):
        return line[1:]
    if line[:4].startswith((" \t", "  \t", "   \t")):
        return line[line.index("\t") + 1 :]
    return None


def wrap_admonitions(lines: list[str]) -> list[str]:
    """Convert top-level admonition blocks into sentinel-delimited plain Markdown."""
    out: list[str] = []
    fence: tuple[str, int] | None = None
    i = 0
    total = len(lines)

    while i < total:
        line = lines[i]
        if fence is not None:
            out.append(line)
            fence = _update_fence(line, fence)
            i += 1
            continue

        new_fence = _update_fence(line, None)
        if new_fence is not None:
            out.append(line)
            fence = new_fence
            i += 1
            continue

        if ADMONITION_HEADER_RE.match(line):
            header = line.rstrip()
            body: list[str] = []
            j = i + 1
            while j < total:
                nxt = lines[j]
                if nxt.strip() == "":
                    body.append("")
                    j += 1
                    continue
                dedented = _dedent_admonition_line(nxt)
                if dedented is not None:
                    body.append(dedented)
                    j += 1
                else:
                    break

            trailing_blanks = 0
            while body and body[-1] == "":
                body.pop()
                trailing_blanks += 1
            j -= trailing_blanks

            wrapped_body = wrap_admonitions(body)
            encoded = base64.b64encode(header.encode("utf-8")).decode("ascii")

            if out and out[-1] != "":
                out.append("")
            out.append(f"<!-- GURPLE_ADMONITION_START {encoded} -->")
            out.append("")
            if wrapped_body:
                out.extend(wrapped_body)
                out.append("")
            out.append("<!-- GURPLE_ADMONITION_END -->")
            if j < total and lines[j].strip() != "":
                out.append("")

            i = j
            continue

        out.append(line)
        i += 1

    return out


def normalize_lists_and_fences(lines: list[str]) -> list[str]:
    """Convert Pandoc 2-space list indentation to 4 spaces and clean fence headers."""
    out: list[str] = []
    stack: list[_ListFrame] = []
    # (in_col, out_col, fence_char, fence_len) when inside a fenced code block
    fence: tuple[int, int, str, int] | None = None

    for line in lines:
        if fence is not None:
            in_col, out_col, char, length = fence
            if line.strip() == "":
                out.append("")
                continue
            leading = len(line) - len(line.lstrip(" "))
            strip_n = min(leading, in_col)
            content = line[strip_n:]
            out.append(" " * out_col + content)
            if _is_fence_close(content, char, length):
                fence = None
            continue

        if line.strip() == "":
            out.append("")
            continue

        leading = len(line) - len(line.lstrip(" "))
        rest = line[leading:]

        while stack and leading < stack[-1].in_content_col:
            stack.pop()

        base_in = stack[-1].in_content_col if stack else 0
        base_out = stack[-1].out_content_col if stack else 0
        rel = leading - base_in
        out_col = base_out + rel

        if not THEMATIC_BREAK_RE.match(rest):
            bullet_match = BULLET_ITEM_RE.match(rest)
            if bullet_match:
                marker, spaces, content = (
                    bullet_match.group(1),
                    bullet_match.group(2),
                    bullet_match.group(3),
                )
                in_step = (1 + len(spaces)) if spaces is not None else 2
                in_content_col = leading + in_step
                out_content_col = out_col + 4
                stack.append(
                    _ListFrame(
                        in_marker_col=leading,
                        in_content_col=in_content_col,
                        out_marker_col=out_col,
                        out_content_col=out_content_col,
                    )
                )
                if content is None:
                    out.append(" " * out_col + marker)
                else:
                    parsed = _parse_fence_open(content)
                    if parsed is not None:
                        f_char, f_len, f_info = parsed
                        clean_info = f_info[1:] if f_info.startswith(" ") else f_info
                        out.append(
                            " " * out_col + marker + "   " + f_char * f_len + clean_info
                        )
                        fence = (in_content_col, out_content_col, f_char, f_len)
                    else:
                        out.append(" " * out_col + marker + " " + content)
                continue

            ordered_match = ORDERED_ITEM_RE.match(rest)
            if ordered_match:
                marker, spaces, content = (
                    ordered_match.group(1),
                    ordered_match.group(2),
                    ordered_match.group(3),
                )
                in_step = (
                    (len(marker) + len(spaces))
                    if spaces is not None
                    else max(4, len(marker) + 1)
                )
                out_step = max(4, len(marker) + 1)
                in_content_col = leading + in_step
                out_content_col = out_col + out_step
                stack.append(
                    _ListFrame(
                        in_marker_col=leading,
                        in_content_col=in_content_col,
                        out_marker_col=out_col,
                        out_content_col=out_content_col,
                    )
                )
                if content is None:
                    out.append(" " * out_col + marker)
                else:
                    parsed = _parse_fence_open(content)
                    if parsed is not None:
                        f_char, f_len, f_info = parsed
                        clean_info = f_info[1:] if f_info.startswith(" ") else f_info
                        pad = " " * (out_step - len(marker))
                        out.append(
                            " " * out_col + marker + pad + f_char * f_len + clean_info
                        )
                        fence = (in_content_col, out_content_col, f_char, f_len)
                    else:
                        out.append(" " * out_col + rest)
                continue

        if rel <= 3 or (not stack and leading % 4 == 0):
            parsed = _parse_fence_open(rest)
            if parsed is not None:
                f_char, f_len, f_info = parsed
                clean_info = f_info[1:] if f_info.startswith(" ") else f_info
                out.append(" " * out_col + f_char * f_len + clean_info)
                fence = (leading, out_col, f_char, f_len)
                continue

        out.append(" " * out_col + rest)

    return out


def unwrap_admonitions(lines: list[str]) -> list[str]:
    """Restore sentinel-delimited blocks into 4-space-indented MkDocs admonitions."""
    out: list[str] = []
    stack: list[tuple[str, list[str], tuple[str, int] | None]] = []
    top_fence: tuple[str, int] | None = None

    for line in lines:
        current_fence = stack[-1][2] if stack else top_fence

        if current_fence is None:
            start_match = START_MARKER_RE.match(line)
            if start_match:
                header = base64.b64decode(start_match.group(1)).decode("utf-8")
                stack.append((header, [], None))
                continue

            if stack and END_MARKER_RE.match(line):
                header, body, _ = stack.pop()
                while body and body[0] == "":
                    body.pop(0)
                while body and body[-1] == "":
                    body.pop()

                rendered = [header]
                for body_line in body:
                    rendered.append(f"    {body_line}" if body_line else "")

                target = stack[-1][1] if stack else out
                target.extend(rendered)
                continue

        next_fence = _update_fence(line, current_fence)
        if stack:
            header, body, _ = stack[-1]
            body.append(line)
            stack[-1] = (header, body, next_fence)
        else:
            out.append(line)
            top_fence = next_fence

    while stack:
        header, body, _ = stack.pop(0)
        out.append(header)
        for body_line in body:
            out.append(f"    {body_line}" if body_line else "")

    return out


def transform(text: str, mode: str) -> str:
    lines = text.splitlines()
    if mode == "pre":
        result = wrap_admonitions(lines)
    else:
        result = unwrap_admonitions(normalize_lists_and_fences(lines))
    trailing_newline = "\n" if text.endswith("\n") else ""
    return "\n".join(result) + trailing_newline


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in {"pre", "post"}:
        sys.stderr.write("Usage: python pandoc_mkdocs.py <pre|post> <markdown-file>\n")
        return 2

    mode, path_arg = argv[1], argv[2]
    path = Path(path_arg)
    updated = transform(path.read_text(encoding="utf-8"), mode)
    path.write_text(updated, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
