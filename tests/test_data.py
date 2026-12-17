import csv
import hashlib
import io
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from bench_data import Bench, export_csv


class BenchDataTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.bench = Bench(self.root)

    def add(self, name="作品.html", **changes):
        data = dict(channel="演示渠道", model="计数器-v1", answer_A=35, answer_B=34,
                    allocation=[15, 12, 8])
        path = self.bench.entries / name
        path.write_text(
            "<!-- <script id='bench-meta' type='application/json'>{}</script> -->"
            "<SCRIPT id='bench-meta' TYPE=application/json>\n"
            + json.dumps(data | changes, ensure_ascii=False) + "\n</SCRIPT>",
            encoding="utf-8-sig",
        )
        return path

    def entries(self):
        return self.bench.snapshot()["entries"]

    def rate(self, name="作品.html", **patches):
        self.bench.save({"reviews": {name: patches}})

    def test_scan(self):
        self.assertEqual(self.bench.snapshot(), {"ground_truth": {"A": 35, "B": 35}, "entries": []})
        self.add("ignored.htm")
        self.add("ignored.html.txt")
        (self.bench.entries / "folder").mkdir()
        self.add("folder/skipped.html")
        path = self.add("submission.HTML")
        item, = self.entries()
        self.assertEqual(item["filename"], path.name)
        self.assertEqual(item["version"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(item["size"], path.stat().st_size)
        self.assertAlmostEqual(item["mtime"], path.stat().st_mtime * 1000, delta=0.001)
        self.assertEqual(item["channel"], "演示渠道")
        self.assertEqual(item["model"], "计数器-v1")
        self.assertTrue(item["valid"])
        self.assertIsNone(item["total"])

    def test_incomplete_and_broken_metadata(self):
        self.add(channel="   ", answer_A="35分")
        item, = self.entries()
        self.assertEqual(item["channel"], "未知渠道")
        self.assertEqual(item["model"], "计数器-v1")
        self.assertEqual(item["answer_A"], "35分")
        self.assertFalse(item["valid"])
        for invalid in ([15, 12, True], [15, 12, 8.0], [15, "12", 8], [1, 2], None, "15/12/8"):
            self.add(allocation=invalid)
            self.assertFalse(self.entries()[0]["valid"])
        for raw in (b"", b"\xff", b"<script type=application/json id=bench-meta>{invalid}</script>"):
            self.add().write_bytes(raw)
            item, = self.entries()
            self.assertFalse(item["valid"])
            self.assertEqual(item["model"], "未标注模型")

    def test_scores_merge_clear_and_round(self):
        self.add()
        self.rate(reasoning=8)
        self.assertEqual(self.entries()[0]["total"], 8)
        self.rate(visual=9)
        self.assertEqual(self.entries()[0]["total"], 17)
        self.rate(visual=None)
        self.assertEqual(self.entries()[0]["total"], 8)
        self.rate(reasoning=None)
        self.assertIsNone(self.entries()[0]["total"])
        self.rate(reasoning=0)
        self.assertEqual(self.entries()[0]["total"], 0)
        self.rate(reasoning=0.1, visual=0.2)
        self.assertEqual(Bench(self.root).snapshot()["entries"][0]["total"], 0.3)
        reviews = json.loads(self.bench.scores.read_text(encoding="utf-8"))["reviews"]
        self.assertEqual(reviews["作品.html"], {"reasoning": 0.1, "visual": 0.2, "total": 0.3})

    def test_filename_identity(self):
        path = self.add()
        self.rate(reasoning=10)
        version = self.entries()[0]["version"]
        self.add(model="新版")
        self.assertNotEqual(self.entries()[0]["version"], version)
        self.assertEqual(self.entries()[0]["total"], 10)
        moved = path.rename(path.with_name("其他.html"))
        self.assertIsNone(self.entries()[0]["total"])
        with self.assertRaisesRegex(ValueError, "作品已移出"):
            self.rate(visual=9)
        self.rate(moved.name, reasoning=3)
        moved.rename(path)
        self.assertEqual(self.entries()[0]["total"], 10)

    def test_invalid_update_is_atomic(self):
        self.add()
        original = self.bench.scores.read_bytes()
        for invalid in (-1, 11, 2.22, True, "1", float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                self.bench.save({"ground_truth": {"A": 0, "B": 1},
                                 "reviews": {"作品.html": {"visual": invalid}}})
        for invalid in ({}, {"A": 1}, {"A": "35", "B": 35}, {"A": False, "B": 35}):
            with self.assertRaises(ValueError):
                self.bench.save({"ground_truth": invalid})
        with patch.object(Path, "replace", side_effect=PermissionError), self.assertRaises(ValueError):
            self.rate(visual=5)
        self.assertEqual(self.bench.scores.read_bytes(), original)
        self.assertFalse(list(self.root.glob(".scores-*")))

    def test_corrupt_file_is_never_overwritten(self):
        for broken in (b"{", b"{}", b'{"ground_truth":{"A":1,"B":2},"reviews":{"x":{"visual":11}}}'):
            self.bench.scores.write_bytes(broken)
            reopened = Bench(self.root)
            with self.assertRaisesRegex(ValueError, "scores.json 无效"):
                reopened.snapshot()
            with self.assertRaisesRegex(ValueError, "scores.json 无效"):
                reopened.save({"ground_truth": {"A": 1, "B": 2}})
            self.assertEqual(self.bench.scores.read_bytes(), broken)

    def test_concurrent_patches(self):
        names = [f"{i}.html" for i in range(8)]
        for name in names:
            self.add(name)
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = [pool.submit(self.rate, name, **{axis: 8})
                    for name in names for axis in ("reasoning", "visual")]
            for job in jobs:
                job.result()
        self.assertEqual([entry["total"] for entry in self.entries()], [16] * len(names))

    def test_rank_score_time_name_and_unrated(self):
        for i, total in enumerate([None, 0, 7, 7, 7, 8]):
            path = self.add(f"{i}.html")
            os.utime(path, (1700000000, 1700000000 + int(i == 4)))
            self.rate(path.name, reasoning=total)
        self.assertEqual([item["filename"] for item in self.entries()], [f"{i}.html" for i in (5, 4, 2, 3, 1, 0)])
        self.assertEqual([item["rank"] for item in self.entries()], list(range(1, 7)))

    def test_csv_all_columns_order_and_correctness(self):
        self.add()
        self.add("=计算.html", channel='=1+1', model='模型,"\n甲', answer_A="035", answer_B="35分")
        self.add("缺配比.html", answer_B="35", allocation=None)
        self.rate(reasoning=8, visual=9)
        self.rate("=计算.html", visual=0)
        raw = export_csv(reversed(self.entries()), {"A": 35, "B": 35})
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        header, first, second, third = csv.reader(io.StringIO(raw.decode("utf-8-sig")))
        self.assertEqual(len(header), 15)
        self.assertEqual(first[:4], ["1", "作品.html", "演示渠道", "计数器-v1"])
        self.assertTrue(first[5].endswith("Z"))
        self.assertEqual(first[6:], ["35", "正确", "34", "错误", "15 / 12 / 8", "8", "9", "17", "正常"])
        self.assertEqual(second[1:4], ["'=计算.html", "'=1+1", '模型,"\n甲'])
        self.assertEqual(second[6:], ["035", "正确", "35分", "错误", "15 / 12 / 8", "", "0", "0", "正常"])
        self.assertEqual(third[6:], ["35", "正确", "35", "正确", "", "", "", "", "格式违规"])
        self.bench.save({"ground_truth": {"A": 35.1, "B": 34}})
        data = Bench(self.root).snapshot()
        changed = list(csv.reader(io.StringIO(export_csv(**data).decode("utf-8-sig"))))
        self.assertEqual(changed[1][6:10], ["35", "错误", "34", "正确"])
        self.assertEqual(changed[1][11:14], ["8", "9", "17"])


if __name__ == "__main__":
    unittest.main()
