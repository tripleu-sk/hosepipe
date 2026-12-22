import contextlib
import importlib.util
import io
import json
import re
import tempfile
import unittest
from datetime import date
from pathlib import Path

from hosepipe.i18n import LocaleError, Translator, format_number, load_catalogs

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
PLACEHOLDER = re.compile(r'\{(\w+)\}')
PLURAL_SUFFIXES = ('one', 'few', 'many', 'other')


def load_checker():
    path = REPOSITORY_ROOT / 'scripts' / 'check_locales.py'
    spec = importlib.util.spec_from_file_location('check_locales', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def plural_base_keys(catalog):
    """Replaces plural keys by their base so key sets of languages with different plural forms compare."""
    return {key.rpartition('.')[0] if key.rpartition('.')[2] in PLURAL_SUFFIXES else key for key in catalog}


class CatalogsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalogs = load_catalogs()

    def test_shipped_languages_load(self):
        self.assertEqual({'en', 'sk', 'cs'}, set(self.catalogs))
        self.assertEqual('Slovenčina', self.catalogs['sk']['_language'])

    def test_languages_have_the_same_keys(self):
        english = plural_base_keys(self.catalogs['en'])
        for language in ('sk', 'cs'):
            self.assertEqual(english, plural_base_keys(self.catalogs[language]), language)

    def test_plural_forms_follow_each_rule(self):
        for language, categories in (('en', {'one', 'other'}), ('sk', {'one', 'few', 'other'}),
                                     ('cs', {'one', 'few', 'other'})):
            found = {key.rpartition('.')[2] for key in self.catalogs[language] if key.startswith('sum.')}
            self.assertEqual(categories, found, language)

    def test_placeholders_equal_english(self):
        english = self.catalogs['en']
        for language in ('sk', 'cs'):
            for key, text in self.catalogs[language].items():
                english_key = key if key in english else key.rpartition('.')[0] + '.other'
                self.assertEqual(set(PLACEHOLDER.findall(english[english_key])), set(PLACEHOLDER.findall(text)),
                                 f'{language}:{key}')

    def test_files_are_sorted(self):
        for language in self.catalogs:
            self.assertEqual(sorted(self.catalogs[language]), list(self.catalogs[language]), language)


class TranslatorTest(unittest.TestCase):
    def setUp(self):
        self.catalogs = {
            'en': {'_language': 'English', 'hello': 'Hello {name}', 'only.en': 'English only', 'bad': 'ok {x}',
                   'item.one': '{n} item', 'item.other': '{n} items'},
            'xx': {'_language': 'Xish', 'hello': 'Ahoj {name}', 'bad': 'broken {', 'item.other': '{n} xs'},
        }

    def test_language_then_english_then_key(self):
        translator = Translator(self.catalogs, 'xx')
        self.assertEqual('Ahoj Eva', translator.text('hello', name='Eva'))
        self.assertEqual('English only', translator.text('only.en'))
        with self.assertLogs('hosepipe.i18n', 'WARNING'):
            self.assertEqual('nope', translator.text('nope'))

    def test_missing_key_is_logged_once(self):
        translator = Translator(self.catalogs, 'en')
        with self.assertLogs('hosepipe.i18n', 'WARNING') as captured:
            translator.text('nope')
            translator.text('nope')
        self.assertEqual(1, len(captured.records))

    def test_unknown_placeholder_is_left_untouched(self):
        self.assertEqual('Hello {name}', Translator(self.catalogs, 'en').text('hello'))

    def test_broken_text_falls_back_to_english(self):
        with self.assertLogs('hosepipe.i18n', 'WARNING'):
            self.assertEqual('ok 1', Translator(self.catalogs, 'xx').text('bad', x=1))

    def test_a_text_with_a_format_spec_is_refused_at_load_and_english_is_used(self):
        catalogs = {**self.catalogs, 'xx': {**self.catalogs['xx'], 'hello': 'Ahoj {name:>999999999}'}}
        with self.assertLogs('hosepipe.i18n', 'WARNING') as captured:
            translator = Translator(catalogs, 'xx')
        self.assertEqual(1, sum('"hello" in "xx" refused' in line for line in captured.output))
        self.assertEqual('Hello Eva', translator.text('hello', name='Eva'))

    def test_unknown_language_uses_english(self):
        self.assertEqual('Hello A', Translator(self.catalogs, 'zz').text('hello', name='A'))

    def test_plural_falls_back_to_other(self):
        translator = Translator(self.catalogs, 'xx')  # English rule picks .one, which xx lacks
        self.assertEqual('1 xs', translator.plural('item', 1))

    def test_languages_sorted_with_english_first(self):
        catalogs = {**self.catalogs, 'aa': {'_language': 'Zulu'}, 'bb': {'_language': 'Alpha'}}
        self.assertEqual([('en', 'English'), ('bb', 'Alpha'), ('xx', 'Xish'), ('aa', 'Zulu')],
                         Translator(catalogs, 'en').languages())
        self.assertEqual('qq', Translator(catalogs, 'en').language_name('qq'))


class ShippedTextsTest(unittest.TestCase):
    PLURAL_CASES = {
        'en': {0: '0 zones · 5 min', 1: '1 zone · 5 min', 2: '2 zones · 5 min', 4: '4 zones · 5 min',
               5: '5 zones · 5 min', 21: '21 zones · 5 min'},
        'sk': {0: '0 zón · 5 min', 1: '1 zóna · 5 min', 2: '2 zóny · 5 min', 4: '4 zóny · 5 min',
               5: '5 zón · 5 min', 21: '21 zón · 5 min'},
        'cs': {0: '0 zón · 5 min', 1: '1 zóna · 5 min', 2: '2 zóny · 5 min', 4: '4 zóny · 5 min',
               5: '5 zón · 5 min', 21: '21 zón · 5 min'},
    }

    def test_plurals(self):
        catalogs = load_catalogs()
        for language, cases in self.PLURAL_CASES.items():
            for count, expected in cases.items():
                self.assertEqual(expected, Translator(catalogs, language).plural('sum', count, m=5),
                                 f'{language} {count}')

    def test_dates_and_weekdays(self):
        catalogs = load_catalogs()
        monday = date(2026, 12, 7)
        self.assertEqual('Mon 7/12', Translator(catalogs, 'en').format_date_short(monday))
        self.assertEqual('Po 7. 12.', Translator(catalogs, 'sk').format_date_short(monday))
        self.assertEqual('Ne', Translator(catalogs, 'cs').weekday_names()[6])
        self.assertEqual(7, len(Translator(catalogs, 'en').weekday_names()))


class FormatNumberTest(unittest.TestCase):
    def test_separators(self):
        self.assertEqual('3.5', format_number(3.456, 1, 'en'))
        self.assertEqual('3,5', format_number(3.456, 1, 'sk'))
        self.assertEqual('3,46', format_number(3.456, 2, 'cs'))
        self.assertEqual('3,5', format_number(3.456, 1, 'sk-SK'))
        self.assertEqual('4', format_number(3.9, 0, 'cs'))

    def test_missing_values(self):
        for value in (None, float('nan'), float('inf')):
            self.assertEqual('–', format_number(value, 1, 'en'))


class MalformedFilesTest(unittest.TestCase):
    def load_with(self, name, content):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / name).write_text(content, encoding='utf-8')
            return load_catalogs(Path(directory))

    def assert_rejected(self, name, content):
        with self.assertRaises(LocaleError) as context:
            self.load_with(name, content)
        self.assertIn(name, str(context.exception))

    def test_rejections(self):
        self.assert_rejected('en.json', '{not json')
        self.assert_rejected('en.json', '["list"]')
        self.assert_rejected('en.json', '{"_language": "English", "a": 1}')
        self.assert_rejected('en.json', '{"_language": "English", "a": {"b": "c"}}')
        self.assert_rejected('en.json', '{"a": "b"}')
        self.assert_rejected('English.json', '{"_language": "English"}')

    def test_missing_directory(self):
        with self.assertRaises(LocaleError):
            load_catalogs(Path('/nonexistent/locales'))

    def test_accepts_region_code(self):
        self.assertIn('pt-BR', self.load_with('pt-BR.json', '{"_language": "Português"}'))


