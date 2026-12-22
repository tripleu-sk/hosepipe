"""Screen 'zones': a scrolling grid of zone tiles; a tap opens the zone."""
from __future__ import annotations

from hosepipe.contract import Zone
from hosepipe.display import theme, widgets
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.screens import frame
from hosepipe.display.ui import Action, ActionKind, DeviceData, Layout, Rect, ScrollArea, Target, UiState
from hosepipe.i18n import Translator

SCROLL_NAME = 'zones'
COLUMN_COUNT = 4
# Two rows of 112 px left the third row starting below the screen edge, so nothing showed that the list goes on.
# At 100 px the third row starts 18 px above the bottom edge and peeks in at offset 0.
TILE_HEIGHT = 100
TILE_WIDTH = (theme.CONTENT_WIDTH - (COLUMN_COUNT - 1) * theme.GAP) // COLUMN_COUNT
BADGE_INSET = 5
CAPTION_HEIGHT = 40
CAPTION_SHADE_ALPHA = 235  # 92 % of 255
CAPTION_PADDING_X = 6
CAPTION_PADDING_BOTTOM = 5
RUNNING_OUTLINE_WIDTH = 3
RUNNING_SEPARATOR = ' · '


def _window() -> Rect:
    # Runs to the screen edge, so a row that is cut off shows that the list goes on.
    return Rect(theme.CONTENT_LEFT, theme.BODY_TOP, theme.CONTENT_WIDTH, theme.SCREEN_HEIGHT - theme.BODY_TOP)


def _content_height(zone_count: int) -> int:
    row_count = -(-zone_count // COLUMN_COUNT)
    return row_count * TILE_HEIGHT + max(0, row_count - 1) * theme.GAP


def _tile_rect(index: int, window: Rect, offset: int) -> Rect:
    row, column = divmod(index, COLUMN_COUNT)
    return Rect(window.x + column * (TILE_WIDTH + theme.GAP), window.y + row * (TILE_HEIGHT + theme.GAP) - offset,
                TILE_WIDTH, TILE_HEIGHT)


def _caption(zone: Zone, data: DeviceData, translator: Translator) -> str:
    name = frame.zone_name(zone, translator) if zone.used else translator.text('zone.unused')
    if data.active is not None and data.active.zone == zone.id:
        return frame.clock_text(data.active.remaining_seconds) + RUNNING_SEPARATOR + name
    return name


def _draw_tile(canvas: Canvas, rect: Rect, zone: Zone, data: DeviceData, translator: Translator) -> None:
    is_running = data.active is not None and data.active.zone == zone.id
    widgets.picture(canvas, rect, None, theme.RADIUS_PHOTO, is_dimmed=not zone.used)
    canvas.vertical_fade(Rect(rect.x, rect.bottom - CAPTION_HEIGHT, rect.width, CAPTION_HEIGHT), theme.SHADE, 0,
                         CAPTION_SHADE_ALPHA)
    if is_running:
        canvas.rounded(rect, theme.RADIUS_PHOTO, outline=theme.OK, outline_width=RUNNING_OUTLINE_WIDTH)
    widgets.number_badge(canvas, rect.x + BADGE_INSET, rect.y + BADGE_INSET, str(zone.id))
    line = Rect(rect.x + CAPTION_PADDING_X, rect.bottom - CAPTION_PADDING_BOTTOM - canvas.line_height(theme.FONT_LABEL),
                rect.width - 2 * CAPTION_PADDING_X, canvas.line_height(theme.FONT_LABEL))
    # A name is bold; "not in use" is a state, not a name, and in Slovak or Czech it only fits in regular weight.
    colour, weight = (theme.TEXT, Weight.BOLD) if zone.used else (theme.TEXT_DIM, Weight.REGULAR)
    canvas.text_in(line, _caption(zone, data, translator), theme.FONT_LABEL, colour, weight, Align.LEFT)


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    used_count = sum(1 for zone in data.zones if zone.used)
    targets = frame.open_frame(canvas, data, ui, translator, translator.text('nav.zones'),
                               translator.text('zones.count', u=used_count, n=len(data.zones)))
    window = _window()
    content_height = _content_height(len(data.zones))
    scroll_area = ScrollArea(SCROLL_NAME, window, content_height)
    offset = scroll_area.clamped(ui.scroll_offsets.get(SCROLL_NAME, 0))
    with canvas.clipped(window):
        for index, zone in enumerate(data.zones):
            rect = _tile_rect(index, window, offset)
            visible = rect.intersection(window)
            if visible is None:  # the device is slow: do not paint what cannot be seen
                continue
            _draw_tile(canvas, rect, zone, data, translator)
            targets.append(Target(visible, Action(ActionKind.OPEN_ZONE, zone.id)))
    frame.close_frame(canvas, ui, translator)
    return Layout(tuple(targets), (scroll_area,))
