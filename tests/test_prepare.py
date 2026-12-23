"""Evidence preparation: what is redacted, decoded, kept, counted and refused, and what the result claims about it.

Parsers run in this process on synthetic files; behaviour that depends on a KB runs through the public CLI on a
disposable one, like tests/test_engine.py. No test depends on this computer's code page.
"""

from __future__ import annotations

import collections
import json
import os
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_engine import KB, PACKAGE, temporary_parent  # noqa: E402

# The engine binds its KB folder on import. The parsers used here never touch it, so this one does not exist.
with patch.dict(os.environ, {"FIST_KB_ROOT": str(temporary_parent() / "no-such-kb" / "KnowledgeBase")}):
    from fist_kb._engine import prepare

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
MATH = "http://schemas.openxmlformats.org/officeDocument/2006/math"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
UUIDS = ("01890a5d-ac96-774b-bcce-b302099a8057", "00000000-0000-0000-0000-000000000000",
         "123E4567-E89B-12D3-C456-426614174000")


def alternatives(choice: str, fallback: str) -> str:
    return f"<mc:AlternateContent><mc:Choice>{choice}</mc:Choice><mc:Fallback>{fallback}</mc:Fallback></mc:AlternateContent>"


def control(content: str) -> str:
    return f'<w:sdt><w:sdtPr><w:alias w:val="Field"/></w:sdtPr><w:sdtContent>{content}</w:sdtContent></w:sdt>'


def table(*rows: str) -> str:
    return f"<w:tbl>{''.join(rows)}</w:tbl>"


def table_row(*cells: str) -> str:
    return "<w:tr>" + "".join(cell if cell.startswith("<w:sdt>") else f"<w:tc>{cell}</w:tc>" for cell in cells) + "</w:tr>"


def paragraph(text: str, style: str = "", extra: str = "") -> str:
    style = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{style}<w:r><w:t>{text}</w:t>{extra}</w:r></w:p>"


