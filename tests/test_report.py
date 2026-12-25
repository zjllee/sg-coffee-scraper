import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import coffee_agent
from check_site import inline_data


class TestReport(unittest.TestCase):
    def test_template_is_filled_into_both_pages_without_breaking_out_of_the_script(self):
        data = {"roasters": [{"name": "</script><b>Shop's \"__INLINE_DATA__\"", "coffees": []}]}
        with TemporaryDirectory() as temp, mock.patch.object(coffee_agent, "BASE", Path(temp)):
            coffee_agent.generate_report(data)
            html = (Path(temp) / "index.html").read_text(encoding="utf-8")
            self.assertEqual(html, (Path(temp) / "coffee_report.html").read_text(encoding="utf-8"))
        self.assertEqual(inline_data(html), data)
        self.assertEqual(html.count("</script>"), 1)


if __name__ == "__main__":
    unittest.main()
