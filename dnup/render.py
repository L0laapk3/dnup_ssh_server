"""Terminal rendering, in the style of the scoutgame reference CLI."""

from __future__ import annotations

import re
from collections.abc import Sequence

from .engine import LETTERS, Card, Game

RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
INVERT = "\x1b[7m"
ALT_SCREEN_ON = "\x1b[?1049h"
ALT_SCREEN_OFF = "\x1b[?1049l"
# Home cursor and erase in-place (ED 0) instead of ED 2 (\x1b[2J), which
# scrolls the viewport into scrollback on Windows ConPTY / some terminals;
# follow with ED 3 (\x1b[3J) as a fallback if alt-screen isn't supported.
CLEAR = "\x1b[H\x1b[J\x1b[3J"

# Indexed by card value - 1.
COLORS = [
    "\x1b[38;2;64;108;187m",
    "\x1b[38;2;7;139;204m",
    "\x1b[38;2;0;174;220m",
    "\x1b[38;2;0;164;167m",
    "\x1b[38;2;43;170;30m",
    "\x1b[38;2;170;205;2m",
    "\x1b[38;2;253;208;0m",
    "\x1b[38;2;244;170;17m",
    "\x1b[38;2;235;127;0m",
    "\x1b[38;2;230;34;64m",
]

ANSI = re.compile(r"\x1b\[[0-9;]*m")
MAX_WIDTH = 80


def visible_len(s: str) -> int:
    return len(ANSI.sub("", s))


class Painter:
    def __init__(self, color: bool = True):
        self.color = color

    def style(self, text: str, *codes: str) -> str:
        if not self.color or not codes:
            return text
        prefix = "".join(codes)
        return prefix + text.replace(RESET, RESET + prefix) + RESET

    def value(self, v: int, emphasis: str = BOLD, width: int = 0) -> str:
        return self.style(f"{v:<{width}}", COLORS[v - 1], emphasis)

    def card_inline(self, card: Card) -> str:
        return (
            self.value(card.top, BOLD)
            + self.style("/", DIM)
            + self.value(card.bottom, DIM)
        )

    def cards_inline(self, cards: Sequence[Card]) -> str:
        return " ".join(self.card_inline(c) for c in cards)

    def card_rows(
        self,
        cards: Sequence[Card],
        numbered: bool = False,
        indices: Sequence[int] | None = None,
        emphasize_bottom: bool = False,
    ) -> list[str]:
        rows = []
        if indices is not None:
            rows.append("".join(f" {i:<2}" for i in indices))
        elif numbered:
            rows.append("".join(f" {i:<2}" for i in range(1, len(cards) + 1)))
        top_style = DIM if emphasize_bottom else BOLD
        bottom_style = BOLD if emphasize_bottom else DIM
        rows.append("┌──" * len(cards))
        rows.append("".join("│" + self.value(c.top, top_style, 2) for c in cards))
        rows.append("".join("│" + self.value(c.bottom, bottom_style, 2) for c in cards))
        return rows

    def hand_by_bottom_rows(self, hand: Sequence[Card]) -> list[str]:
        pairs = sorted(enumerate(hand, 1), key=lambda ic: (ic[1].bottom, ic[1].top))
        indices = [i for i, _ in pairs]
        cards = [c for _, c in pairs]
        return [
            self.style("sorted by bottom", DIM),
            *self.card_rows(cards, indices=indices, emphasize_bottom=True),
        ]

    def tokens(self, game: Game, p: int) -> str:
        t = game.tokens[p]
        if game.two_player:
            return "●" * t + "○" * (game.target - t)
        letters = "".join(
            self.style(LETTERS[i], BOLD) if i < t else self.style("·", DIM) for i in range(4)
        )
        return letters + ("+" * (t - 4) if t > 4 else "")

    def board(self, game: Game, viewer: int | None) -> str:
        w = max(len(n) for n in game.names)
        out = [""]
        if game.two_player:
            out.append(f"{'':>{w}}  cards  rounds  areas")
        else:
            out.append(f"{'':>{w}}  cards  tokens")
        for p in game.order:
            name = game.names[p]
            status = ""
            if p in game.finished:
                status = self.style("out", DIM)
            elif p == game.active and not game.round_over:
                active_where = f" {game.slot_desc(game.current_area)}" if game.two_player else ""
                status = self.style(f"◂ playing{active_where}", BOLD)
            if p == viewer:
                name = self.style(f"{name:>{w}}", BOLD)
            else:
                name = f"{name:>{w}}"
            tok = self.tokens(game, p)
            pad = " " * (6 - visible_len(tok))
            if game.two_player:
                owned = [a for a in game.areas if a.owner == p]
                areas = ", ".join(game.slot_desc(a) for a in owned)
                out.append(f"{name}  {len(game.hands[p]):>5}  {tok}{pad}  {areas}  {status}".rstrip())
            else:
                out.append(f"{name}  {len(game.hands[p]):>5}  {tok}{pad}  {status}".rstrip())
        out.append("")

        blocks = []
        for a in game.areas:
            if not a.cards:
                continue
            head = self.style(a.label, INVERT, BOLD) + " " + game.names[a.owner]
            if game.two_player:
                head += f" (area {a.slot + 1})"
            blocks.append([head, *self.card_rows(a.cards)])
        if blocks:
            out += layout(blocks)
        else:
            out.append(self.style("no sets on the table", DIM))
        out.append("")

        if viewer is not None and game.hands[viewer]:
            hand = game.hands[viewer]
            out.append("your hand")
            out += self.card_rows(hand, numbered=True)
            out.append("")
            out += self.hand_by_bottom_rows(hand)
            out.append("")
        elif viewer is None or viewer in game.finished:
            hand_blocks = []
            for p in game.order:
                if not game.hands[p]:
                    continue
                head = game.names[p]
                if p == game.active and not game.round_over:
                    head = self.style(f"{head} ◂", BOLD)
                hand_blocks.append([head, *self.card_rows(game.hands[p], numbered=True)])
            if hand_blocks:
                out.append(self.style("spectating — all hands", DIM))
                out += layout(hand_blocks)
                out.append("")
        return "\n".join(out) + "\n"


def layout(blocks: list[list[str]], gap: int = 4) -> list[str]:
    """Place equally tall blocks of lines side by side, wrapping at MAX_WIDTH."""
    lines: list[str] = []
    row: list[list[str]] = []
    row_width = 0

    def flush() -> None:
        if not row:
            return
        widths = [max(visible_len(s) for s in b) for b in row]
        for i in range(len(row[0])):
            parts = [b[i] + " " * (wd - visible_len(b[i])) for b, wd in zip(row, widths)]
            lines.append((" " * gap).join(parts).rstrip())
        lines.append("")

    for block in blocks:
        width = max(visible_len(s) for s in block)
        if row and row_width + gap + width > MAX_WIDTH:
            flush()
            row, row_width = [], 0
        row_width += (gap if row else 0) + width
        row.append(block)
    flush()
    if lines:
        lines.pop()
    return lines