def docx(path: Path, body: str, **parts: str) -> Path:
    """A minimal DOCX; other parts by name, such as header1 or media (stored as given)."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", f'<w:document xmlns:w="{W}" xmlns:wp="{WP}" xmlns:m="{MATH}" xmlns:mc="{MC}">'
                                              f"<w:body>{body}</w:body></w:document>")
        for name, content in parts.items():
            archive.writestr("word/media/image1.png" if name == "media" else f"word/{name}.xml", content)
    return path


def ods(path: Path, rows: str, sheet: str = "Stock") -> Path:
    names = " ".join(f'xmlns:{key}="urn:oasis:names:tc:opendocument:xmlns:{key}:1.0"' for key in ("office", "table", "text"))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("content.xml", f'<office:document-content {names}><office:body><office:spreadsheet>'
                                        f'<table:table table:name="{sheet}">{rows}</table:table>'
                                        "</office:spreadsheet></office:body></office:document-content>")
    return path


def ods_row(*cells: str, repeat: object = 1, formula: str = "") -> str:
    formula = f' table:formula="{formula}"' if formula else ""
    return (f'<table:table-row table:number-rows-repeated="{repeat}">'
            + "".join(f"<table:table-cell{formula}><text:p>{cell}</text:p></table:table-cell>" for cell in cells)
            + "</table:table-row>")


class ParserTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="fist-kb-prepare-", dir=temporary_parent())
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def parse(self, path: Path, data: bytes | None = None) -> tuple[list[dict], dict, collections.Counter]:
        if data is not None:
            path.write_bytes(data)
        counts: collections.Counter[str] = collections.Counter()
        rows, coverage = prepare.parser_for(path)[1](path, counts)
        return rows, coverage, counts

    def redact(self, text: str) -> str:
        return prepare.redact_text(text, collections.Counter())


class RedactionTest(ParserTest):
    def test_labels_are_redacted_and_counted_once(self):
        body = (paragraph("Contact ana@example.org", "Heading1") + paragraph("Call her first.")
                + table(table_row(paragraph("Phone"))))
        rows, _, counts = self.parse(docx(self.folder / "note.docx", body))
        self.assertNotIn("ana@", json.dumps(rows))
        self.assertEqual([row.get("heading") or row["data"]["heading"] for row in rows], ["Contact [REDACTED_EMAIL]"] * 2)
        self.assertEqual(counts, {"email": 1})
        # The original name decides whether a column is sensitive: this one no longer looks so once it is redacted.
        header = "x_id_1@example.org"
        tables = [self.parse(self.folder / "stock.csv", f"{header};amount\n7;1\n8;2\n".encode()),
                  self.parse(ods(self.folder / "stock.ods", ods_row(header, "amount") + ods_row("7", "1") + ods_row("8", "2")))]
        for rows, _, counts in tables:
            data = rows[0]["data"]
            self.assertEqual(data["headers"], ["[REDACTED_EMAIL]", "amount"])
            self.assertEqual([column["name"] for column in data["columns"]], data["headers"])
            self.assertEqual([column["sensitive_name"] for column in data["columns"]], [True, False])
            self.assertNotIn("numeric_summary", data["columns"][0])
            self.assertEqual(counts, {"email": 1})

    def test_values_found_and_left_alone(self):
        secret = "[REDACTED_CREDENTIAL]"
        for text, expected in {
            "restart 10.0.0.12. now": "restart [REDACTED_IP]. now",
            "restart 10.0.0.12.": "restart [REDACTED_IP].",
            "db_password=hunter22": f"db_password={secret}",
            "AWS_SECRET_ACCESS_KEY=abcd/efgh": f"AWS_SECRET_ACCESS_KEY={secret}",
            "SECRET_KEY = 'abcdefgh'": f"SECRET_KEY = {secret}",
            "user_token: abcdefgh": f"user_token: {secret}",
            '{"password": "hunter22"}': f'{{"password": {secret}}}',
            "config['db_password'] = 'hunter22'": f"config['db_password'] = {secret}",
            **{f"run {value} ended": "run [REDACTED_UUID] ended" for value in UUIDS},
            f"user_{UUIDS[0]}.log": "user_[REDACTED_UUID].log",
            f"from {'x' * 80}@example.org to a.b+c@example.org": "from [REDACTED_EMAIL] to [REDACTED_EMAIL]",
            "from žarko.šimić@example.org": "from [REDACTED_EMAIL]",
            "from z\u030carko@example.org": "from [REDACTED_EMAIL]",  # the same letter as two characters
            f"from {'long.name' * 9}@example.org-b@example.org": "from [REDACTED_EMAIL]",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(self.redact(text), expected)
        for text in ("1.2.3.4.5", "10.0.0.12.example", "01890a5d-ac96-774-bcc-b302099a8057",
                     "The password must be changed; a token is required.", "He asked for the \"secret\", then left.",
                     "max_tokens: 100000", "tokenizer = whitespace", "[token]: see the glossary", "passwordless: enabled"):
            with self.subTest(text=text):
                self.assertEqual(self.redact(text), text)

    def test_hostile_text_takes_linear_time(self):
        size = 200_000
        started = time.perf_counter()
        for text in ("password " * (size // 9), "db_" * (size // 3) + "password", "password" + " " * size,
                     "password=" + " " * size, "\"password\"" + " " * size + "x", "password=\"" * (size // 10),
                     "%20" * 20_000,  # as in a long data URI, took quadratic time in the e-mail pattern
                     "a@" * (size // 2), "a@b" + ".a" * (size // 2), "ž." * (size // 2)):
            self.redact(text)
        self.assertLess(time.perf_counter() - started, 5)


class TextTest(ParserTest):
    CROATIAN = "Žuti šešir čeka đaka u ćošku, piši na ana@example.org "

    def text(self, data: bytes, page: str = "cp1250") -> tuple[str, dict]:
        with patch("locale.getencoding", return_value=page):
            rows, coverage, _ = self.parse(self.folder / "note.txt", data)
        return "\n".join(row["text"] for row in rows).strip(), coverage

    def test_single_byte_text_uses_this_computers_code_page_and_says_so(self):
        data = self.CROATIAN.encode("cp1250")
        self.assertEqual(len(data) % 2, 0, "an even length used to be read as UTF-16")
        expected = self.CROATIAN.replace("ana@example.org ", "[REDACTED_EMAIL]")
        text, coverage = self.text(data)
        self.assertEqual((text, coverage["encoding"]), (expected, "cp1250"))
        self.assertIn("assumed", coverage["encoding_basis"])
        self.assertNotIn("imperfect", json.dumps(coverage), "nothing was lost, so the result is not partial")
        for page in ("utf-8", "cp932"):  # not a single-byte cp125x page
            text, coverage = self.text("café ".encode("cp1252"), page)
            self.assertEqual((text, coverage["encoding"]), ("café", "cp1252"))
        text, coverage = self.text(b"50 \x83, \x9a", "cp1250")  # 0x83 is undefined in cp1250
        self.assertEqual((text, coverage["encoding"]), ("50 ƒ, š", "cp1252"))
        text, coverage = self.text(b"\xe8ekaj\x81 me", "cp1250")  # 0x81 is undefined in both
        self.assertEqual((text, coverage["encoding"]), ("čekaj\ufffd me", "cp1250"))
        self.assertIn("imperfect, undefined bytes replaced: 1", coverage["encoding_basis"])

    def test_unicode_text_is_recognized_not_assumed(self):
        expected = self.CROATIAN.replace("ana@example.org ", "[REDACTED_EMAIL]")
        for data, encoding in ((self.CROATIAN.encode("utf-8"), "utf-8-sig"), (self.CROATIAN.encode("utf-8-sig"), "utf-8-sig"),
                               (self.CROATIAN.encode("utf-16"), "utf-16"), (self.CROATIAN.encode("utf-16-le"), "utf-16-le"),
                               (self.CROATIAN.encode("utf-16-be"), "utf-16-be")):
            text, coverage = self.text(data)
            self.assertEqual((text, coverage["encoding"]), (expected, encoding))
            self.assertNotIn("encoding_basis", coverage)
        with self.assertRaisesRegex(prepare.PrepareError, "UTF-16 text is damaged"):
            self.text(self.CROATIAN.encode("utf-16") + b"\n")
        text, coverage = self.text("ždral \ufffd".encode("utf-8-sig") + b"\xff")
        self.assertEqual((text, coverage["encoding"]), ("ždral \ufffd\ufffd", "utf-8-sig"))
        self.assertEqual(coverage["encoding_basis"], "byte-order mark; imperfect, invalid bytes replaced: 1")

    def test_text_in_any_script_is_recognized_or_refused(self):
        for line in ("Пишите на ana@example.org, спасибо.", "ПРИВЕТ", "Γράψτε στο ana@example.org.",
                     "请写信至 ana@example.org，谢谢。会议于三月五日在北京举行。", "メールは ana@example.org まで。会議は三月五日です。",
                     "회의는 삼월 오일에 서울에서 열렸습니다. ana@example.org"):
            expected = line.replace("ana@example.org", "[REDACTED_EMAIL]")
            for encoding in ("utf-16-le", "utf-16-be"):
                text, coverage = self.text(line.encode(encoding))
                self.assertEqual((text, coverage["encoding"]), (expected, encoding))
            text, coverage = self.text(line.encode("utf-32"))
            self.assertEqual((text, coverage["encoding"]), (expected, "utf-32"))
        # Most characters must be of the alphabet; line ends and separators at every second byte prove nothing.
        text, coverage = self.text("abcde≤≤≤≤".encode("utf-16-le"))
        self.assertEqual((text, coverage["encoding"]), ("abcde≤≤≤≤", "utf-16-le"))
        for data in (b"1\n2\n3\n4\n", b"a\tb\tc\td\t", "8=FIX\x019=ž\x01".encode("cp1250")):
            self.assertNotIn("utf-16", self.text(data)[1]["encoding"])
        for data in ("abcd≤≤≤≤".encode("utf-16-le"), "ana@example.org".encode("utf-32-le"), b"A=1\0B=2\0", b"abc\0def\0",
                     b"log line\n" + "ana@example.org\n".encode("utf-16-le")):
            with self.subTest(data=data[:12]), self.assertRaisesRegex(prepare.PrepareError, "contains zero bytes"):
                self.text(data)

    def test_blank_and_padded_text_leaves_no_blank_chunks(self):
        for fill in ("\0", " "):
            rows, coverage, _ = self.parse(self.folder / "log.txt", ("first line\n" + fill * 1_000_000 + "last").encode())
            self.assertLessEqual(len(rows), 3)
            self.assertTrue(all(row["text"].strip() for row in rows))
            self.assertEqual(coverage.get("unread"), "zero characters (padding) not read: 1000000" if fill == "\0" else None)

    def test_code_and_text_keep_their_layout(self):
        code = "def total(rows):\n    if rows:\n\treturn  sum(rows)   # two  spaces\n\n" + \
            "".join(f"        value_{n} = {{'a':  {n}}}\n" for n in range(120)) + \
            "    long = '" + "x" * 5000 + "'\n    words = '" + "ab  cd " * 700 + "'\n    bell = '\x07'"
        expected = code.replace("\x07", " ")
        for name in ("sample.py", "sample.yaml", "sample.md"):
            with self.subTest(name=name):
                rows, _, _ = self.parse(self.folder / name, code.encode())
                blocks: dict[str, str] = {}
                for row in rows:
                    if "text" in row:
                        self.assertLessEqual(len(row["text"]), prepare.HARD_CHARS)
                        lines = row["locator"].split("/")[0]
                        blocks[lines] = blocks.get(lines, "") + row["text"]
                self.assertEqual("\n".join(blocks.values()), expected)
        rows, _, _ = self.parse(self.folder / "lines.txt", ("indented  line\n" * 60 + "    " + "y" * 1000).encode())
        self.assertTrue(rows[0]["text"].endswith("line\n"), "a chunk ends after a line where possible")


class ArchiveTest(ParserTest):
    def test_repeated_ods_rows_weigh_as_if_written_out(self):
        def summary(name: str, repeated: bool) -> tuple[dict, dict, collections.Counter]:
            rows = ""
            for cells, count, formula in ((("10", "note"), 3, ""), (("2.5", "ana@example.org"), 4, "of:=1"), (("", "x"), 5, "")):
                rows += ods_row(*cells, repeat=count, formula=formula) if repeated \
                    else ods_row(*cells, formula=formula) * count
            result, coverage, counts = self.parse(ods(self.folder / name, rows))
            return result[0]["data"], coverage["logical_rows"], counts

        repeated = summary("repeated.ods", True)
        self.assertEqual(repeated, summary("written.ods", False))
        data = repeated[0]
        self.assertEqual(data["headers"], ["10", "note"], "the first of the repeated header rows")
        self.assertEqual((data["material_data_rows"], data["formula_cell_count"]), (11, 8))
        amount = data["columns"][0]
        self.assertEqual((amount["nonempty"], amount["missing"], amount["numeric_count"]), (6, 5, 6))
        self.assertEqual(amount["numeric_summary"], {"min": 2.5, "max": 10.0, "sum": 30.0, "mean": 5.0})
        self.assertEqual(repeated[2], {"email": 4})
        # Weighed, never expanded: ten million equal rows are as quick as one.
        rows, _, _ = self.parse(ods(self.folder / "many.ods", ods_row("n") + ods_row("2", repeat=10_000_000)))
        self.assertEqual(rows[0]["data"]["columns"][0]["numeric_summary"]["sum"], 20_000_000)

    def test_ods_rows_inside_groups_are_read_in_order(self):
        def group(name: str, rows: str) -> str:
            return f"<table:{name}>{rows}</table:{name}>"

        rows = [ods_row("name", "amount"), ods_row("a", "1"), ods_row("b", "2", repeat=2), ods_row("", "3")]
        nested = "x</text:p><table:table><table:table-row><table:table-cell><text:p>inner</text:p></table:table-cell>" \
                 "</table:table-row></table:table><text:p>"
        grouped = group("table-header-rows", rows[0]) + group("table-rows", rows[1]) + \
            group("table-row-group", group("table-row-group", rows[2]) + rows[3])
        expected, _, _ = self.parse(ods(self.folder / "plain.ods", "".join(rows)))
        self.assertEqual(self.parse(ods(self.folder / "grouped.ods", grouped))[0], expected)
        self.assertEqual((expected[0]["data"]["headers"], expected[0]["data"]["material_data_rows"]), (["name", "amount"], 4))
        rows, _, _ = self.parse(ods(self.folder / "nested.ods", ods_row("name") + group("table-row-group", ods_row(nested))))
        self.assertEqual((rows[0]["data"]["headers"], rows[0]["data"]["material_data_rows"]), (["name"], 1))

    def test_ods_statistics_use_stored_numbers_not_their_display(self):
        comment = "<office:annotation><text:p>checked 99</text:p></office:annotation>"
        digits = "1234567890" * 4

        def cell(text: str, kind: str = "", stored: str = "", inner: str = "") -> str:
            kind = f' office:value-type="{kind}"' if kind else ""
            stored = f' office:value="{stored}"' if stored else ""
            text = f"<text:p>{text}</text:p>" if text else ""
            return f"<table:table-cell{kind}{stored}>{inner}{text}</table:table-cell>"

        amounts = [cell("1.234", "float", "1234"), cell("3,5", "float", "3.5"), cell("12,50 €", "currency", "12.5"),
                   cell("45 %", "percentage", "0.45"), cell("2", "float", "2", comment), cell("", "float", "1"),
                   cell("7", "float"), cell("8", "float", "NaN")]  # the last two have no usable stored value
        others = [cell("2024", "date"), cell("12", "time"), cell("1", "boolean"), cell("5", "string"), cell("", inner=comment)]
        others += [cell("x")] * (len(amounts) - len(others))
        ids = [cell("1,23E+39", "float", digits)] + [cell("7", "float", "7")] * (len(amounts) - 1)
        rows = ods_row("amount", "other", "user_id") + "".join(
            f"<table:table-row>{''.join(cells)}</table:table-row>" for cells in zip(amounts, others, ids))
        rows, coverage, counts = self.parse(ods(self.folder / "numbers.ods", rows))
        amount, other, user = rows[0]["data"]["columns"]
        self.assertEqual((amount["nonempty"], amount["numeric_count"]), (8, 8))
        self.assertEqual({key: round(value, 9) for key, value in amount["numeric_summary"].items()},
                         {"min": 0.45, "max": 1234, "sum": 1268.45, "mean": 158.55625})
        self.assertEqual((other["nonempty"], other["missing"], other["numeric_count"]), (7, 1, 1))
        self.assertEqual(other["numeric_summary"]["sum"], 5, "only the text cell, as before")
        self.assertEqual((user["sensitive_name"], "numeric_summary" in user), (True, False))
        self.assertEqual(counts, {"long_value": 1}, "a stored value is checked even when its display is rounded")
        self.assertEqual(coverage["unread"], "comments not read: 2")
        rows = "".join(f"<table:table-row>{item}</table:table-row>" for item in (
            cell("amount"), cell("#DIV/0!", "float", "0"), cell("Err:502", "float", "0"), cell("#N/A", "float", "0"),
            cell("No:512", "float", "512"), cell("1e308", "float", "1e308"), cell("1e308", "float", "1e308")))
        summary = self.parse(ods(self.folder / "errors.ods", rows))[0][0]["data"]["columns"][0]
        self.assertEqual((summary["nonempty"], summary["numeric_count"]), (6, 3))
        self.assertEqual(summary["numeric_summary"], {"min": 512, "max": 1e308}, "no sum or mean beyond the largest number")

    def test_ods_limits_labels_and_comments(self):
        wide = ods_row(*["x"] * 8_000) + ods_row("1") * 12_000
        started = time.perf_counter()
        rows, _, _ = self.parse(ods(self.folder / "wide.ods", wide))
        self.assertLess(time.perf_counter() - started, 5)
        self.assertEqual([rows[0]["data"]["columns"][index]["missing"] for index in (0, 1)], [0, 12_000])
        commented = "for<office:annotation><text:p>hidden</text:p></office:annotation> sale"
        rows, _, counts = self.parse(ods(self.folder / "names.ods", ods_row(commented), sheet="ana@example.org"))
        self.assertEqual((rows[0]["data"]["headers"], rows[0]["data"]["sheet"]), (["for sale"], "[REDACTED_EMAIL]"))
        self.assertEqual(counts, {"email": 1})
        with patch.object(prepare, "MAX_ODS_MATERIAL_CELLS", 6):
            self.parse(ods(self.folder / "fits.ods", ods_row("a", "b") * 3))
            with self.assertRaisesRegex(prepare.PrepareError, "cell limit exceeded"):
                self.parse(ods(self.folder / "large.ods", ods_row("a", "b") * 3 + ods_row("c")))

    def test_document_type_declarations_are_refused_by_the_parser(self):
        doctype = '<!DOCTYPE a [<!ENTITY e "expanded">]>'
        for payload in (f"<!--{'x' * 5000}-->{doctype}<a>&e;</a>".encode(), f"{doctype}<a>&e;</a>".encode("utf-16"),
                        f"<?xml version='1.0'?>{doctype}<a>&e;</a>".encode(), b"<!DOCTYPE a SYSTEM 'x.dtd'><a/>"):
            with self.subTest(payload=payload[:20]), self.assertRaisesRegex(prepare.PrepareError, "DTD"):
                prepare.parse_xml(payload, "part.xml")
        element = prepare.parse_xml(b"<!-- <!DOCTYPE a> --><a><![CDATA[<!DOCTYPE a [<!ENTITY e 'x'>]>]]></a>", "part.xml")
        self.assertEqual(element.text, "<!DOCTYPE a [<!ENTITY e 'x'>]>")
        for payload in (b"", b"<!-- open", b"<a><b></a>", b"<?xml version='1.0' encoding='utf-7'?><a/>"):
            with self.assertRaisesRegex(prepare.PrepareError, "malformed XML"):
                prepare.parse_xml(payload, "part.xml")

    def test_docx_text_is_read_wherever_word_wraps_it(self):
        moved = "<w:moveFrom><w:r><w:t>old place</w:t></w:r></w:moveFrom><w:del><w:r><w:delText>gone</w:delText></w:r></w:del>"
        box = "<w:{0}><w:txbxContent>" + paragraph("Boxed") + "</w:txbxContent></w:{0}>"
        emoji = alternatives("<w:moveFrom><w:r><w:t>moved away</w:t></w:r></w:moveFrom>", "<w:t>:)</w:t>")
        body = (paragraph("First") + control(paragraph("Title", "Heading1") + control(paragraph("Nested control")))
                + f"<w:customXml>{paragraph('Custom XML')}</w:customXml><w:ins>{paragraph('Inserted')}</w:ins>"
                + f"<w:p>{moved}<w:moveTo><w:r><w:t>New</w:t><w:noBreakHyphen/><w:t>place</w:t></w:r></w:moveTo></w:p>"
                + alternatives(paragraph("Newer version"), paragraph("Older version"))
                + f"<w:unknown>{paragraph('Unknown wrapper')}</w:unknown>"
                + table(control(table_row(paragraph("Row control"), control(f"<w:tc>{paragraph('Cell control')}</w:tc>"))),
                        table_row(paragraph("Deleted row")).replace("<w:tr>", "<w:tr><w:trPr><w:del/></w:trPr>"),
                        table_row(paragraph("Total") + paragraph("100"), table(table_row(paragraph("Inner table")))))
                + f"<w:p><w:r>{alternatives(box.format('drawing'), box.format('pict'))}</w:r><w:r><w:t>Beside</w:t>{emoji}</w:r></w:p>")
        header = f'<w:hdr xmlns:w="{W}">{paragraph("Header", extra=box.format("pict"))}</w:hdr>'
        rows, coverage, _ = self.parse(docx(self.folder / "wrapped.docx", body, header1=header))
        found = [(row["locator"], row["text"].split("\n") if "text" in row else row["data"]["cells"]) for row in rows]
        self.assertEqual(found, [
            ("paragraph:1-1/chunk:1", ["First"]),
            ("paragraph:2-8/chunk:1", ["Title", "Nested control", "Custom XML", "Inserted", "New-place", "Newer version",
                                       "Unknown wrapper"]),
            ("table:1/row:1", ["Row control", "Cell control"]),
            ("table:1/row:2", ["Total\n100", "Inner table"]),
            ("paragraph:9-9/chunk:1", ["Boxed", "Beside:)"]),
            ("word/header1.xml:1-1/chunk:1", ["Header", "Boxed"]),
        ])
        self.assertEqual((coverage["body_paragraphs"], coverage["body_tables"]), (9, 1))

    def test_docx_symbols_and_form_fields_are_read_or_counted(self):
        def symbol(font: str, code: str) -> str:
            return f'<w:sym w:font="{font}" w:char="{code}"/>'

        def field(content: str) -> str:
            return f'<w:fldChar w:fldCharType="begin"><w:ffData>{content}</w:ffData></w:fldChar>'

        choices = "".join(f'<w:listEntry w:val="{name}"/>' for name in ("Red", "Blue"))
        cells = table(table_row(paragraph("Kept"), paragraph("Deleted cell"))).replace(
            "<w:tc><w:p><w:r><w:t>Deleted", "<w:tc><w:tcPr><w:cellDel/></w:tcPr><w:p><w:r><w:t>Deleted")
        body = (paragraph("a", extra=symbol("Symbol", "F0A3") + symbol("Symbol", "F062") + symbol("Segoe UI Symbol", "2611"))
                + paragraph("done", extra=symbol("Wingdings", "F0FE") + symbol("Wingdings", "F0A8"))
                + paragraph("colour", extra="<w:ptab/>" + field(f'<w:ddList><w:result w:val="1"/>{choices}</w:ddList>'))
                + paragraph("default", extra="<w:ptab/>" + field(f"<w:ddList>{choices}</w:ddList>"))
                + paragraph("boxes", extra=field("<w:checkBox><w:checked/></w:checkBox>")
                            + field('<w:checkBox><w:default w:val="1"/><w:checked w:val="0"/></w:checkBox>')) + cells)
        rows, coverage, _ = self.parse(docx(self.folder / "form.docx", body))
        self.assertEqual(rows[0]["text"].split("\n"), ["a≤β☑", "done☑☐", "colour Blue", "default Red", "boxes☑☐"])
        self.assertEqual(rows[1]["data"]["cells"], ["Kept"])
        self.assertNotIn("unread", coverage)
        body = paragraph("a", extra=symbol("Webdings", "F061") + symbol("Wingdings", "F021") + symbol("Symbol", "2264")
                         + field(f'<w:ddList><w:result w:val="-1"/>{choices}</w:ddList>'))
        rows, coverage, _ = self.parse(docx(self.folder / "unknown.docx", body))
        self.assertEqual((rows[0]["text"], coverage["unread"]), ("a\ufffd\ufffd≤", "symbols or form fields not read: 3"))

    def test_long_headings_are_not_repeated_in_full(self):
        heading = "word " * 20_000
        rows, _, _ = self.parse(docx(self.folder / "long.docx", paragraph(heading, "Heading1") + table("<w:tr/>" * 500)))
        self.assertLess(len(json.dumps(rows)), 400_000)
        self.assertEqual("".join(row["text"] for row in rows if "text" in row).replace(" ", ""), heading.replace(" ", ""))
        rows, _, _ = self.parse(self.folder / "long.html", f"<h1>{heading}</h1>{'<p>x</p>' * 500}".encode())
        self.assertLess(len(json.dumps(rows)), 400_000)

    def test_docx_in_strict_format_reads_the_same(self):
        picture = '<w:drawing><wp:docPr name="Chart" descr="Sales of ana@example.org"/></w:drawing>'
        normal = docx(self.folder / "normal.docx", paragraph("Title", "Heading1") + control(paragraph("Text", extra=picture))
                      + table(table_row(paragraph("Cell", extra=picture + "<w:tab/>"))))
        strict = self.folder / "strict.docx"
        with zipfile.ZipFile(normal) as source, zipfile.ZipFile(strict, "w") as target:
            xml = source.read("word/document.xml").decode()
            for old, new in {W: "wordprocessingml/main", WP: "drawingml/wordprocessingDrawing", MATH: "officeDocument/math"}.items():
                xml = xml.replace(old, "http://purl.oclc.org/ooxml/" + new)
            target.writestr("word/document.xml", xml)
            target.writestr("word/header1.xml", f'<w:hdr xmlns:w="{W}" xmlns:wp="{WP}">{paragraph("Logo", extra=picture)}</w:hdr>')
        with zipfile.ZipFile(normal, "a") as archive, zipfile.ZipFile(strict) as other:
            archive.writestr("word/header1.xml", other.read("word/header1.xml"))
        (expected, coverage, _), (rows, strict_coverage, _) = self.parse(normal), self.parse(strict)
        self.assertEqual(rows, expected)
        self.assertEqual({**strict_coverage, "archive": 0}, {**coverage, "archive": 0})
        visuals = [row for row in rows if row["type"] == "visual_reference"]
        self.assertEqual([row["locator"] for row in visuals],
                         ["paragraph:2/visual:1", "table:1/row:1/visual:1", "word/header1.xml/visual:1"])
        self.assertEqual({row["data"]["alternative_text"] for row in visuals}, {"Sales of [REDACTED_EMAIL]"})

    def test_docx_pictures_and_other_unread_content_are_counted(self):
        drawing = "<w:drawing/>"
        body = (paragraph("One", extra=alternatives(drawing, "<w:pict/>")) + paragraph("Two", extra="<w:object/>")
                + table(table_row(paragraph("Three", extra=drawing))) + "<w:altChunk/>"
                + paragraph("Four", extra="<m:oMath><m:r><m:t>x=2</m:t></m:r></m:oMath>"))
        header = f'<w:hdr xmlns:w="{W}">{paragraph("Logo", extra="<w:pict/>")}</w:hdr>'
        comments = f'<w:comments xmlns:w="{W}"><w:comment>{paragraph("Is this right?")}</w:comment></w:comments>'
        _, coverage, _ = self.parse(docx(self.folder / "pictures.docx", body, header1=header, media="png", comments=comments))
        self.assertIn("not rendered or inspected: 4;", coverage["visuals"])
        self.assertEqual(coverage["unread"],
                         "imported or linked documents not read: 1; equations not read: 1; comments not read: 1")
        _, coverage, _ = self.parse(docx(self.folder / "bullet.docx", paragraph("Text"), media="png"))
        self.assertIn("not rendered or inspected: 1;", coverage["visuals"])
        self.assertNotIn("unread", coverage)
        path = docx(self.folder / "embedded.docx", paragraph("Text"), media="png")
        with zipfile.ZipFile(path, "a") as archive:
            archive.writestr("word/embeddings/sheet.xlsx", "xlsx")
        self.assertIn("not rendered or inspected: 2;", self.parse(path)[1]["visuals"])


class HtmlTest(ParserTest):
    def read(self, html: str) -> tuple[list[str], str | None]:
        rows, coverage, _ = self.parse(self.folder / "page.html", html.encode())
        return [row["text"] for row in rows if "text" in row], coverage.get("unread")

    def test_omitted_end_tags_hide_nothing_silently(self):
        for html, texts in {
            "<html><head><title>T</title><body><p>Body</body></html>": ["Body"],
            "<head><meta charset=utf-8><p>Body": ["Body"],
            "<head>Text": ["Text"],
            "<p hidden>secret<p>shown<div>more</div>": ["shown", "more"],
            "<p>a<div>b</div>c</p>d": ["a", "b", "c", "d"],
            "<p hidden>x<table><tr><td>in table</table><p>after": ["in table", "after"],
            "<div hidden><li>secret</div>shown": ["shown"],
            "<p hidden>x<button><div>secret</div></button>secret</p>shown": ["shown"],
        }.items():
            with self.subTest(html=html):
                self.assertEqual(self.read(html), (texts, None))
        for html, texts in {"<ul><li hidden>secret<li>lost</ul><p>after": ["after"], "<p>a</p><script>x<p>lost": ["a"]}.items():
            with self.subTest(html=html):
                self.assertEqual(self.read(html), (texts, "text after hidden elements without an end tag not read: 1"))

    def test_hostile_html_takes_linear_time(self):
        started = time.perf_counter()
        for html in ("<b>" * 20_000 + "</i>" * 20_000, "<b>" * 20_000 + "x<p>y</p>" * 20_000, "<p>" + "word " * 1_600_000):
            self.read(html)
        self.assertLess(time.perf_counter() - started, 15)


class PreparationResultTest(unittest.TestCase):
    """What a preparation reports, through the public CLI on a disposable KB."""

    # Prepare as an older version did: its number, and the level it gave every DOCX.
    OLDER = ("import json, sys\nfrom fist_kb._engine import prepare\nprepare.PREPARER_VERSION = 3\n"
             "prepare.effective_preparation_level = lambda *_: 'complete_relevant_extraction'\n"
             "print(json.dumps(prepare.prepare(sys.argv[1:], 'test')))")

    def register(self, kb: KB, *paths: Path) -> None:
        result = kb.write({"changes": [{"source": {"locator": {"type": "file", "path": str(path)}}} for path in paths]})
        self.assertEqual(result["outcome"], "committed", result)

    def prepare(self, kb: KB, *args: str) -> dict:
        return kb.cli("prepare", "prepare", *args, "--actor", "test", "--compact")

    def preparation(self, kb: KB, number: int) -> dict:
        return json.loads((kb.kb / "sources.json").read_text(encoding="utf-8"))["sources"][number - 1]["preparation"]

    def test_docx_is_complete_only_when_everything_was_read(self):
        kb = KB(self)
        self.register(kb, docx(kb.root / "plain.docx", paragraph("Only words.")),
                      docx(kb.root / "pictures.docx", paragraph("See the picture.", extra="<w:drawing/>")),
                      docx(kb.root / "textless.docx", paragraph("") + table(table_row(paragraph("")))))
        self.assertEqual(self.prepare(kb, "SRC-0001", "SRC-0002", "SRC-0003")["outcome"], "committed")
        plain, pictures, textless = (self.preparation(kb, number) for number in (1, 2, 3))
        self.assertEqual((plain["status"], plain["level"]), ("prepared", "complete_relevant_extraction"))
        self.assertEqual(plain["coverage"]["visuals"], "inventory and embedded alternative text only; no rendering or OCR")
        self.assertNotIn("unread", plain["coverage"])
        self.assertEqual((pictures["status"], pictures["level"]), ("partial", "searchable_text"))
        self.assertEqual((textless["status"], textless["level"]), ("partial", "searchable_text"))
        self.assertIn("no text was found in the document body", textless["coverage"]["unread"])

    def test_a_file_without_text_is_not_called_read(self):
        kb = KB(self)
        files = {"app.html": "<html><body><div id='app'></div><script>draw()</script></body></html>",
                 "zeros.txt": "\0" * 9, "empty.txt": "", "blank.html": "\ufeff \r\n"}
        for name, text in files.items():
            (kb.root / name).write_bytes(text.encode())
        self.register(kb, *(kb.root / name for name in files))
        self.assertEqual(self.prepare(kb, *(f"SRC-000{number}" for number in range(1, 5)))["outcome"], "committed")
        for number in (1, 2):
            prep = self.preparation(kb, number)
            self.assertEqual(prep["status"], "partial")
            self.assertIn("no text was found in the document body", prep["coverage"]["unread"])
        for number in (3, 4):  # nothing was missed, and the coverage says that there is nothing
            prep = self.preparation(kb, number)
            self.assertEqual((prep["status"], prep["coverage"]["content"]), ("prepared", "none; the file is empty"))

    def test_viewer_shows_a_partial_preparation_as_prepared_but_incomplete(self):
        # The page's behaviour needs a browser; this keeps its texts, colours and filter in step with the statuses.
        page = (PACKAGE / "_engine" / "kb-viewer.html").read_text(encoding="utf-8")
        texts = page.partition("const PREP_HELP = {")[2].partition("};")[0]
        for status in ("prepared", "partial"):
            self.assertIn(f"\n  {status}: ", texts)
            self.assertIn(f"\n.badge.{status} ", page)
        self.assertIn('["partial", "Prepared, incomplete", ', page)

    def test_older_preparations_are_reported_until_upgraded(self):
        kb = KB(self)
        self.register(kb, docx(kb.root / "plain.docx", paragraph("Only words.")),
                      docx(kb.root / "pictures.docx", paragraph("See the picture.", extra="<w:drawing/>")))
        self.assertEqual(self.prepare(kb, "SRC-0001")["outcome"], "committed")
        self.assertEqual(kb.engine_script(self.OLDER, "SRC-0002")["outcome"], "committed")
        kept = self.prepare(kb, "SRC-0001", "SRC-0002")
        self.assertEqual((kept["status"], kept["already_prepared"]), ("NO-OP", ["SRC-0001", "SRC-0002"]))
        self.assertEqual(kept["prepared_by_older_version"], ["SRC-0002"])
        self.assertIn("--upgrade", kept["hint"])
        deep = kb.cli("admin", "validate", "--deep")
        self.assertEqual((deep["ok"], deep["sources"]["prepared_by_older_version"]), (True, ["SRC-0002"]))

        self.assertEqual(self.prepare(kb, "SRC-0002", "--upgrade")["outcome"], "committed")
        prep = self.preparation(kb, 2)
        self.assertEqual((prep["status"], prep["level"], prep["version"]), ("partial", "searchable_text", 2))
        self.assertNotIn("prepared_by_older_version", self.prepare(kb, "SRC-0001", "SRC-0002"))
        self.assertEqual(kb.cli("admin", "validate", "--deep")["sources"]["prepared_by_older_version"], [])

    def test_missing_original_is_a_warning(self):
        kb = KB(self)
        note = kb.root / "note.txt"
        note.write_text("A note.\n", encoding="utf-8")
        self.register(kb, note)
        self.assertEqual(kb.cli("admin", "validate", "--deep")["warnings"], [])
        note.unlink()
        deep = kb.cli("admin", "validate", "--deep")
        self.assertEqual((deep["ok"], deep["sources"]["unavailable"], deep["warning_count"]), (True, ["SRC-0001"], 1))
        self.assertIn("SRC-0001", deep["warnings"][0])

    def test_damaged_input_gives_one_clear_result(self):
        kb = KB(self)
        damaged = docx(kb.root / "damaged.docx", paragraph("Words " * 50))
        data = bytearray(damaged.read_bytes())
        data[60:80] = bytes(20)  # inside the compressed document part
        damaged.write_bytes(data)
        unsupported = docx(kb.root / "unsupported.docx", paragraph("Words"))
        data = bytearray(unsupported.read_bytes())
        for signature, offset in ((b"PK\x03\x04", 8), (b"PK\x01\x02", 10)):
            data[data.index(signature) + offset] = 97  # a compression method no Python supports
        unsupported.write_bytes(data)
        repeated = ods(kb.root / "repeated.ods", ods_row("a") + ods_row("1", repeat="many"))
        self.register(kb, damaged, unsupported, repeated)
        before = kb.state_bytes()
        for source_id, words in {"SRC-0001": "word/document.xml", "SRC-0002": "unsupported compression",
                                 "SRC-0003": "not a whole number"}.items():
            result = self.prepare(kb, source_id)
            self.assertEqual((result["outcome"], result["error"]["code"]), ("not_written", "prepare_failed"), result)
            self.assertIn(source_id, result["error"]["message"])
            self.assertIn(words, result["error"]["message"])
        self.assertEqual(kb.state_bytes(), before)

    def test_unforeseen_errors_still_give_one_honest_result(self):
        kb = KB(self)
        note = kb.root / "note.txt"
        note.write_text("A note.\n", encoding="utf-8")
        self.register(kb, note)
        script = ("import sys\nfrom fist_kb._engine import prepare\ntarget, step = sys.argv.pop(1), None\n"
                  "def fail(*args):\n    if target != '_fault' or args == ('after:core',): raise KeyError('surprise')\n"
                  "setattr(prepare if hasattr(prepare, target) else prepare.store, target, fail)\n"
                  "assert prepare.main() == 1")
        for target, args in {"inspect_path": ["inspect", str(note)], "verify_one": ["verify", "SRC-0001"],
                             "make_prepared": ["prepare", "SRC-0001", "--actor", "test"],
                             "_fault": ["prepare", "SRC-0001", "--actor", "test"]}.items():
            result = kb.engine_script(script, target, *args)
            self.assertEqual((result["ok"], result["error"]["code"]), (False, "prepare_failed"))
            self.assertIn("KeyError", result["error"]["message"])
            # The last one fails after core.json was replaced: only then has something been written.
            self.assertEqual(result.get("outcome"),
                             {"make_prepared": "not_written", "_fault": "committed_unverified"}.get(target))


if __name__ == "__main__":
    unittest.main(verbosity=2)
