"""Where a screen's content lies: beside the navigation rail, or across the whole width while the first-run setup
has no rail."""
from __future__ import annotations

from hosepipe.display import theme
from hosepipe.display.ui import DeviceData, Rect


def content_rect(data: DeviceData) -> Rect:
    """The content box below the screen's top padding: right of the rail, or from the left padding in the setup."""
    left = theme.CONTENT_LEFT if data.setup_done else theme.CONTENT_PADDING_X
    return Rect(left, theme.CONTENT_TOP, theme.SCREEN_WIDTH - theme.CONTENT_PADDING_X - left,
                theme.CONTENT_BOTTOM - theme.CONTENT_TOP)


def body_rect(data: DeviceData) -> Rect:
    """The content box under the header."""
    content = content_rect(data)
    return Rect(content.x, theme.BODY_TOP, content.width, content.bottom - theme.BODY_TOP)
