from django.test import SimpleTestCase

from apps.inventory.search import search_tokens


class ItemSearchTokenTests(SimpleTestCase):
    def test_splits_on_spaces_and_strips_inch_marks(self):
        self.assertEqual(search_tokens('Ball valve 1/2"'), ['Ball', 'valve', '1/2'])

    def test_unicode_half_becomes_fraction(self):
        self.assertEqual(search_tokens('Ball valve ½'), ['Ball', 'valve', '1/2'])

    def test_collapses_extra_spaces(self):
        self.assertEqual(search_tokens('  Ball   valve  1/2  '), ['Ball', 'valve', '1/2'])
