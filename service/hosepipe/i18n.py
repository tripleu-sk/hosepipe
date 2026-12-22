"""Translations: one flat JSON file per language in `locales/`, English is the default and the fallback.

Pure Python, no `locale` module: that module depends on which locales a minimal Debian image has
generated and on process-global state, so the few rules we need (plurals, decimal separator) are tables here.
"""
from __future__ import annotations

import json
import logging
import math
import re
import string
from collections.abc import Callable, Mapping
from datetime import date
from pathlib import Path

from hosepipe.contract import DEFAULT_LANGUAGE

Catalog = Mapping[str, str]

LOCALES_DIRECTORY = Path(__file__).resolve().parent / 'locales'
LANGUAGE_NAME_KEY = '_language'
LANGUAGE_CODE_PATTERN = re.compile(r'[a-z]{2,3}(-[A-Z]{2})?')
MISSING_NUMBER = '–'
WEEKDAY_KEYS = ('day.mon', 'day.tue', 'day.wed', 'day.thu', 'day.fri', 'day.sat', 'day.sun')
DATE_SHORT_KEY = 'date.short'
OTHER_CATEGORY = 'other'
FEW_MIN_COUNT = 2
FEW_MAX_COUNT = 4

logger = logging.getLogger('hosepipe.i18n')
_FORMATTER = string.Formatter()


class LocaleError(ValueError):
    """A locale file is unreadable or does not have the required shape."""


def _english_plural(count: int) -> str:
    return 'one' if count == 1 else OTHER_CATEGORY


def _west_slavic_plural(count: int) -> str:
    # Slovak and Czech share the rule for whole numbers: 1, then 2-4, then everything else (0 and 5+).
    if count == 1:
        return 'one'
    if FEW_MIN_COUNT <= count <= FEW_MAX_COUNT:
        return 'few'
    return OTHER_CATEGORY


# language -> (rule, categories the rule can return). The checker uses the categories to find gaps.
PLURAL_RULES: dict[str, tuple[Callable[[int], str], tuple[str, ...]]] = {
    'en': (_english_plural, ('one', OTHER_CATEGORY)),
    'sk': (_west_slavic_plural, ('one', 'few', OTHER_CATEGORY)),
    'cs': (_west_slavic_plural, ('one', 'few', OTHER_CATEGORY)),
}
DECIMAL_SEPARATORS = {'en': '.', 'sk': ',', 'cs': ','}


def _base_language(code: str) -> str:
    return code.split('-')[0]


def plural_categories(language: str) -> tuple[str, ...]:
    return PLURAL_RULES.get(_base_language(language), PLURAL_RULES[DEFAULT_LANGUAGE])[1]


def plural_category(language: str, count: int) -> str:
    return PLURAL_RULES.get(_base_language(language), PLURAL_RULES[DEFAULT_LANGUAGE])[0](count)


def format_number(value: float | None, digits: int, language: str) -> str:
    if value is None or not math.isfinite(value):
        return MISSING_NUMBER
    separator = DECIMAL_SEPARATORS.get(_base_language(language), DECIMAL_SEPARATORS[DEFAULT_LANGUAGE])
    return f'{value:.{digits}f}'.replace('.', separator)


def placeholder_names(text: str) -> set[str]:
    """The names of the `{name}` placeholders in `text`.

    Raises LocaleError for anything else in braces: a format spec such as `{ssid:>999999999}` would make
    str.format_map allocate gigabytes, and an index, attribute or conversion reaches into the values.
    """
    try:
        fields = list(_FORMATTER.parse(text))
    except ValueError as error:
        raise LocaleError(f'braces without their pair: {error}') from error
    names = set()
    for _literal, name, format_spec, conversion in fields:
        if name is None:
            continue
        if not name.isidentifier() or format_spec or conversion is not None:
            shown = _shown_field(name, format_spec, conversion)
            raise LocaleError(f'only placeholders of the form {{name}} are allowed, not {shown}')
        names.add(name)
    return names


def _shown_field(name: str, format_spec: str, conversion: str | None) -> str:
    shown_conversion = '' if conversion is None else '!' + conversion
    shown_spec = ':' + format_spec if format_spec else ''
    return '{' + name + shown_conversion + shown_spec + '}'


