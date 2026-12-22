"""Screen 'settings': links to the pages that change the network, the clock, the language and the time zone.

The row geometry here is shared with the Language and Time zone pages, which are lists of the same rows."""
from __future__ import annotations

from typing import NamedTuple

from hosepipe.display import theme, time_zones
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.icons import icon_image
from hosepipe.display.screens import frame
from hosepipe.display.screens.home_assistant_status import status_text
from hosepipe.display.theme import Colour
from hosepipe.update_status import UpdatePhase
from hosepipe.display.ui import (SETTINGS_SCROLL_NAME, Action, ActionKind, DeviceData, Layout, Rect, Screen,
                                 ScrollArea, Target, UiState)
from hosepipe.i18n import Translator

ROW_HEIGHT = 46
ROW_PITCH = ROW_HEIGHT + 5
ROW_PADDING_X = 10
ROW_CONTENT_GAP = 8  # between a row's label, its value and its icon
FORWARD_ICON_SIZE = 16
NOTE_GAP = 8  # between the last row and the line under it (the time zone list's remainder note)
VALUE_SEPARATOR = ' · '
NO_VALUE = '–'  # the Wi-Fi state is not known
TIME_FORMAT = '%H:%M'


def window_of(data: DeviceData) -> Rect:
    """The scrolling part of a list page: below the header, in the content box (wider without the rail)."""
    content = frame.content_rect(data)
    return Rect(content.x, theme.BODY_TOP, content.width, content.bottom - theme.BODY_TOP)


class LinkRow(NamedTuple):
    label: str
    value: str
    action: Action


def rows_height(row_count: int) -> int:
    return row_count * ROW_HEIGHT + max(0, row_count - 1) * (ROW_PITCH - ROW_HEIGHT)


def row_rect(window: Rect, index: int, offset: int) -> Rect:
    return Rect(window.x, window.y + index * ROW_PITCH - offset, window.width, ROW_HEIGHT)


def draw_row_face(canvas: Canvas, row: Rect, action: Action, pressed: Action | None,
                  outline: Colour = theme.BORDER) -> None:
    canvas.rounded(row, theme.RADIUS_CARD, fill=theme.CARD, outline=outline)
    if pressed == action:
        canvas.lighten(row, theme.RADIUS_CARD, theme.PRESSED_BRIGHTNESS)


def visible_targets(row: Rect, window: Rect, action: Action) -> list[Target]:
    """The part of the row the user can see is what reacts; a row cut by the window must not take taps outside it."""
    visible = row.intersection(window)
    return [] if visible is None else [Target(visible, action)]


def time_zone_value(name: str, data: DeviceData) -> str:
    city, _ = time_zones.city_and_region(name)
    if data.now is None:
        return city
    offset = time_zones.offset_text(name, data.now)
    return city if city == offset else city + VALUE_SEPARATOR + offset


def network_value(data: DeviceData, translator: Translator) -> str:
    if data.wifi is None:
        return NO_VALUE
    if not data.wifi.connected:
        return translator.text('st.offline')
    return data.wifi.ssid or NO_VALUE


def clock_value(data: DeviceData) -> str:
    return '' if data.now is None else data.now.strftime(TIME_FORMAT)


def version_value(data: DeviceData, translator: Translator) -> str:
    if data.software_version is None:
        return NO_VALUE
    if data.system_slot is None:
        return data.software_version
    system = translator.text('set.system', slot=data.system_slot.upper())
    return data.software_version + VALUE_SEPARATOR + system


def version_row(data: DeviceData, translator: Translator) -> LinkRow:
    """A staged update turns the row into a link that opens its install question again."""
    label = translator.text('set.version')
    status = data.update
    if status is None or status.phase is not UpdatePhase.STAGED or status.version is None:
        return LinkRow(label, version_value(data, translator), Action(ActionKind.NOTHING))
    value = translator.text('set.versionReady', current=data.software_version or NO_VALUE, version=status.version)
    return LinkRow(label, value, Action(ActionKind.OPEN_UPDATE))


def link_rows(data: DeviceData, translator: Translator) -> tuple[LinkRow, ...]:
    return (
        LinkRow(translator.text('set.network'), network_value(data, translator),
                Action(ActionKind.OPEN_SCREEN, Screen.NETWORK)),
        LinkRow(translator.text('set.clock'), clock_value(data), Action(ActionKind.OPEN_SCREEN, Screen.CLOCK)),
        LinkRow(translator.text('set.lang'), translator.language_name(data.language),
                Action(ActionKind.OPEN_SCREEN, Screen.LANGUAGE)),
        LinkRow(translator.text('set.tz'), time_zone_value(data.time_zone, data),
                Action(ActionKind.OPEN_SCREEN, Screen.TIME_ZONE)),
        LinkRow(translator.text('set.ha'), status_text(data.home_assistant, translator),
                Action(ActionKind.OPEN_SCREEN, Screen.HOME_ASSISTANT)),
        LinkRow(translator.text('set.wizard'), '', Action(ActionKind.RESTART_SETUP)),
        version_row(data, translator),
    )


def _draw_row(canvas: Canvas, row: Rect, link: LinkRow, pressed: Action | None) -> None:
    draw_row_face(canvas, row, link.action, pressed)
    icon_x = row.right - ROW_PADDING_X - FORWARD_ICON_SIZE
    if link.action.kind is not ActionKind.NOTHING:  # an information row leads nowhere
        canvas.draw_image(icon_image('forward', FORWARD_ICON_SIZE, theme.TEXT_DIM), icon_x,
                          row.y + (row.height - FORWARD_ICON_SIZE) // 2)
    left = row.x + ROW_PADDING_X
    available = icon_x - ROW_CONTENT_GAP - left
    label_width = min(available, canvas.text_width(link.label, theme.FONT_BODY))
    canvas.text_in(Rect(left, row.y, label_width, row.height), link.label, theme.FONT_BODY, theme.TEXT,
                   Weight.REGULAR, Align.LEFT)
    value_width = available - label_width - ROW_CONTENT_GAP  # the label keeps its room; the value gets the rest
    if value_width > 0:
        canvas.text_in(Rect(icon_x - ROW_CONTENT_GAP - value_width, row.y, value_width, row.height), link.value,
                       theme.FONT_LABEL, theme.TEXT_DIM, Weight.REGULAR, Align.RIGHT)


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    targets = frame.open_frame(canvas, data, ui, translator, translator.text('nav.settings'))
    window = window_of(data)
    rows = link_rows(data, translator)
    scroll_area = ScrollArea(SETTINGS_SCROLL_NAME, window, rows_height(len(rows)))
    offset = scroll_area.clamped(ui.scroll_offsets.get(SETTINGS_SCROLL_NAME, 0))
    with canvas.clipped(window):
        for index, link in enumerate(rows):
            row = row_rect(window, index, offset)
            if row.intersection(window) is None:  # the device is slow: do not paint what cannot be seen
                continue
            _draw_row(canvas, row, link, ui.pressed)
            targets.extend(visible_targets(row, window, link.action))
    frame.close_frame(canvas, ui, translator, data)
    return Layout(tuple(targets), (scroll_area,))
