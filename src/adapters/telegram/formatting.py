from __future__ import annotations

import html
import re

_FENCE_START_RE = re.compile(r"^[ \t]{0,3}(```+|~~~+)(.*)$")
_HEADING_RE = re.compile(r"^[ \t]{0,3}(#{1,6})\s+(.*)$")
_UNORDERED_LIST_RE = re.compile(r"^[ \t]{0,3}[-*+]\s+(.*)$")
_ORDERED_LIST_RE = re.compile(r"^[ \t]{0,3}(\d+)[.)]\s+(.*)$")
_BLOCKQUOTE_RE = re.compile(r"^[ \t]{0,3}>\s?(.*)$")
_H_RULE_RE = re.compile(r"^[ \t]{0,3}(?:[-*_][ \t]*){3,}$")

_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_STRIKE_RE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_BOLD_STAR_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_BOLD_UNDER_RE = re.compile(r"__(?=\S)(.+?)(?<=\S)__")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*(?=\S)(.+?)(?<=\S)\*(?!\*)")


def _stash_placeholder(placeholders: dict[str, str], value: str) -> str:
    token = f"\x00TG_PLACEHOLDER_{len(placeholders)}\x00"
    placeholders[token] = value
    return token


def _render_inline_markdown(text: str) -> str:
    if not text:
        return ""

    placeholders: dict[str, str] = {}

    def repl_code_span(match: re.Match[str]) -> str:
        code = match.group(1)
        return _stash_placeholder(placeholders, f"<code>{html.escape(code, quote=False)}</code>")

    def repl_link(match: re.Match[str]) -> str:
        label = html.escape(match.group(1), quote=False)
        url = html.escape(match.group(2), quote=True)
        return _stash_placeholder(placeholders, f'<a href="{url}">{label}</a>')

    text = _CODE_SPAN_RE.sub(repl_code_span, text)
    text = _LINK_RE.sub(repl_link, text)

    escaped = html.escape(text, quote=False)
    escaped = _STRIKE_RE.sub(r"<s>\1</s>", escaped)
    escaped = _BOLD_STAR_RE.sub(r"<b>\1</b>", escaped)
    escaped = _BOLD_UNDER_RE.sub(r"<b>\1</b>", escaped)
    escaped = _ITALIC_STAR_RE.sub(r"<i>\1</i>", escaped)

    for token, value in placeholders.items():
        escaped = escaped.replace(token, value)
    return escaped


def _render_text_line(line: str) -> str:
    stripped = line.strip()
    if not stripped:
        return ""

    if _H_RULE_RE.match(line):
        return "--------"

    heading_match = _HEADING_RE.match(line)
    if heading_match:
        heading_body = _render_inline_markdown(heading_match.group(2).strip())
        return f"<b>{heading_body}</b>"

    blockquote_match = _BLOCKQUOTE_RE.match(line)
    if blockquote_match:
        quote_body = _render_inline_markdown(blockquote_match.group(1).strip())
        return f"<i>| {quote_body}</i>" if quote_body else "<i>|</i>"

    unordered_match = _UNORDERED_LIST_RE.match(line)
    if unordered_match:
        item = _render_inline_markdown(unordered_match.group(1).strip())
        return f"- {item}" if item else "-"

    ordered_match = _ORDERED_LIST_RE.match(line)
    if ordered_match:
        number = ordered_match.group(1)
        item = _render_inline_markdown(ordered_match.group(2).strip())
        return f"{number}. {item}" if item else f"{number}."

    return _render_inline_markdown(line)


def _render_code_block(code: str) -> str:
    return f"<pre>{html.escape(code, quote=False)}</pre>"


def _markdown_to_telegram_html(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized:
        return ""

    rendered_lines: list[str] = []
    in_code_block = False
    code_lines: list[str] = []
    fence_token = ""
    fence_char = ""
    fence_len = 0

    for line in normalized.split("\n"):
        if not in_code_block:
            fence_start = _FENCE_START_RE.match(line)
            if fence_start:
                fence_token = fence_start.group(1)
                fence_char = fence_token[0]
                fence_len = len(fence_token)
                in_code_block = True
                code_lines = []
                continue
            rendered_lines.append(_render_text_line(line))
            continue

        stripped = line.lstrip()
        if stripped.startswith(fence_char * fence_len):
            rendered_lines.append(_render_code_block("\n".join(code_lines)))
            in_code_block = False
            fence_token = ""
            fence_char = ""
            fence_len = 0
            code_lines = []
            continue
        code_lines.append(line)

    if in_code_block:
        rendered_lines.append(_render_text_line(fence_token))
        rendered_lines.extend(_render_text_line(code_line) for code_line in code_lines)

    return "\n".join(rendered_lines)
