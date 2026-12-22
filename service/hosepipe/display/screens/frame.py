"""What every screen has around its own content: background, rail, header, and on top the toast and brand strip."""
from __future__ import annotations

from hosepipe.contract import Zone
from hosepipe.display import chrome
from hosepipe.display.canvas import Canvas
from hosepipe.display.screens import layout, update
from hosepipe.display.ui import Action, ActionKind, DeviceData, Layout, Rect, Target, UiState
from hosepipe.i18n import Translator


def content_rect(data: DeviceData) -> Rect:
    """The box the screen's header and content live in: the whole width during the first-run setup (no rail)."""
    return layout.content_rect(data)


def open_frame(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator, title: str,
               right_text: str | None = None, back: Action | None = None) -> list[Target]:
    """Background, rail and header. `right_text` None = the date and time. Returns their targets; the screen
    appends its own and ends with close_frame. During the first-run setup there is no rail."""
    chrome.begin_frame(canvas)
    targets = []
    if data.setup_done:
        targets.extend(chrome.rail(canvas, chrome.rail_item_shown(ui), ui.pressed, translator))
    shown_right = chrome.status_text(data, translator) if right_text is None else right_text
    # No icon during the first-run setup (Wi-Fi is being set up there) nor when the screen shows its own right text.
    signal = chrome.signal_icon(data.wifi) if data.setup_done and right_text is None else None
    targets.extend(chrome.header(canvas, title, shown_right, ui.pressed, back, content=content_rect(data),
                                 signal=signal))
    return targets


def close_frame(canvas: Canvas, ui: UiState, translator: Translator, data: DeviceData | None = None) -> None:
    """The parts that lie over the content. Call it last. Without `data` the toast is centred over the content
    next to the rail."""
    content = chrome.CONTENT_BOX if data is None else content_rect(data)
    chrome.toast(canvas, ui, translator, content)
    chrome.brand_strip(canvas)


def add_overlays(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator, layout: Layout) -> Layout:
    """What lies over any screen: the toast's link, the confirmations that block everything below it, and on top
    of those the update's views."""
    return update.draw_over(canvas, data, ui, translator, _with_confirmations(canvas, data, ui, translator, layout))


def _with_confirmations(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator,
                        layout: Layout) -> Layout:
    toast_target = chrome.toast_target(canvas, ui, translator, content_rect(data))
    targets = layout.targets if toast_target is None else layout.targets + (toast_target,)
    if ui.confirm_forget_wifi and data.wifi is not None and data.wifi.connected:
        return Layout(chrome.confirm_dialog(
            canvas, translator.text('net.forget'), translator.text('net.forgetText', ssid=data.wifi.ssid),
            translator.text('net.disconnect'), None, Action(ActionKind.CANCEL_FORGET_WIFI),
            Action(ActionKind.CONFIRM_FORGET_WIFI), ui.pressed, translator))
    program = next((candidate for candidate in data.programs if candidate.id == ui.confirm_delete_program_id), None)
    if program is None:  # no confirmation open, or its program is gone
        return Layout(targets, layout.scroll_areas, layout.sprays)
    name = program.name or translator.text('prog.newName', n=program.id)
    return Layout(chrome.delete_dialog(canvas, name, ui.pressed, translator))


def zone_name(zone: Zone, translator: Translator) -> str:
    """The user's name of the zone, or the translated default ("Zone 3")."""
    return zone.name or translator.text('zone.n', n=zone.id)


def clock_text(seconds: int) -> str:
    """mm:ss, with hours in front from one hour on."""
    minutes, rest = divmod(max(0, seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours}:{minutes:02d}:{rest:02d}' if hours else f'{minutes:02d}:{rest:02d}'
