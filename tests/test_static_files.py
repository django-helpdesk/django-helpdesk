from pathlib import Path

from django.test import SimpleTestCase

import helpdesk


class StaticFilesTests(SimpleTestCase):
    def test_no_html_page_is_served_as_a_static_file(self):
        static = Path(helpdesk.__file__).parent / "static"
        self.assertEqual([str(p) for p in static.rglob("*.htm*")], [])