class CheckerTest(unittest.TestCase):
    ENGLISH = {'_language': 'English', 'a': 'A {x}', 'b': 'B', 'item.one': '{n} item', 'item.other': '{n} items'}
    COMPLETE = {'_language': 'Xish', 'a': 'AA {x}', 'b': 'BB', 'item.one': '{n} i', 'item.other': '{n} is'}

    @classmethod
    def setUpClass(cls):
        cls.checker = load_checker()

    def run_checker(self, locale, *flags, english=None):
        with tempfile.TemporaryDirectory() as directory:
            for code, content in (('en', english or self.ENGLISH), ('xx', locale)):
                (Path(directory) / f'{code}.json').write_text(json.dumps(content), encoding='utf-8')
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = self.checker.main([*flags, directory])
        return code, output.getvalue()

    def test_complete(self):
        code, output = self.run_checker(self.COMPLETE, '--strict')
        self.assertEqual(0, code)
        self.assertIn('100 %', output)

    def test_missing_key_passes_unless_strict(self):
        locale = {k: v for k, v in self.COMPLETE.items() if k != 'b'}
        code, output = self.run_checker(locale)
        self.assertEqual(0, code)
        self.assertIn('missing: b', output)
        self.assertIn('75 %', output)
        self.assertEqual(1, self.run_checker(locale, '--strict')[0])

    def test_incomplete_plural_set_is_named(self):
        locale = {k: v for k, v in self.COMPLETE.items() if k != 'item.one'}
        code, output = self.run_checker(locale, '--strict')
        self.assertEqual(1, code)
        self.assertIn('incomplete plurals: item.one', output)

    def test_extra_key_fails(self):
        code, output = self.run_checker({**self.COMPLETE, 'zzz': 'Z'})
        self.assertEqual(1, code)
        self.assertIn('extra: zzz', output)

    def test_placeholder_typo_fails(self):
        code, output = self.run_checker({**self.COMPLETE, 'a': 'AA {y}'})
        self.assertEqual(1, code)
        self.assertIn('a: expected', output)

    def test_any_placeholder_but_a_plain_name_fails(self):
        for text in ('AA {x:>999999999}', 'AA {x!r}', 'AA {x.real}', 'AA {x[0]}', 'AA {}', 'AA {0}', 'AA {x'):
            with self.subTest(text=text):
                code, output = self.run_checker({**self.COMPLETE, 'a': text})
                self.assertEqual(1, code)
                self.assertIn('unsafe placeholders: a:', output)

    def test_escaped_braces_are_plain_text(self):
        code, _output = self.run_checker({**self.COMPLETE, 'a': 'AA {{literal}} {x}'})
        self.assertEqual(0, code)

    def test_an_unsafe_english_text_fails(self):
        code, output = self.run_checker(self.COMPLETE, english={**self.ENGLISH, 'b': 'B {x:>99}'})
        self.assertEqual(1, code)
        self.assertIn('en.json: b:', output)

    def test_empty_text_is_reported(self):
        code, output = self.run_checker({**self.COMPLETE, 'b': ' '})
        self.assertEqual(0, code)
        self.assertIn('empty: b', output)

    def test_malformed_english_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / 'en.json').write_text('{oops', encoding='utf-8')
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(1, self.checker.main([directory]))

    def test_shipped_locales_pass_strict(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, self.checker.main(['--strict']))


if __name__ == '__main__':
    unittest.main()
