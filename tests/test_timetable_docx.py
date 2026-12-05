"""教务系统 .docx 课表解析。用代码现场生成 docx（不提交任何真实课表），覆盖导出文件里见过的各种单元格写法。"""
import io
import unittest
import zipfile
from xml.sax.saxutils import escape

from enroll.timetable import parse_cell, parse_docx

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _tc(cell) -> str:
    """cell 为文字或 (文字, {"vmerge": "restart"/"continue", "span": n})；文字里 \\n = <w:br/>，¶ = 新段落。"""
    text, opt = (cell, {}) if isinstance(cell, str) else cell
    pr = f'<w:gridSpan w:val="{opt["span"]}"/>' if opt.get("span") else ""
    if opt.get("vmerge") == "restart":
        pr += '<w:vMerge w:val="restart"/>'
    elif opt.get("vmerge") == "continue":
        pr += "<w:vMerge/>"
    paras = "".join("<w:p><w:r>" + "<w:br/>".join(f"<w:t>{escape(x)}</w:t>" for x in para.split("\n"))
                    + "</w:r></w:p>" for para in text.split("¶"))
    return f"<w:tc><w:tcPr>{pr}</w:tcPr>{paras}</w:tc>"


def build_docx(rows) -> bytes:
    body = "".join("<w:tr>" + "".join(_tc(c) for c in r) + "</w:tr>" for r in rows)
    xml = (f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{W_NS}"><w:body>'
           f"<w:tbl>{body}</w:tbl></w:body></w:document>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", xml)
    return buf.getvalue()


def R(text):
    return text, {"vmerge": "restart"}


C = ("", {"vmerge": "continue"})


def LC(label):   # 标签列的延续格：真实导出里会重复大节文字
    return label, {"vmerge": "continue"}


P1, P2, P3, P4, P5 = "一(8:00-9:30)", "二(9:50-12:10)", "三（13:30-15:00）", "四(15:20-17:40)", "五(18:30-21:35)"
SPAN2 = ("", {"span": 2})
SAMPLE_ROWS = [
    ["节次/星期", "星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"],
    # 课程名与周次无空格拼接；无教师姓名（<w:br/> 分行）
    [R(P1), "", R("形势与政策13-16周 陈一明 求313"), "", "", R("大学英语自主听力\n1-16周 自学中心二层"), "", ""],
    [LC(P1), "", C, "", "", C, "", ""],
    # 周一周二横向合并（gridSpan）；段落分隔；周末课照常解析；无法识别的单元格
    [R(P2), SPAN2, R("心理健康与自我成长¶4-16周 林墨 求305"), "", "", R("国家安全教育13-16周 周语桐 求313"), "待定"],
    [LC(P2), SPAN2, C, "", "", C, ""],
    # 全角括号；纵向合并跨到下一个大节；"求1014-16周" 教室号与下一段周次拼接
    [R(P3), R("数学分析（一）4-16周 郑轩 宁726"), "", "", R("大学物理1-3周 王五 求1014-16周 赵六 求101"), "", "", ""],
    [R(P4), C, "", "", "", R("“名师启航”新生研讨课9-16周 吴清风 求101"), "", ""],
    [LC(P4), C, "", "", "", C, "", ""],
    # 不连续周次；同格两位老师（周二换行分隔、周五直接拼接）；同格两门课（换行分隔）
    [R(P5), "", R("微观经济学\n12周 孙景行 宁219\n4-11周,13-16周 钱知远 宁219"),
     R("人工智能素养与实践4-12周,15-16周 冯思齐 求319"), R("课程甲\n1-8周 张三 求201\n课程乙\n9-16周 李四 求202"),
     R("微观经济学12周 孙景行 宁2194-11周,13-16周 钱知远 宁219"), "", ""],
    [LC(P5), "", C, C, C, C, "", ""],
]
SAMPLE_DOCX = build_docx(SAMPLE_ROWS)

