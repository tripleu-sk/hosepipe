#!/usr/bin/env python3
"""Compare every locale file with en.json.

Usage: python3 scripts/check_locales.py [--strict] [directory]

Exit code 1 when en.json is malformed, any text has a placeholder other than a plain {name} (no format spec,
conversion, index or attribute), or a locale has extra keys or placeholders that differ from English.
Missing keys are only reported (a partial translation is welcome) unless --strict is given.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'service'))

from hosepipe.i18n import (  # noqa: E402
    DEFAULT_LANGUAGE,
    LANGUAGE_NAME_KEY,
    LOCALES_DIRECTORY,
    OTHER_CATEGORY,
    LocaleError,
    load_catalogs,
    placeholder_names,
    plural_categories,
)

PERCENT = 100


def unsafe_texts(catalog: dict[str, str]) -> dict[str, str]:
    """Key -> why its text is refused; the Translator would not use these texts."""
    refused = {}
    for key, text in catalog.items():
        try:
            placeholder_names(text)
        except LocaleError as error:
            refused[key] = str(error)
    return refused


def plural_bases(english: dict[str, str]) -> set[str]:
    suffix = '.' + OTHER_CATEGORY
    return {key[: -len(suffix)] for key in english if key.endswith(suffix)}


def expected_keys(english: dict[str, str], language: str) -> dict[str, str]:
    """Maps each key this language must have to the English key whose placeholders it must match."""
    bases = plural_bases(english)
    expected = {}
    for key in english:
        base = key.rpartition('.')[0]
        if base not in bases:
            expected[key] = key
            continue
        for needed in plural_categories(language):
            expected[f'{base}.{needed}'] = f'{base}.{OTHER_CATEGORY}'
    expected.pop(LANGUAGE_NAME_KEY, None)
    return expected


def check_language(english: dict[str, str], catalog: dict[str, str], language: str) -> dict[str, list[str]]:
    expected = expected_keys(english, language)
    present = {key: text for key, text in catalog.items() if key != LANGUAGE_NAME_KEY}
    bases = plural_bases(english)
    started_plurals = {key.rpartition('.')[0] for key in present if key.rpartition('.')[0] in bases}
    missing = sorted(set(expected) - set(present))
    unsafe = unsafe_texts(present)
    comparable = {key: text for key, text in present.items() if key in expected and key not in unsafe}
    return {
        'missing': missing,
        'extra': sorted(set(present) - set(expected)),
        'unsafe placeholders': sorted(f'{key}: {reason}' for key, reason in unsafe.items()),
        'placeholders': sorted(
            f'{key}: expected {sorted(placeholder_names(english[expected[key]]))}, '
            f'found {sorted(placeholder_names(text))}'
            for key, text in comparable.items()
            if placeholder_names(text) != placeholder_names(english[expected[key]])
        ),
        'incomplete plurals': sorted(key for key in missing if key.rpartition('.')[0] in started_plurals),
        'empty': sorted(key for key, text in present.items() if not text.strip()),
    }


def translated_percent(report: dict[str, list[str]], english: dict[str, str], language: str) -> int:
    total = len(expected_keys(english, language))
    return PERCENT if total == 0 else PERCENT * (total - len(report['missing'])) // total


def print_report(language: str, name: str, percent: int, report: dict[str, list[str]]) -> None:
    print(f'{language} ({name}): {percent} % translated')
    for problem, items in report.items():
        for item in items:
            print(f'  {problem}: {item}')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--strict', action='store_true', help='missing keys also fail the check')
    parser.add_argument('directory', nargs='?', type=Path, default=LOCALES_DIRECTORY)
    arguments = parser.parse_args(argv)
    try:
        catalogs = load_catalogs(arguments.directory)
    except LocaleError as error:
        print(f'error: {error}')
        return 1
    english = catalogs.get(DEFAULT_LANGUAGE)
    if english is None:
        print(f'error: {DEFAULT_LANGUAGE}.json is missing in {arguments.directory}')
        return 1
    unsafe_english = unsafe_texts(dict(english))
    if unsafe_english:
        for key, reason in sorted(unsafe_english.items()):
            print(f'error: {DEFAULT_LANGUAGE}.json: {key}: {reason}')
        return 1
    failed = False
    for language, catalog in catalogs.items():
        if language == DEFAULT_LANGUAGE:
            continue
        report = check_language(english, dict(catalog), language)
        percent = translated_percent(report, dict(english), language)
        print_report(language, catalog[LANGUAGE_NAME_KEY], percent, report)
        failed |= bool(report['extra'] or report['unsafe placeholders'] or report['placeholders']
                       or (arguments.strict and report['missing']))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
