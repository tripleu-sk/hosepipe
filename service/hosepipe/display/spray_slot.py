"""Where the animated spray goes in a zone's picture slot while the zone waters.

Screens draw the slot ready for it and list the rectangles in Layout.sprays; the session paints the spray over the
finished frame (spray_animation). Without a photo the spray fills the slot; with one a small spray sits in the
photo's bottom-right corner on a raised square, so it reads on any photo.
"""
from __future__ import annotations

from hosepipe.display import theme, widgets
from hosepipe.display.canvas import Canvas
from hosepipe.display.ui import Rect

FREE_SLOT_INSET = 4  # the spray keeps this far from the slot's edges, clear of its rounded corners
CORNER_SPRAY_SIZE = 40
CORNER_BACKING_PADDING = 3  # the raised square reaches this far around the small spray
CORNER_MARGIN = 4  # between the raised square and the photo's edges


def _spray_rect(picture: Rect, has_photo: bool, reserved_top: int) -> Rect:
    if not has_photo:
        top = max(FREE_SLOT_INSET, reserved_top)
        return Rect(picture.x + FREE_SLOT_INSET, picture.y + top,
                    picture.width - 2 * FREE_SLOT_INSET, picture.height - top - FREE_SLOT_INSET)
    return Rect(picture.right - CORNER_MARGIN - CORNER_BACKING_PADDING - CORNER_SPRAY_SIZE,
                picture.bottom - CORNER_MARGIN - CORNER_BACKING_PADDING - CORNER_SPRAY_SIZE,
                CORNER_SPRAY_SIZE, CORNER_SPRAY_SIZE)


def draw_picture(canvas: Canvas, picture: Rect, has_photo: bool, reserved_top: int = 0) -> tuple[Rect, ...]:
    """Draws the slot of a zone that waters and returns the rectangle for its spray.

    `reserved_top` pixels of the slot's top stay free of a full-slot spray: the zone number badge lies there.
    Without a photo the slot stays empty, so the spray is not drawn over the placeholder's dashes."""
    spray = _spray_rect(picture, has_photo, reserved_top)
    if not has_photo:
        canvas.rounded(picture, theme.RADIUS_PHOTO, fill=theme.CARD)
        return (spray,)
    widgets.picture(canvas, picture, None, theme.RADIUS_PHOTO)
    backing = Rect(spray.x - CORNER_BACKING_PADDING, spray.y - CORNER_BACKING_PADDING,
                   spray.width + 2 * CORNER_BACKING_PADDING, spray.height + 2 * CORNER_BACKING_PADDING)
    canvas.rounded(backing, theme.RADIUS_BUTTON, fill=theme.CARD_RAISED)
    return (spray,)