EXPECTED = {   # (课程, 星期) -> (大节, 周次, 地点)
    ("数学分析（一）", 1): ([3, 4], "4-16", "宁726"),
    ("形势与政策", 2): ([1], "13-16", "求313"),
    ("微观经济学", 2): ([5], "4-16", "宁219"),
    ("心理健康与自我成长", 3): ([2], "4-16", "求305"),
    ("人工智能素养与实践", 3): ([5], "4-12,15-16", "求319"),
    ("大学物理", 4): ([3], "1-16", "求101"),
    ("课程甲", 4): ([5], "1-8", "求201"),
    ("课程乙", 4): ([5], "9-16", "求202"),
    ("大学英语自主听力", 5): ([1], "1-16", "自学中心二层"),
    ("“名师启航”新生研讨课", 5): ([4], "9-16", "求101"),
    ("微观经济学", 5): ([5], "4-16", "宁219"),
    ("国家安全教育", 6): ([2], "13-16", "求313"),
}


def _w(a, b):
    return set(range(a, b + 1))


class TestParseCell(unittest.TestCase):
    def test_room_number_glued_to_next_weeks(self):
        # 求101 + 4-16周，而不是 求10 + 14-16周
        self.assertEqual(parse_cell(["大学物理1-3周 王五 求1014-16周 赵六 求101"]),
                         [("大学物理", _w(1, 3), "求101"), ("大学物理", _w(4, 16), "求101")])
        self.assertEqual(parse_cell(["微观经济学12周 孙景行 宁2194-11周,13-16周 钱知远 宁219"]),
                         [("微观经济学", {12}, "宁219"), ("微观经济学", _w(4, 11) | _w(13, 16), "宁219")])
        self.assertEqual(parse_cell(["国家安全教育1-12周 甲 宁72613-16周 乙 宁726"])[1], ("国家安全教育", _w(13, 16), "宁726"))

    def test_name_glued_to_weeks(self):
        self.assertEqual(parse_cell(["形势与政策13-16周 陈一明 求313"]), [("形势与政策", _w(13, 16), "求313")])
        self.assertEqual(parse_cell(["Python程序设计24-16周 王五 求101"]), [("Python程序设计2", _w(4, 16), "求101")])

    def test_line_breaks_are_hard_separators(self):
        self.assertEqual(parse_cell(["数据结构", "13-16周", "陈一明 求313"]), [("数据结构", _w(13, 16), "求313")])
        self.assertEqual(parse_cell(["大学英语自主听力", "1-16周 自学中心二层"]), [("大学英语自主听力", _w(1, 16), "自学中心二层")])

    def test_unrecognized(self):
        for lines in (["待定"], ["13-16周 陈一明 求313"]):
            with self.assertRaises(ValueError):
                parse_cell(lines)


class TestParseDocx(unittest.TestCase):
    def test_sample_timetable(self):
        d = parse_docx(SAMPLE_DOCX)
        self.assertEqual(d["periods"], {1: "8:00-9:30", 2: "9:50-12:10", 3: "13:30-15:00",
                                        4: "15:20-17:40", 5: "18:30-21:35"})
        got = {(c["name"], c["weekday"]): (c["periods"], c["weeks"], c["place"]) for c in d["classes"]}
        self.assertEqual(got, EXPECTED)
        self.assertEqual(len(d["classes"]), len(EXPECTED))   # 延续行、重复单元格没有产生多余记录
        self.assertEqual(len(d["warnings"]), 1)
        self.assertIn("星期日 第2大节", d["warnings"][0])
        self.assertIn("待定", d["warnings"][0])

    def test_rejects_non_docx(self):
        with self.assertRaisesRegex(ValueError, "ZIP"):
            parse_docx(b"hello world")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("a.txt", "x")
        with self.assertRaisesRegex(ValueError, "document.xml"):
            parse_docx(buf.getvalue())
        with self.assertRaisesRegex(ValueError, "表头"):
            parse_docx(build_docx([["a", "b"], ["c", "d"]]))


if __name__ == "__main__":
    unittest.main()
