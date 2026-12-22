"""Colours, sizes and fixed geometry of the display. Every drawing module takes its numbers from here.

The values come from the approved prototype (v7); the typeface is DejaVu Sans, which the image already carries.
"""
from __future__ import annotations

Colour = tuple[int, int, int] | tuple[int, int, int, int]  # RGB, or RGBA with alpha 0..255

SCREEN_WIDTH = 480
SCREEN_HEIGHT = 272

SURFACE: Colour = (0x0F, 0x0E, 0x10)  # screen background
CARD: Colour = (0x1A, 0x19, 0x1C)
CARD_RAISED: Colour = (0x2E, 0x2D, 0x30)  # default button, selected segment, keyboard key
SHADE: Colour = (0x08, 0x07, 0x0A)  # rail, progress track, segmented track
BORDER: Colour = (255, 255, 255, 36)  # 14 % white: card and rail borders
SEPARATOR: Colour = (255, 255, 255, 20)  # 8 % white: list row separators
TEXT: Colour = (0xF6, 0xF7, 0xF9)
TEXT_DIM: Colour = (0xD2, 0xD8, 0xE0)
TEXT_ON_LIGHT: Colour = (0x1E, 0x1E, 0x20)  # text on OK, SUN and WARN fills
OK: Colour = (0x00, 0xAD, 0xEE)  # on, selected, running, water
WARN: Colour = (0xF6, 0x97, 0x45)  # offline, skipped, changed dose
DANGER: Colour = (0xEB, 0x00, 0x8B)  # stop, delete
SUN: Colour = (0xFD, 0xCE, 0x33)  # no weather data, watering bars
WHITE: Colour = (0xFF, 0xFF, 0xFF)
SWITCH_TRACK_OFF: Colour = (0x4A, 0x4A, 0x52)
PLACEHOLDER: Colour = (0x6B, 0x72, 0x80)  # dashes of a zone without a photo
MODAL_BACKDROP: Colour = (8, 7, 10, 204)  # 80 %
BRAND_GRADIENT: tuple[tuple[float, Colour], ...] = (
    (0.0, SUN), (0.30, WARN), (0.62, DANGER), (1.0, OK))  # position along the strip, colour
BRAND_STRIP_HEIGHT = 2

# Font sizes in pixels. DejaVu Sans is wider than the prototype's face: text that must fit is cut with an ellipsis.
FONT_RAIL = 10
FONT_LABEL = 12
FONT_CHIP = 12
FONT_SMALL = 13
FONT_BODY = 14
FONT_BUTTON = 15
FONT_VALUE = 16
FONT_TITLE = 17
FONT_HEADLINE = 19
FONT_TEMPERATURE = 26
FONT_MINUTES = 30
FONT_COUNTDOWN = 34
FONT_COUNTDOWN_LARGE = 40

RADIUS_CARD = 14
RADIUS_BUTTON = 10
RADIUS_PHOTO = 10
RADIUS_KEY = 8
RADIUS_BAR = 4

RAIL_WIDTH = 58  # its 1 px right border included
CONTENT_PADDING_X = 10
CONTENT_PADDING_Y = 8
CONTENT_LEFT = RAIL_WIDTH + CONTENT_PADDING_X  # 68
CONTENT_TOP = CONTENT_PADDING_Y  # 8
CONTENT_WIDTH = SCREEN_WIDTH - CONTENT_LEFT - CONTENT_PADDING_X  # 402
CONTENT_BOTTOM = SCREEN_HEIGHT - CONTENT_PADDING_Y  # 264
HEADER_HEIGHT = 28
HEADER_GAP = 6
BODY_TOP = CONTENT_TOP + HEADER_HEIGHT + HEADER_GAP  # 42
GAP = 6  # between cards and between buttons
MIN_TOUCH_SIZE = 44
BUTTON_HEIGHT = 44
SWITCH_WIDTH = 56
PROGRESS_HEIGHT = 8

DRAG_THRESHOLD_PIXELS = 8  # a press inside a scroll area that moves further than this is a drag, not a tap
TOAST_SECONDS = 3.5
TOAST_WITH_UNDO_SECONDS = 7.0

