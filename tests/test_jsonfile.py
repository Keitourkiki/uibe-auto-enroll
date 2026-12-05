import tempfile, unittest
from pathlib import Path
from enroll.jsonfile import load_json, save_json

class T(unittest.TestCase):
    def test_roundtrip_missing_and_corrupt(self):
        d = Path(tempfile.mkdtemp()); p = d / "s.json"
        self.assertEqual(load_json(p, []), [])
        save_json(p, [{"a": "中"}], indent=2)
        self.assertEqual(load_json(p, []), [{"a": "中"}])
        p.write_text('[{"a": ', encoding="utf-8")          # 模拟写到一半断电
        self.assertEqual(load_json(p, []), [])
        self.assertFalse(p.exists())
        self.assertEqual(len(list(d.glob("s.json.corrupt-*"))), 1)

if __name__ == "__main__":
    unittest.main()
