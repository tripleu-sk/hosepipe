# Translations

Each language is one JSON file in this directory. English (`en.json`) is the default and the fallback.

## Add a language

1. Copy `en.json` to `<code>.json`. The code is the ISO 639 language code, for example `de` or `pt-BR`.
2. Set `"_language"` to the name of your language in that language, for example `"Deutsch"`.
3. Translate the values. Keep the keys exactly as they are.
4. Keep every placeholder such as `{ssid}` or `{n}` in the text. You may move it, but not rename it. Write it
   exactly as English does: a name in braces, nothing else inside (no `:`, `!`, `.` or `[`). A text with any
   other placeholder is refused and the English one is shown instead.
5. Keep the keys sorted and the file in UTF-8.
6. Run `python3 scripts/check_locales.py` from the repository root and fix what it reports.
7. Open a pull request.

## Plurals

A text that contains a count has one key per plural form, with the suffix `.one`, `.few`, `.many` or `.other`.
English uses `.one` (1) and `.other`. Slovak and Czech use `.one` (1), `.few` (2 to 4) and `.other` (0 and 5 or more).
Example in Slovak:

    "sum.one": "{n} zóna · {m} min",
    "sum.few": "{n} zóny · {m} min",
    "sum.other": "{n} zón · {m} min"

Plural rules live in `service/hosepipe/i18n.py` (`PLURAL_RULES`). A language that is not in that table uses the
English rule, so a language that needs more forms also needs a small rule added there.

## Missing keys

A partial translation is welcome. A key that is missing in your file is shown in English, so nothing breaks.
The checker prints the percentage translated. It fails on keys that do not exist in English and on placeholders
that differ from English. `--strict` also fails on missing keys.