def _read_catalog(path: Path) -> dict[str, str]:
    try:
        content = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise LocaleError(f'{path.name}: cannot read: {error}') from error
    if not isinstance(content, dict) or not all(
        isinstance(key, str) and isinstance(text, str) for key, text in content.items()
    ):
        raise LocaleError(f'{path.name}: must be a flat JSON object of text values')
    if LANGUAGE_NAME_KEY not in content:
        raise LocaleError(f'{path.name}: missing the reserved key "{LANGUAGE_NAME_KEY}"')
    return content


def load_catalogs(directory: Path | None = None) -> dict[str, Catalog]:
    directory = LOCALES_DIRECTORY if directory is None else directory
    if not directory.is_dir():
        raise LocaleError(f'{directory}: locale directory does not exist')
    catalogs: dict[str, Catalog] = {}
    for path in sorted(directory.glob('*.json')):
        if not LANGUAGE_CODE_PATTERN.fullmatch(path.stem):
            raise LocaleError(f'{path.name}: file name must be a language code such as "en" or "pt-BR"')
        catalogs[path.stem] = _read_catalog(path)
    return catalogs


class _KeepUnknownNames(dict):
    """Leaves a `{name}` without a value as it is, so a missing value never crashes the display."""

    def __missing__(self, name: str) -> str:
        return '{' + name + '}'


def _usable_texts(code: str, catalog: Catalog) -> dict[str, str]:
    """The catalog without the texts whose placeholders placeholder_names refuses; each refusal is logged once."""
    usable = {}
    for key, text in catalog.items():
        try:
            placeholder_names(text)
        except LocaleError as error:
            logger.warning('text for "%s" in "%s" refused, the next language is used instead: %s', key, code, error)
            continue
        usable[key] = text
    return usable


class Translator:
    def __init__(self, catalogs: Mapping[str, Catalog], language: str):
        self._catalogs = {code: _usable_texts(code, catalog) for code, catalog in catalogs.items()}
        self._language = language
        self._reported_keys: set[str] = set()

    @property
    def language(self) -> str:
        return self._language

    def text(self, key: str, **values: object) -> str:
        for code in dict.fromkeys((self._language, DEFAULT_LANGUAGE)):
            template = self._catalogs.get(code, {}).get(key)
            if template is None:
                continue
            rendered = self._fill(template, key, code, values)
            if rendered is not None:
                return rendered
        self._report_once(key)
        return key

    def plural(self, key: str, count: int, **values: object) -> str:
        values = {**values, 'n': count}
        for code in dict.fromkeys((self._language, DEFAULT_LANGUAGE)):
            catalog = self._catalogs.get(code, {})
            for category in (plural_category(code, count), OTHER_CATEGORY):
                if f'{key}.{category}' in catalog:
                    return self.text(f'{key}.{category}', **values)
        return self.text(f'{key}.{OTHER_CATEGORY}', **values)

    def language_name(self, code: str) -> str:
        return self._catalogs.get(code, {}).get(LANGUAGE_NAME_KEY, code)

    def languages(self) -> list[tuple[str, str]]:
        pairs = [(code, self.language_name(code)) for code in self._catalogs]
        return sorted(pairs, key=lambda pair: (pair[0] != DEFAULT_LANGUAGE, pair[1].casefold()))

    def weekday_names(self) -> tuple[str, ...]:
        return tuple(self.text(key) for key in WEEKDAY_KEYS)

    def format_date_short(self, day: date) -> str:
        return self.text(
            DATE_SHORT_KEY,
            weekday=self.weekday_names()[day.weekday()],
            day=day.day,
            month=day.month,
        )

    def _fill(self, template: str, key: str, code: str, values: Mapping[str, object]) -> str | None:
        try:
            return template.format_map(_KeepUnknownNames(values))
        except (ValueError, KeyError, IndexError, AttributeError, TypeError) as error:
            # A translator's typo must not take the display down: use the next language instead.
            logger.warning('broken text for "%s" in "%s": %s', key, code, error)
            return None

    def _report_once(self, key: str) -> None:
        if key in self._reported_keys:
            return
        self._reported_keys.add(key)
        logger.warning('no text for key "%s" in "%s" or "%s"', key, self._language, DEFAULT_LANGUAGE)
