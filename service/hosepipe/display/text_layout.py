"""Text measuring that does not draw: breaking a text into lines."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hosepipe.display.canvas import Canvas

WORD_SEPARATOR = ' '


def wrap_words(canvas: Canvas, text: str, size: int, max_width: int, max_lines: int) -> list[str]:
    """Break `text` into lines no wider than `max_width`, by words. A word wider than a line is cut with an
    ellipsis. What does not fit into `max_lines` is dropped and the last line shown ends with an ellipsis."""
    if max_lines <= 0:
        return []
    lines: list[str] = []
    current = ''
    for word in text.split():
        candidate = word if not current else current + WORD_SEPARATOR + word
        if canvas.text_width(candidate, size) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
        current = canvas.fitted(word, size, max_width)
    if current:
        lines.append(current)
    if len(lines) <= max_lines:
        return lines
    rest = WORD_SEPARATOR.join(lines[max_lines - 1:])
    return lines[:max_lines - 1] + [canvas.fitted(rest, size, max_width)]
