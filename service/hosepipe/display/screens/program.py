"""Screen 'program': the editor of one program with three tabs (when, zones, weather). Every change is an action
the controller saves at once; this module only draws and says where it may be touched."""
from __future__ import annotations

from typing import Callable

from hosepipe.contract import Program
from hosepipe.display import chrome, theme, widgets
from hosepipe.display.canvas import Canvas, Weight
from hosepipe.display.screens import frame, program_weather, program_when, program_zones, programs, zone
from hosepipe.display.ui import (Action, ActionKind, DeviceData, Layout, ProgramTab, Rect, Target, UiState)
from hosepipe.i18n import Translator

TABS_HEIGHT = 44
TABS_BODY_GAP = 2
BODY_TOP = theme.BODY_TOP + TABS_HEIGHT + TABS_BODY_GAP  # 88
RUN_BUTTON_PADDING_X = 10
HEADER_BUTTON_GAP = 8  # the header is narrow
DELETE_BUTTON_WIDTH = 44
RUN_ICON = 'play'
DELETE_ICON = 'trash'
TAB_LABEL_KEYS = ((ProgramTab.WHEN, 'prog.tab.time'), (ProgramTab.ZONES, 'prog.tab.zones'),
                  (ProgramTab.WEATHER, 'prog.tab.weather'))
_TAB_BODIES: dict[ProgramTab, Callable[..., Layout]] = {
    ProgramTab.WHEN: program_when.draw,
    ProgramTab.ZONES: program_zones.draw,
    ProgramTab.WEATHER: program_weather.draw,
}


def _select_tab(tab: ProgramTab) -> Action:
    return Action(ActionKind.SELECT_PROGRAM_TAB, tab)


def _run_width(canvas: Canvas, translator: Translator) -> int:
    label_width = canvas.text_width(translator.text('prog.run'), theme.FONT_SMALL, Weight.BOLD)
    return theme.BUTTON_ICON_SIZE + theme.BUTTON_ICON_GAP + label_width + 2 * RUN_BUTTON_PADDING_X


def _open_frame(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator, title: str,
                right_targets_width: int) -> list[Target]:
    """frame.open_frame cannot reserve room for header buttons, so the same three steps are taken here."""
    chrome.begin_frame(canvas)
    targets = list(chrome.rail(canvas, chrome.rail_item_of(ui.screen), ui.pressed, translator))
    targets.extend(chrome.header(canvas, title, '', ui.pressed, Action(ActionKind.BACK), right_targets_width))
    return targets


def _header_buttons(canvas: Canvas, ui: UiState, translator: Translator, width: int) -> list[Target]:
    area = chrome.header_right_area(width)
    run_rect = Rect(area.right - _run_width(canvas, translator), area.y, _run_width(canvas, translator), area.height)
    delete_rect = Rect(run_rect.x - HEADER_BUTTON_GAP - DELETE_BUTTON_WIDTH, area.y, DELETE_BUTTON_WIDTH,
                       area.height)
    return [widgets.icon_button(canvas, delete_rect, DELETE_ICON, Action(ActionKind.ASK_DELETE_PROGRAM), ui.pressed),
            widgets.small_button(canvas, run_rect, translator.text('prog.run'), Action(ActionKind.RUN_PROGRAM),
                                 ui.pressed, widgets.ButtonStyle.GO, RUN_ICON)]


def _tabs(canvas: Canvas, ui: UiState, translator: Translator) -> tuple[Target, ...]:
    cells = tuple((translator.text(key), _select_tab(tab)) for tab, key in TAB_LABEL_KEYS)
    rect = Rect(theme.CONTENT_LEFT, theme.BODY_TOP, theme.CONTENT_WIDTH, TABS_HEIGHT)
    return widgets.segmented(canvas, rect, cells, _select_tab(ui.program_tab), ui.pressed)


def _draw_missing(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    # The controller leaves the screen on its next tick; until then only the way out is drawn.
    targets = _open_frame(canvas, data, ui, translator, translator.text('nav.programs'), 0)
    frame.close_frame(canvas, ui, translator)
    return Layout(tuple(targets))


def draw(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    program: Program | None = next((candidate for candidate in data.programs if candidate.id == ui.program_id), None)
    if program is None:
        return _draw_missing(canvas, data, ui, translator)
    buttons_width = _run_width(canvas, translator) + HEADER_BUTTON_GAP + DELETE_BUTTON_WIDTH
    title = programs.program_name(program, translator)
    targets = _open_frame(canvas, data, ui, translator, title, buttons_width)
    rename = zone.rename_target(canvas, title, zone.header_title_rect(canvas, '', buttons_width),
                                Action(ActionKind.EDIT_PROGRAM_NAME))
    if rename is not None:
        targets.append(rename)
    targets.extend(_header_buttons(canvas, ui, translator, buttons_width))
    targets.extend(_tabs(canvas, ui, translator))
    body = Rect(theme.CONTENT_LEFT, BODY_TOP, theme.CONTENT_WIDTH, theme.CONTENT_BOTTOM - BODY_TOP)
    tab_layout = _TAB_BODIES[ui.program_tab](canvas, body, program, data, ui, translator)
    targets.extend(tab_layout.targets)
    frame.close_frame(canvas, ui, translator)
    return Layout(tuple(targets), tab_layout.scroll_areas)
