"""Reusable borderless TUI components: viewport, table, tree, inspector, overlays."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

from . import sanitize, tokens, width as width_mod


@dataclass
class ViewportState:
    """Scrollable list/table viewport state."""

    offset: int = 0
    selected: int = 0
    total: int = 0
    height: int = 1

    def clamp(self) -> None:
        self.total = max(0, int(self.total))
        self.height = max(1, int(self.height))
        if self.total == 0:
            self.selected = 0
            self.offset = 0
            return
        self.selected = max(0, min(self.selected, self.total - 1))
        max_offset = max(0, self.total - self.height)
        self.offset = max(0, min(self.offset, max_offset))

    def scroll_into_view(self) -> None:
        self.clamp()
        if self.total == 0:
            return
        if self.selected < self.offset:
            self.offset = self.selected
        elif self.selected >= self.offset + self.height:
            self.offset = self.selected - self.height + 1
        self.clamp()

    def move(self, delta: int) -> None:
        self.selected += int(delta)
        self.scroll_into_view()

    def page(self, delta: int) -> None:
        step = max(1, self.height - 1)
        self.selected += int(delta) * step
        self.scroll_into_view()

    def visible_slice(self) -> Tuple[int, int]:
        self.clamp()
        return self.offset, min(self.total, self.offset + self.height)


def _col_spec(col: Any) -> Tuple[str, Optional[int], str]:
    if isinstance(col, str):
        return col, None, "left"
    if isinstance(col, dict):
        return str(col.get("header", "")), col.get("width"), str(col.get("align", "left"))
    if isinstance(col, (tuple, list)):
        hdr = str(col[0]) if len(col) > 0 else ""
        w = col[1] if len(col) > 1 else None
        al = str(col[2]) if len(col) > 2 else "left"
        return hdr, w, al
    return (
        str(getattr(col, "header", "")),
        getattr(col, "width", None),
        str(getattr(col, "align", "left")),
    )


def _compute_col_widths(
    specs: Sequence[Tuple[str, Optional[int], str]],
    rows: Sequence[Sequence[Any]],
    avail: int,
    gap: int,
) -> List[int]:
    n = len(specs)
    if n == 0:
        return []
    total_gap = gap * max(0, n - 1)
    budget = max(n, avail - total_gap)
    widths: List[int] = [0] * n
    flex_indices: List[int] = []
    used = 0
    for idx, (hdr, fixed_w, _align) in enumerate(specs):
        if fixed_w is not None and int(fixed_w) > 0:
            w = int(fixed_w)
            widths[idx] = w
            used += w
        else:
            flex_indices.append(idx)
    if flex_indices:
        rem = max(len(flex_indices), budget - used)
        # Measure natural max width for flex columns
        nat: List[int] = []
        for idx in flex_indices:
            mw = width_mod.cell_width(sanitize.sanitize_single_line(specs[idx][0]))
            for row in rows:
                if idx < len(row):
                    cw = width_mod.visible_width(sanitize.defuse(row[idx]).replace("\n", " "))
                    if cw > mw:
                        mw = cw
            nat.append(max(4, mw))
        total_nat = sum(nat)
        if total_nat <= rem:
            for idx, nw in zip(flex_indices, nat):
                widths[idx] = nw
        else:
            base = rem // len(flex_indices)
            extra = rem % len(flex_indices)
            for pos, idx in enumerate(flex_indices):
                widths[idx] = max(1, base + (1 if pos < extra else 0))
    # Shrink proportionally if fixed widths exceeded budget
    total_w = sum(widths)
    if total_w > budget:
        scale = budget / float(total_w)
        widths = [max(1, int(w * scale)) for w in widths]
        while sum(widths) > budget:
            longest = max(range(n), key=lambda k: widths[k])
            if widths[longest] <= 1:
                break
            widths[longest] -= 1
    return widths


def apply_selected_bg(
    line: str,
    *,
    width: int,
    color: bool = True,
    palette: tokens.Palette = tokens.PALETTE,
) -> str:
    """Pad ``line`` to ``width`` cells and apply ``palette.selected_bg`` across inner resets."""
    if width <= 0:
        return ""
    clipped = width_mod.clip_ansi(line, width)
    vw = width_mod.visible_width(clipped)
    padded = clipped + (" " * max(0, width - vw))
    if not color:
        return padded
    pal = palette or tokens.PALETTE
    bg = int(pal.selected_bg)
    bg_seq = "\x1b[48;5;%dm" % bg
    reset_with_bg = "\x1b[0;48;5;%dm" % bg
    body = padded.replace("\x1b[0m", reset_with_bg)
    return "%s%s\x1b[0m" % (bg_seq, body)


def render_prose_sheet(
    lines: Sequence[str],
    *,
    width: int,
    max_measure: int = 90,
    color: bool = True,
    palette: tokens.Palette = tokens.PALETTE,
    ascii_mode: bool = False,
) -> List[str]:
    """Wrap untrusted/inspect prose to readable measure and prefix with a dim vertical bar."""
    if width <= 0:
        return []
    pal = palette or tokens.PALETTE
    ell = tokens.glyphs(ascii_mode).ellipsis
    wrap_w = min(int(max_measure), max(20, int(width) - 4))
    bar = " | " if ascii_mode else " \u2502 "
    styled_bar = tokens.sgr(bar, fg=pal.grey, enabled=color)
    out: List[str] = []
    for raw in lines:
        safe = sanitize.sanitize_multiline(raw)
        for wrapped in width_mod.wrap_prose(safe, wrap_w):
            out.append(width_mod.clip_ansi(styled_bar + wrapped, width, ellipsis=ell))
    return out


def render_table(
    columns: Sequence[Any],
    rows: Sequence[Sequence[Any]],
    *,
    width: int,
    selected: Optional[int] = None,
    offset: int = 0,
    height: Optional[int] = None,
    color: bool = True,
    ascii_mode: bool = False,
    palette: Optional[tokens.Palette] = None,
    show_header: bool = True,
    gap: int = 2,
) -> List[str]:
    """Render a borderless table with optional selection highlight and viewport slicing."""
    if width <= 0 or not columns:
        return []
    pal = palette or tokens.PALETTE
    g = tokens.glyphs(ascii_mode)
    specs = [_col_spec(c) for c in columns]
    lead_w = 2  # selection indicator + space
    col_widths = _compute_col_widths(specs, rows, max(1, width - lead_w), gap)
    spacer = " " * max(1, gap)
    out: List[str] = []

    if show_header:
        hdr_cells = []
        for (hdr, _w, align), cw in zip(specs, col_widths):
            safe_h = sanitize.sanitize_single_line(hdr)
            hdr_cells.append(width_mod.fit(safe_h, cw, align=align, ellipsis=g.ellipsis))
        hdr_line = (" " * lead_w) + spacer.join(hdr_cells)
        hdr_line = width_mod.clip(hdr_line, width, ellipsis=g.ellipsis)
        out.append(tokens.sgr(hdr_line, fg=pal.dim, bold=True, enabled=color))

    start = max(0, int(offset))
    end = len(rows) if height is None else min(len(rows), start + max(0, int(height) - (1 if show_header else 0)))
    for r_idx in range(start, end):
        row = rows[r_idx]
        is_sel = selected is not None and r_idx == selected
        if is_sel:
            marker = tokens.sgr(g.cursor, fg=pal.blue, bold=True, enabled=color) + " "
        else:
            marker = "  "
        cells: List[str] = []
        for c_idx, ((_hdr, _w, align), cw) in enumerate(zip(specs, col_widths)):
            raw_val = row[c_idx] if c_idx < len(row) else ""
            safe_val = sanitize.sanitize_single_line(raw_val)
            cells.append(width_mod.fit(safe_val, cw, align=align, ellipsis=g.ellipsis))
        line = marker + spacer.join(cells)
        if is_sel:
            line = apply_selected_bg(line, width=width, color=color, palette=pal)
        else:
            line = width_mod.clip(line, width, ellipsis=g.ellipsis)
        out.append(line)
    return out


def render_tree_prefix(depth_is_last: Sequence[bool], *, ascii_mode: bool = False) -> str:
    """Render a tree indentation prefix for a node given ancestor ``is_last`` flags."""
    if not depth_is_last:
        return ""
    g = tokens.glyphs(ascii_mode)
    parts: List[str] = []
    for is_last in depth_is_last[:-1]:
        parts.append(g.tree_empty if is_last else g.tree_vert)
    parts.append(g.tree_last if depth_is_last[-1] else g.tree_branch)
    return "".join(parts)


def render_inspector(
    fields: Sequence[Tuple[str, Any]],
    *,
    width: int,
    title: Optional[str] = None,
    color: bool = True,
    ascii_mode: bool = False,
    palette: Optional[tokens.Palette] = None,
) -> List[str]:
    """Render a key-value detail inspector with wrapped values."""
    if width <= 0:
        return []
    pal = palette or tokens.PALETTE
    g = tokens.glyphs(ascii_mode)
    out: List[str] = []
    if title:
        safe_t = sanitize.sanitize_single_line(title)
        out.append(tokens.sgr(width_mod.clip(safe_t, width, ellipsis=g.ellipsis), fg=pal.blue, bold=True, enabled=color))
    clean_fields = [(sanitize.sanitize_single_line(k), sanitize.sanitize_multiline(v)) for k, v in fields]
    label_w = min(max((width_mod.cell_width(k) for k, _v in clean_fields), default=0), max(8, width // 3))
    val_w = max(8, width - label_w - 2)
    for k, v in clean_fields:
        k_fit = width_mod.fit(k, label_w, ellipsis=g.ellipsis)
        k_styled = tokens.sgr(k_fit, fg=pal.dim, enabled=color)
        wrapped = width_mod.wrap_prose(v, val_w) if v else [""]
        for idx, wline in enumerate(wrapped):
            if idx == 0:
                out.append(width_mod.clip_ansi("%s  %s" % (k_styled, wline), width, ellipsis=g.ellipsis))
            else:
                indent = " " * (label_w + 2)
                out.append(width_mod.clip_ansi(indent + wline, width, ellipsis=g.ellipsis))
    return out


def render_confirm_bar(
    message: str,
    *,
    width: int,
    yes_label: str = "y",
    no_label: str = "n",
    color: bool = True,
    ascii_mode: bool = False,
    palette: Optional[tokens.Palette] = None,
) -> str:
    """Render an inline confirmation prompt bar."""
    if width <= 0:
        return ""
    pal = palette or tokens.PALETTE
    ell = tokens.glyphs(ascii_mode).ellipsis
    safe_msg = sanitize.sanitize_single_line(message).rstrip()
    safe_yes = sanitize.sanitize_single_line(yes_label)
    safe_no = sanitize.sanitize_single_line(no_label)
    low = safe_msg.lower()
    if low.endswith("[y/n]") or low.endswith("[%s/%s]" % (safe_yes.lower(), safe_no.lower())):
        prompt = safe_msg
    else:
        prompt = "%s [%s/%s]" % (safe_msg, safe_yes, safe_no)
    styled = tokens.sgr(prompt, fg=pal.amber, bold=True, enabled=color)
    return width_mod.clip_ansi(styled, width, ellipsis=ell)


def render_help_overlay(
    bindings: Sequence[Tuple[str, str]],
    *,
    width: int,
    height: Optional[int] = None,
    title: str = "Keybindings",
    color: bool = True,
    ascii_mode: bool = False,
    palette: Optional[tokens.Palette] = None,
) -> List[str]:
    """Render a keybinding help overlay matching hxmail render_help styling."""
    if width <= 0:
        return []
    pal = palette or tokens.PALETTE
    g = tokens.glyphs(ascii_mode)
    header = width_mod.clip(sanitize.sanitize_single_line(title).upper(), width, ellipsis=g.ellipsis)
    out: List[str] = [
        tokens.sgr(header, fg=pal.dim, bold=False, enabled=color)
    ]
    key_w = min(max((width_mod.cell_width(sanitize.sanitize_single_line(k)) for k, _d in bindings), default=4), max(6, width // 3))
    for k, desc in bindings:
        sk = width_mod.fit(sanitize.sanitize_single_line(k), key_w, ellipsis=g.ellipsis)
        sd = sanitize.sanitize_single_line(desc)
        k_styled = tokens.sgr(sk, fg=pal.primary, bold=True, enabled=color)
        d_styled = tokens.sgr(sd, fg=pal.dim, enabled=color)
        line = "   %s  %s" % (k_styled, d_styled)
        out.append(width_mod.clip_ansi(line, width, ellipsis=g.ellipsis))
    if height is not None and height > 0:
        out = out[:height]
    return out


def render_empty_state(
    message: str,
    *,
    width: int,
    hint: str = "",
    color: bool = True,
    ascii_mode: bool = False,
    palette: Optional[tokens.Palette] = None,
) -> List[str]:
    """Render a clean empty-state message with optional hint."""
    if width <= 0:
        return []
    pal = palette or tokens.PALETTE
    ell = tokens.glyphs(ascii_mode).ellipsis
    out = [tokens.sgr(width_mod.clip(sanitize.sanitize_single_line(message), width, ellipsis=ell), fg=pal.dim, enabled=color)]
    if hint:
        out.append(tokens.sgr(width_mod.clip(sanitize.sanitize_single_line(hint), width, ellipsis=ell), fg=pal.grey, enabled=color))
    return out


def render_error_state(
    message: str,
    *,
    width: int,
    detail: str = "",
    color: bool = True,
    ascii_mode: bool = False,
    palette: Optional[tokens.Palette] = None,
) -> List[str]:
    """Render an error state banner with optional wrapped detail."""
    if width <= 0:
        return []
    pal = palette or tokens.PALETTE
    g = tokens.glyphs(ascii_mode)
    head = "%s %s" % (g.cross, sanitize.sanitize_single_line(message))
    out = [tokens.sgr(width_mod.clip(head, width, ellipsis=g.ellipsis), fg=pal.red, bold=True, enabled=color)]
    if detail:
        for ln in width_mod.wrap_prose(sanitize.sanitize_multiline(detail), width):
            out.append(tokens.sgr(ln, fg=pal.dim, enabled=color))
    return out


def render_progress_bar(
    fraction: float,
    width: int,
    *,
    label: str = "",
    color: bool = True,
    ascii_mode: bool = False,
    palette: Optional[tokens.Palette] = None,
) -> str:
    """Render a progress bar within ``width`` columns."""
    if width <= 0:
        return ""
    pal = palette or tokens.PALETTE
    g = tokens.glyphs(ascii_mode)
    frac = max(0.0, min(1.0, float(fraction)))
    pct = "%3d%%" % int(round(frac * 100))
    safe_label = sanitize.sanitize_single_line(label)
    suffix = (" " + pct + (" " + safe_label if safe_label else ""))
    bar_w = max(4, width - width_mod.cell_width(suffix))
    if bar_w + width_mod.cell_width(suffix) > width:
        return width_mod.clip(pct + (" " + safe_label if safe_label else ""), width, ellipsis=g.ellipsis)
    filled = int(round(frac * bar_w))
    empty = max(0, bar_w - filled)
    bar = tokens.sgr(g.bar_full * filled, fg=pal.green, enabled=color) + tokens.sgr(g.bar_empty * empty, fg=pal.grey, enabled=color)
    return width_mod.clip_ansi(bar + suffix, width, ellipsis=g.ellipsis)


def render_notice(
    message: str,
    *,
    width: int,
    kind: str = "info",
    color: bool = True,
    ascii_mode: bool = False,
    palette: Optional[tokens.Palette] = None,
) -> str:
    """Render a single-line status/flash notice."""
    if width <= 0:
        return ""
    pal = palette or tokens.PALETTE
    ell = tokens.glyphs(ascii_mode).ellipsis
    fg_map = {
        "info": pal.blue,
        "success": pal.green,
        "warn": pal.amber,
        "warning": pal.amber,
        "error": pal.red,
    }
    fg = fg_map.get(kind.lower(), pal.blue)
    safe_msg = sanitize.sanitize_single_line(message)
    return width_mod.clip_ansi(tokens.sgr(safe_msg, fg=fg, bold=(kind.lower() == "error"), enabled=color), width, ellipsis=ell)
