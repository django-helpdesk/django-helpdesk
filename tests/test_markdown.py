from time import process_time
from unittest.mock import patch

from django.test import SimpleTestCase

from helpdesk.models import get_markdown


class MarkDown(SimpleTestCase):
    """Test work Markdown functional"""

    def test_markdown_html_tab(self):
        expected_value = "<p>&lt;div&gt;test&lt;div&gt;</p>"
        input_value = "<div>test<div>"
        output_value = get_markdown(input_value)
        self.assertEqual(output_value, expected_value)

    def test_markdown_nl2br(self):
        """warning, after Line 1 - two withespace, else did't work"""
        expected_value = "<p>Line 1<br>\n                    Line 2</p>"
        input_value = """Line 1  
                    Line 2"""
        output_value = get_markdown(input_value)
        self.assertEqual(output_value, expected_value)

    def test_markdown_fenced_code(self):
        expected_value = '<h1>Title</h1>\n<pre><code class="language-python"># import os\n</code></pre>'
        input_value = """
# Title

```python
# import os
```
        """
        output_value = get_markdown(input_value)
        self.assertEqual(output_value, expected_value)

    def test_markdown_link_correct_protocol(self):
        expected_value = '<p><a href="http://www.yahoo.ru">www.google.com</a></p>'
        input_value = "[www.google.com](http://www.yahoo.ru)"
        output_value = get_markdown(input_value)
        self.assertEqual(output_value, expected_value)

    def test_markdown_link_not_correct_protocol(self):
        expected_value = "<p><a>www.google.com</a></p>"
        input_value = "[www.google.com](aaaa://www.yahoo.ru)"
        output_value = get_markdown(input_value)
        self.assertEqual(output_value, expected_value)

    def test_multiline_markdown_link_with_correct_and_incorrect_protocol(self):
        expected_value = '<p>This<a href="http://alert.javascript.test">XSS</a></p>\n<p>Line 2: <a>TEST</a></p>'
        input_value = "This[XSS](http://alert.javascript.test)\n\nLine 2: [TEST](javascript:alert(document.domain);)"
        output_value = get_markdown(input_value)
        self.assertEqual(output_value, expected_value)

    def test_multiline_markdown_link_with_correct_and_incorrect_protocol_twice_declared(
        self,
    ):
        expected_value = '<p>This<a href="http://alert.javascript.test">XSS</a></p>\n<p>FAKE IT TILL YOU MAKE IT: <a>TEST</a></p>'
        input_value = "This[XSS](http://alert.javascript.test)\n\nFAKE IT TILL YOU MAKE IT: [TEST](javascript:javascript:alert(document.domain);)"
        output_value = get_markdown(input_value)
        self.assertEqual(output_value, expected_value)

    def test_markdown_link_with__multiple_incorrect_protocols(self):
        expected_value = "<p>First one:<a>XSS1</a> ...try again: <a>XSS2</a></p>"
        input_value = "First one:[XSS1](javascript:alert(document.domain);) ...try again: [XSS2](javascript:javascript:alert(document.domain);)"
        output_value = get_markdown(input_value)
        self.assertEqual(output_value, expected_value)

    def test_costly_text_is_shown_as_escaped_plain_text(self):
        for text in (
            "[" * 5000,
            "[" * 2500 + "]" * 2500,
            "`a" * 5000,
            "a\n" * 30_000,
            "~~~a\n\n" * 5000,
            "a" * 100_001,
        ):
            with self.subTest(text=text[:10]), patch("helpdesk.models.markdown") as md:
                output = get_markdown(f"<b>{text}")
                md.assert_not_called()
                self.assertTrue(output.startswith("<p>&lt;b&gt;"))

    def test_long_ordinary_text_is_rendered(self):
        paragraph = "See [the page](https://example.com/) and `code` here.\n\n"
        output = get_markdown(paragraph * 1000)
        self.assertEqual(output.count('<a href="https://example.com/">'), 1000)

    def test_long_log_is_rendered(self):
        with patch("helpdesk.models.markdown", return_value="") as md:
            get_markdown("2026-12-28 10:00:00 INFO worker ready\n" * 1500)
        md.assert_called_once()

    def test_unfinished_links_are_rendered_quickly(self):
        text = "".join(f"[b{i}](x:" for i in range(4000)) + "z" + ")" * 4000
        start = process_time()
        get_markdown(text)
        self.assertLess(process_time() - start, 1)
