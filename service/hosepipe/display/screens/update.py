"""What an update looks like on the display: progress while it is written, the question before it is installed,
the restart, the trial banner and the outcome (docs/ota.md, Contract). Everything lies over any screen
(frame.add_overlays) and is derived from the status file, so nothing here can be left open by mistake."""
from __future__ import annotations

import enum
import math
from typing import Callable

from hosepipe.display import chrome, theme
from hosepipe.display.canvas import Align, Canvas, Weight
from hosepipe.display.screens import layout
from hosepipe.display.text_layout import wrap_words
from hosepipe.display.ui import Action, ActionKind, DeviceData, Layout, Rect, Target, UiState
from hosepipe.display.widgets import ButtonStyle, button, progress_bar
from hosepipe.i18n import Translator
from hosepipe.update_status import UpdatePhase, UpdateStatus

SCREEN = Rect(0, 0, theme.SCREEN_WIDTH, theme.SCREEN_HEIGHT)
SECONDS_PER_MINUTE = 60
GAP = 14
TITLE_LINES = 2  # a Slovak title does not fit one line
TITLE_WIDTH_SHARE = 0.9  # bold is wider than the regular face the lines are broken with
DIALOG_TEXT_LINES = 4  # the install question is the longest text; Slovak and Czech need four lines of it
BANNER_HEIGHT = 28
BANNER_PADDING_X = 12
BANNER_PADDING_Y = 8

ButtonDrawer = Callable[[Rect, int], Target]  # (the button's rectangle, its index) -> its target


class View(enum.Enum):
    WRITING = 'writing'
    READY = 'ready'
    APPLYING = 'applying'
    VERIFYING = 'verifying'
    RESULT = 'result'


def result_key(status: UpdateStatus) -> str:
    """What UiState.update_result_dismissed holds once the notice of this outcome was closed."""
    return f'{status.phase.value} {status.version}'


def view_of(data: DeviceData, ui: UiState) -> View | None:
    """The one update view to show now, or None. Nothing is shown while the first-run setup runs."""
    status = data.update
    if status is None or not data.setup_done or status.version is None:
        return None
    if status.phase is UpdatePhase.WRITING:
        return View.WRITING
    if status.phase is UpdatePhase.STAGED:
        return View.READY if ui.update_postponed_version != status.version else None
    if status.phase is UpdatePhase.APPLYING:
        return View.APPLYING
    if status.phase is UpdatePhase.VERIFYING:
        return View.VERIFYING
    if status.phase in (UpdatePhase.CONFIRMED, UpdatePhase.ROLLED_BACK):
        return View.RESULT if result_key(status) != ui.update_result_dismissed else None
    return None


def draw_over(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator, base: Layout) -> Layout:
    """Draws the update view over the frame already on the canvas; `base` is returned as it is without one."""
    view = view_of(data, ui)
    if view is None:
        return base
    status = data.update
    if view is View.APPLYING:
        return _applying(canvas, status, translator)
    if view is View.READY:
        return _ready(canvas, data, ui, translator)
    if view is View.RESULT:
        return _result(canvas, status, ui, translator)
    if view is View.WRITING:
        _writing_banner(canvas, data, translator)
    else:
        _banner(canvas, data, translator)
    return base


def _begin_full_screen(canvas: Canvas) -> Layout:
    canvas.rectangle(SCREEN, theme.SURFACE)
    chrome.brand_strip(canvas)
    return Layout((Target(SCREEN, Action(ActionKind.NOTHING)),))  # swallows taps: nothing below may be touched


