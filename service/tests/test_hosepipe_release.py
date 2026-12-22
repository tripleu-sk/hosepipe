import unittest

from hosepipe.release import booted_slot, release_name


class BootedSlotTest(unittest.TestCase):
    def test_finds_the_slot_among_other_words(self):
        self.assertEqual(booted_slot('console=ttyO0 root=PARTUUID=52414d31-04 hosepipe.slot=b ro\n'), 'b')

    def test_none_without_the_parameter_or_with_an_unknown_slot(self):
        self.assertIsNone(booted_slot('root=PARTUUID=52414d31-02 ro'))
        self.assertIsNone(booted_slot('hosepipe.slot=c'))
        self.assertIsNone(booted_slot(''))


class ReleaseNameTest(unittest.TestCase):
    def test_first_line_stripped(self):
        self.assertEqual(release_name('v1.0.0-2-gabc1234-dirty\nignored\n'), 'v1.0.0-2-gabc1234-dirty')

    def test_none_for_an_empty_file(self):
        self.assertIsNone(release_name(' \n'))
