import json, pathlib, re, unittest
ROOT = pathlib.Path(__file__).resolve().parent.parent
class Docs(unittest.TestCase):
    def test_criteria_count_matches_readme(self):
        criteria = json.loads((ROOT / "config/criteria.json").read_text())
        self.assertEqual(sum(c["weight"] for c in criteria), 1000)
        text = (ROOT / "README.md").read_text()
        self.assertEqual(int(re.search(r"using (\d+) weighted criteria", text).group(1)), len(criteria))