# Widgets and chrome (spec 1.3 to 1.5, 2.15)
PRESSED_BRIGHTNESS = 1.35  # a touched element is drawn this much brighter
DIMMED_OPACITY = 153  # 60 % of 255: the picture of a zone that is not in use
BUTTON_PADDING_X = 8  # label never touches the button's edge
BUTTON_ICON_SIZE = 16
BUTTON_ICON_GAP = 6
ICON_BUTTON_ICON_SIZE = 20
SWITCH_TRACK_WIDTH = 46
SWITCH_TRACK_HEIGHT = 26
SWITCH_KNOB_SIZE = 20
SWITCH_KNOB_INSET = 3
CHIP_PADDING_X = 10
CHIP_PADDING_Y = 3
BADGE_MIN_WIDTH = 20
BADGE_HEIGHT = 20
BADGE_PADDING_X = 5
BADGE_FILL: Colour = (8, 7, 10, 191)  # 75 %
RAIL_ITEM_COUNT = 5
RAIL_ICON_SIZE = 20
RAIL_ICON_GAP = 2
RAIL_CURRENT_BAR_WIDTH = 3
RAIL_LABEL_PADDING_X = 2
BACK_BUTTON_WIDTH = 44
BACK_BUTTON_HEIGHT = 36
BACK_BUTTON_OVERHANG = 8  # the back button starts this far left of the content box
HEADER_TITLE_GAP = 8  # between the title and the right text
HEADER_BACK_GAP = 6  # between the back button and the title
TOAST_BOTTOM_MARGIN = 6  # between the pill and the bottom of the content box
TOAST_MIN_HEIGHT = 32
TOAST_PADDING_X = 14
TOAST_PADDING_Y = 6
UNREACHABLE_CARD_HEIGHT = 64
UNREACHABLE_PADDING_X = 12

# Program editor widgets and the delete dialog (spec 1.4, 2.6)
SEGMENT_TRACK_RADIUS = 10
SEGMENT_CELL_RADIUS = 8
SEGMENT_PADDING = 3
SEGMENT_GAP = 3
SEGMENT_CELL_PADDING_X = 10
ROW_CONTROL_GAP = 8  # between the controls of a settings row, and between its text and its controls
STEPPER_VALUE_WIDTH = 64
HEADER_BUTTON_HEIGHT = 36  # the buttons a screen puts at the right end of the header
TOAST_LINK_GAP = 10
DIALOG_WIDTH = 330
DIALOG_PADDING = 14
DIALOG_TITLE_GAP = 6
DIALOG_TEXT_GAP = 12
DIALOG_TEXT_LINES = 3  # the Wi-Fi confirmation's text is the longest
DIALOG_BORDER_WIDTH = 1

# On-screen keyboard (spec 1.4, 2.14): it covers the whole screen, so it has its own padding and no rail.
FONT_KEY = 18
KEYBOARD_PADDING_X = 6
KEYBOARD_PADDING_TOP = 6
KEYBOARD_PADDING_BOTTOM = 5
KEYBOARD_GAP = 4  # between keys, between key rows and between the input row, the hint and the keys
KEYBOARD_BACK_WIDTH = 44
KEYBOARD_INPUT_GAP = 6  # between the back button and the text field
KEYBOARD_INPUT_HEIGHT = 34
KEYBOARD_HINT_HEIGHT = 16
KEYBOARD_HINT_PADDING_X = 4
KEYBOARD_SHORT_ROW_INSET = 20  # a key row of fewer than ten keys is narrowed by this much on each side
KEYBOARD_FIELD_BORDER = 2
KEYBOARD_FIELD_PADDING_X = 10
KEYBOARD_CARET_WIDTH = 2
KEYBOARD_CARET_HEIGHT = 18
KEYBOARD_CARET_GAP = 2  # between the text and the caret
KEYBOARD_BACK_ICON_SIZE = 20
KEYBOARD_SHIFT_ICON_SIZE = 18
KEYBOARD_ERASE_ICON_SIZE = 20
KEYBOARD_CHECK_ICON_SIZE = 20
