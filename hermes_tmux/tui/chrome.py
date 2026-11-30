"""Borderless 4-band layout chrome: title bar, hints, minibuffer, headers, columns."""

from __future__ import annotations

from typing import List, Optional, Sequence, Tuple, Union

from . import sanitize, tokens, width as width_mod


def _as_lines(value: Union[str, Sequence[str]]) -> List[str]:
    if isinstance(value, str):
        return value.split("\n") if value else []
    return list(value)


def lr_line(
    left: str,
    right: str,
    width: int,
    *,
    fill: str = " ",
    min_gap: int = 1,
    ellipsis: str = "\u2026",
) -> str:
    """Place ``left`` on the left and ``right`` on the right within ``width`` columns."""
    if width <= 0:
        return ""
    fill_ch = fill[0] if fill else " "
    rw = width_mod.visible_width(right)
    if not right:
        clipped = width_mod.clip_ansi(left, width, ellipsis=ellipsis)
        lw = width_mod.visible_width(clipped)
        return clipped + fill_ch * max(0, width - lw)
    if rw >= width:
        return width_mod.clip_ansi(right, width, ellipsis=ellipsis)
    avail_left = max(0, width - rw - max(0, min_gap))
    left_clipped = width_mod.clip_ansi(left, avail_left, ellipsis=ellipsis) if avail_left > 0 else ""
    lw = width_mod.visible_width(left_clipped)
    gap = max(0, width - lw - rw)
    return left_clipped + (fill_ch * gap) + right


def title_bar(
    title: str,
    right: str = "",
    *,
    width: int,
    subtitle: str = "",
    color: bool = True,
    palette: Optional[tokens.Palette] = None,
    ascii_mode: bool = False,
    bold: bool = True,
) -> str:
    """Render top-band title bar with optional subtitle and right-aligned status."""
    pal = palette or tokens.PALETTE
    g = tokens.glyphs(ascii_mode)
    safe_title = sanitize.sanitize_single_line(title).upper()
    styled_left = tokens.sgr(safe_title, fg=pal.primary, bold=bold, enabled=color)
    if subtitle:
        safe_sub = sanitize.sanitize_single_line(subtitle)
        if safe_sub:
            styled_left += tokens.sgr(f" {g.mid_dot} {safe_sub}", fg=pal.dim, enabled=color)
    safe_right = sanitize.sanitize_single_line(right)
    styled_right = tokens.sgr(safe_right, fg=pal.dim, enabled=color) if safe_right else ""
    return lr_line(styled_left, styled_right, width, ellipsis=g.ellipsis)


def hints_bar(
    hints: Sequence[Tuple[str, str]],
    width: int = 80,
    *,
    right: str = "",
    clickable: bool = False,
    color: bool = True,
    palette: Optional[tokens.Palette] = None,
    ascii_mode: bool = False,
    sep: str = "  ",
) -> str:
    """Render bottom-band keybinding hints within ``width`` columns."""
    if width <= 0:
        return ""
    pal = palette or tokens.PALETTE
    ell = tokens.glyphs(ascii_mode).ellipsis
    parts: List[str] = []
    for key, label in hints:
        k = sanitize.sanitize_single_line(key)
        lbl = sanitize.sanitize_single_line(label)
        if not k and not lbl:
            continue
        if clickable:
            k_str = tokens.sgr("[%s]" % k, fg=pal.blue, bold=True, enabled=color) if k else ""
        else:
            k_str = tokens.sgr(k, fg=pal.primary, enabled=color) if k else ""
        l_str = tokens.sgr(lbl, fg=pal.dim, enabled=color) if lbl else ""
        if k_str and l_str:
            parts.append("%s %s" % (k_str, l_str))
        else:
            parts.append(k_str or l_str)
    joined = sep.join(parts)
    if not clickable and joined:
        joined = " " + joined
    safe_right = sanitize.sanitize_single_line(right)
    if safe_right:
        styled_right = tokens.sgr(safe_right, fg=pal.dim, enabled=color)
        return lr_line(joined, styled_right, width, ellipsis=ell)
    return width_mod.clip_ansi(joined, width, ellipsis=ell)


def minibuffer_bar(
    prompt: str = "",
    value: str = "",
    *,
    width: int,
    active: Optional[bool] = None,
    color: bool = True,
    palette: Optional[tokens.Palette] = None,
    ascii_mode: bool = False,
    cursor: Optional[bool] = None,
) -> str:
    """Render an interactive prompt/filter bar for the bottom band."""
    if width <= 0:
        return ""
    if not prompt and not value:
        return ""
    pal = palette or tokens.PALETTE
    g = tokens.glyphs(ascii_mode)
    is_active = active if active is not None else (cursor if cursor is not None else True)
    safe_prompt = sanitize.sanitize_single_line(prompt)
    safe_val = sanitize.defuse(value).replace("\n", " ").replace("\r", "")
    cursor_str = tokens.sgr(g.input_cursor, fg=pal.blue, enabled=color) if is_active else ""
    p_str = tokens.sgr(safe_prompt, fg=pal.blue, bold=True, enabled=color) if safe_prompt else ""
    v_str = safe_val + cursor_str
    line = "%s %s" % (p_str, v_str) if safe_prompt else v_str
    return width_mod.clip_ansi(line, width, ellipsis=g.ellipsis)


