"""The screens. `draw_screen` paints the frame for the current UiState and returns where it may be touched."""
from __future__ import annotations

from hosepipe.display import chrome
from hosepipe.display.canvas import Canvas
from hosepipe.display.screens import (clock, frame, help_tips, home, home_assistant, keyboard, language, network,
                                      program, programs, settings, setup_done, time_zone, update, weather, wifi,
                                      working, zone, zones)
from hosepipe.display.ui import DeviceData, Layout, Screen, UiState
from hosepipe.i18n import Translator


_DRAW = {
    Screen.HOME: home.draw,
    Screen.ZONES: zones.draw,
    Screen.ZONE: zone.draw,
    Screen.PROGRAMS: programs.draw,
    Screen.PROGRAM: program.draw,
    Screen.WEATHER: weather.draw,
    Screen.SETTINGS: settings.draw,
    Screen.LANGUAGE: language.draw,
    Screen.TIME_ZONE: time_zone.draw,
    Screen.NETWORK: network.draw,
    Screen.WIFI: wifi.draw,
    Screen.HOME_ASSISTANT: home_assistant.draw,
    Screen.CLOCK: clock.draw,
    Screen.SETUP_DONE: setup_done.draw,
    Screen.HELP: help_tips.draw,
}


def draw_screen(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    """Paints the whole frame (every pixel of the canvas) for `ui.screen`."""
    if not data.reachable:
        if update.view_of(data, ui) is update.View.APPLYING:  # `apply` stops the daemon before the reboot
            return _draw_applying(canvas, data, ui, translator)
        return _draw_unreachable(canvas, data, ui, translator)
    if ui.keyboard is not None:  # lies over everything; the controller keeps its state while the device is away
        return keyboard.draw(canvas, data, ui, translator)
    if ui.busy is not None:  # a slow request is on its way: nothing reacts, so no screen and no overlays
        return working.draw(canvas, data, ui, translator)
    layout = _DRAW[ui.screen](canvas, data, ui, translator)
    return frame.add_overlays(canvas, data, ui, translator, layout)


def _draw_unreachable(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    # Nothing can be shown or done without the irrigation daemon; the rail stays so the frame looks alive.
    targets = frame.open_frame(canvas, data, ui, translator, translator.text(f'nav.{chrome.rail_item_of(ui.screen).value}'))
    chrome.unreachable_notice(canvas, translator)
    frame.close_frame(canvas, ui, translator)
    return Layout(tuple(targets))


def _draw_applying(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    return update.draw_over(canvas, data, ui, translator, Layout(()))