def _applying(canvas: Canvas, status: UpdateStatus, translator: Translator) -> Layout:
    result = _begin_full_screen(canvas)
    height = canvas.line_height(theme.FONT_HEADLINE)
    canvas.text_in(Rect(0, (theme.SCREEN_HEIGHT - height) // 2, theme.SCREEN_WIDTH, height),
                   translator.text('upd.applying', version=status.version), theme.FONT_HEADLINE, theme.TEXT,
                   Weight.BOLD)
    return result


def eta_text(seconds_left: int | None, translator: Translator) -> str:
    """'about N min left', rounded up; empty while there is no estimate."""
    if seconds_left is None:
        return ''
    if seconds_left <= 0:
        return translator.text('upd.underMinute')
    return translator.text('upd.minLeft', n=math.ceil(seconds_left / SECONDS_PER_MINUTE))


def _writing_banner(canvas: Canvas, data: DeviceData, translator: Translator) -> None:
    """Not blocking, like the verifying banner: the screen below (a Stop button, say) stays usable while the
    release is written, which takes minutes."""
    status = data.update
    percent = min(100, status.percent or 0)
    row_height = canvas.line_height(theme.FONT_SMALL)
    height = 2 * BANNER_PADDING_Y + row_height + GAP // 2 + theme.PROGRESS_HEIGHT
    content = layout.content_rect(data)
    rect = Rect(content.x, content.bottom - height, content.width, height)
    canvas.rounded(rect, theme.RADIUS_BUTTON, fill=theme.CARD, outline=theme.BORDER)
    inner = rect.inset(BANNER_PADDING_X, BANNER_PADDING_Y)
    row = Rect(inner.x, inner.y, inner.width, row_height)
    eta = eta_text(status.seconds_left, translator)
    eta_width = canvas.text_width(eta, theme.FONT_SMALL, Weight.REGULAR) if eta else 0
    note = canvas.fitted(translator.text('upd.keepOn'), theme.FONT_SMALL, inner.width - eta_width - GAP, Weight.BOLD)
    canvas.text_in(row, note, theme.FONT_SMALL, theme.TEXT, Weight.BOLD, Align.LEFT)
    canvas.text_in(row, eta, theme.FONT_SMALL, theme.TEXT_DIM, Weight.REGULAR, Align.RIGHT)
    percent_text = f'{percent} %'
    percent_width = canvas.text_width(percent_text, theme.FONT_SMALL, Weight.BOLD)
    bar_top = row.bottom + GAP // 2
    progress_bar(canvas, Rect(inner.x, bar_top, inner.width - percent_width - GAP, theme.PROGRESS_HEIGHT),
                 percent / 100)
    canvas.text_in(Rect(inner.x, bar_top - (row_height - theme.PROGRESS_HEIGHT) // 2, inner.width, row_height),
                   percent_text, theme.FONT_SMALL, theme.TEXT, Weight.BOLD, Align.RIGHT)


def _disabled_button(canvas: Canvas, rect: Rect, label: str) -> Target:
    canvas.rounded(rect, theme.RADIUS_BUTTON, fill=theme.CARD)
    canvas.text_in(rect.inset(theme.BUTTON_PADDING_X, 0), label, theme.FONT_BUTTON, theme.PLACEHOLDER, Weight.BOLD)
    return Target(rect, Action(ActionKind.NOTHING))


def _dialog(canvas: Canvas, title: str | None, paragraphs: tuple[tuple[str, theme.Colour], ...], button_count: int,
            draw_button: ButtonDrawer) -> Layout:
    """A sheet over the dimmed screen: an optional title, wrapped paragraphs and a row of buttons. Tapping outside
    the sheet does nothing: an update is never decided by a stray tap."""
    canvas.rectangle(SCREEN, theme.MODAL_BACKDROP)
    inner_width = theme.DIALOG_WIDTH - 2 * theme.DIALOG_PADDING
    title_lines = [] if title is None else wrap_words(canvas, title, theme.FONT_VALUE,
                                                      int(inner_width * TITLE_WIDTH_SHARE), TITLE_LINES)
    line_height = canvas.line_height(theme.FONT_VALUE)
    title_height = len(title_lines) * line_height
    title_gap = theme.DIALOG_TITLE_GAP if title_lines else 0
    text_height = canvas.line_height(theme.FONT_SMALL)
    lines = [(line, colour) for text, colour in paragraphs
             for line in wrap_words(canvas, text, theme.FONT_SMALL, inner_width, DIALOG_TEXT_LINES)]
    height = (2 * theme.DIALOG_PADDING + title_height + title_gap + len(lines) * text_height
              + theme.DIALOG_TEXT_GAP + theme.BUTTON_HEIGHT + 2 * theme.DIALOG_BORDER_WIDTH)
    sheet = Rect((SCREEN.width - theme.DIALOG_WIDTH) // 2, (SCREEN.height - height) // 2, theme.DIALOG_WIDTH, height)
    canvas.rounded(sheet, theme.RADIUS_CARD, fill=theme.CARD, outline=theme.BORDER)
    left = sheet.x + theme.DIALOG_PADDING
    top = sheet.y + theme.DIALOG_BORDER_WIDTH + theme.DIALOG_PADDING
    for line in title_lines:
        canvas.text_in(Rect(left, top, inner_width, line_height), line, theme.FONT_VALUE, theme.TEXT, Weight.BOLD,
                       Align.LEFT)
        top += line_height
    top += title_gap
    for line, colour in lines:
        canvas.text(left, top, line, theme.FONT_SMALL, colour)
        top += text_height
    top += theme.DIALOG_TEXT_GAP
    button_width = (inner_width - (button_count - 1) * theme.ROW_CONTROL_GAP) // button_count
    targets = [Target(SCREEN, Action(ActionKind.NOTHING)), Target(sheet, Action(ActionKind.NOTHING))]
    for index in range(button_count):
        rect = Rect(left + index * (button_width + theme.ROW_CONTROL_GAP), top, button_width, theme.BUTTON_HEIGHT)
        targets.append(draw_button(rect, index))
    return Layout(tuple(targets))


def _ready(canvas: Canvas, data: DeviceData, ui: UiState, translator: Translator) -> Layout:
    status = data.update
    is_watering = data.active is not None  # a 'watering' refusal in the status goes stale once the run ends
    paragraphs = [(translator.text('upd.readyText'), theme.TEXT_DIM)]
    if is_watering:
        paragraphs.append((translator.text('upd.waitWatering'), theme.WARN))
    install, later = translator.text('upd.install'), translator.text('upd.later')

    def draw_button(rect: Rect, index: int) -> Target:
        if index == 1:
            return button(canvas, rect, later, Action(ActionKind.POSTPONE_UPDATE), ui.pressed)
        if is_watering:  # the controller refuses it as well; the button says so before the tap
            return _disabled_button(canvas, rect, install)
        return button(canvas, rect, install, Action(ActionKind.APPLY_UPDATE), ui.pressed, ButtonStyle.GO)

    return _dialog(canvas, translator.text('upd.readyTitle', version=status.version), tuple(paragraphs), 2,
                   draw_button)


def _result(canvas: Canvas, status: UpdateStatus, ui: UiState, translator: Translator) -> Layout:
    key = 'upd.confirmed' if status.phase is UpdatePhase.CONFIRMED else 'upd.rolledBack'
    label = translator.text('upd.ok')
    action = Action(ActionKind.DISMISS_UPDATE_RESULT, result_key(status))

    def draw_button(rect: Rect, index: int) -> Target:
        return button(canvas, rect, label, action, ui.pressed, ButtonStyle.GO)

    # A sentence, not a title: the rolled-back text is too long for one line.
    return _dialog(canvas, None, ((translator.text(key, version=status.version), theme.TEXT),), 1, draw_button)


def _banner(canvas: Canvas, data: DeviceData, translator: Translator) -> None:
    """Not blocking: the screens below stay usable while the new version proves itself."""
    status = data.update
    content = layout.content_rect(data)
    rect = Rect(content.x, content.bottom - BANNER_HEIGHT, content.width, BANNER_HEIGHT)
    text = (translator.text('upd.verifyingShort') if status.seconds_left is None
            else translator.text('upd.verifying', seconds=status.seconds_left))
    shown = canvas.fitted(text, theme.FONT_SMALL, rect.width - 2 * BANNER_PADDING_X, Weight.BOLD)
    canvas.rounded(rect, BANNER_HEIGHT // 2, fill=theme.WARN)
    canvas.text_in(rect.inset(BANNER_PADDING_X, 0), shown, theme.FONT_SMALL, theme.TEXT_ON_LIGHT, Weight.BOLD)