def section_header(
    label: str,
    *,
    width: int,
    count: Optional[int] = None,
    rule: bool = False,
    indent: int = 2,
    color: bool = True,
    palette: Optional[tokens.Palette] = None,
    ascii_mode: bool = False,
) -> str:
    """Render a borderless section header (clean uppercase dim by default, or with rule)."""
    if width <= 0:
        return ""
    pal = palette or tokens.PALETTE
    g = tokens.glyphs(ascii_mode)
    safe_label = sanitize.sanitize_single_line(label)
    if not rule:
        prefix = " " * max(0, int(indent))
        text = prefix + safe_label.upper()
        text_clipped = width_mod.clip(text, width, ellipsis=g.ellipsis)
        return tokens.sgr(text_clipped, fg=pal.dim, bold=False, enabled=color)
    text = "%s (%d)" % (safe_label, count) if count is not None else safe_label
    text_clipped = width_mod.clip(text, width, ellipsis=g.ellipsis)
    tw = width_mod.cell_width(text_clipped)
    styled_label = tokens.sgr(text_clipped, fg=pal.dim, bold=True, enabled=color)
    rem = width - tw - 1
    if rem <= 0:
        return styled_label
    rule_str = tokens.sgr(g.rule * rem, fg=pal.grey, enabled=color)
    return "%s %s" % (styled_label, rule_str)


def split_columns(
    left_lines: Sequence[str],
    right_lines: Sequence[str],
    width: int,
    *,
    left_width: Optional[int] = None,
    gap: int = 2,
    sep: str = "",
    ascii_mode: bool = False,
) -> List[str]:
    """Render two borderless side-by-side columns within ``width``."""
    if width <= 0:
        return []
    ell = tokens.glyphs(ascii_mode).ellipsis
    sep_w = width_mod.visible_width(sep)
    gap = max(0, gap)
    mid_total = gap + sep_w
    if left_width is None:
        lw = max(1, (width - mid_total) // 2)
    else:
        lw = max(1, min(left_width, max(1, width - mid_total - 1)))
    rw = max(0, width - lw - mid_total)
    n = max(len(left_lines), len(right_lines))
    out: List[str] = []
    spacer = (" " * (gap // 2)) + sep + (" " * (gap - gap // 2)) if sep else (" " * gap)
    for i in range(n):
        l_raw = left_lines[i] if i < len(left_lines) else ""
        r_raw = right_lines[i] if i < len(right_lines) else ""
        l_clip = width_mod.clip_ansi(l_raw, lw, ellipsis=ell)
        l_pad = l_clip + (" " * max(0, lw - width_mod.visible_width(l_clip)))
        if rw > 0:
            r_clip = width_mod.clip_ansi(r_raw, rw, ellipsis=ell)
            out.append(width_mod.clip_ansi(l_pad + spacer + r_clip, width, ellipsis=ell))
        else:
            out.append(width_mod.clip_ansi(l_pad, width, ellipsis=ell))
    return out


def compose_frame(
    header: Union[str, Sequence[str]],
    body: Sequence[str],
    footer: Union[str, Sequence[str]],
    *,
    width: int,
    height: int,
    notice: Optional[str] = None,
    ascii_mode: bool = False,
) -> str:
    """Compose a 4-band borderless frame: header, optional notice, body, footer."""
    if height <= 0 or width <= 0:
        return ""
    ell = tokens.glyphs(ascii_mode).ellipsis
    head_lines = _as_lines(header)
    foot_lines = _as_lines(footer)
    notice_lines = [notice] if notice else []

    fixed_count = len(head_lines) + len(notice_lines) + len(foot_lines)
    if fixed_count >= height:
        combined = (head_lines + notice_lines + foot_lines)[:height]
        return "\n".join(width_mod.clip_ansi(ln, width, ellipsis=ell) for ln in combined)

    body_budget = height - fixed_count
    body_slice = list(body[:body_budget])
    while len(body_slice) < body_budget:
        body_slice.append("")

    all_lines = head_lines + notice_lines + body_slice + foot_lines
    return "\n".join(width_mod.clip_ansi(ln, width, ellipsis=ell) for ln in all_lines)
