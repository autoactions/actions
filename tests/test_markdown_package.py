"""Synthetic Markdown package tests; never contact Feishu or expose user data."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

SCRIPTS = Path(__file__).resolve().parents[1] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
from markdown_package import PackageError, create_package


class MarkdownPackageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "assets").mkdir()
        (self.root / "assets" / "diagram.png").write_bytes(b"image fixture")
        (self.root / "unused.png").write_bytes(b"unused fixture")
        self.markdown = self.root / "source.md"
        self.markdown.write_bytes(b"# Synthetic course\n\n![diagram](assets/diagram.png)\n")
        self.output = self.root / "archive.zip"

    def tearDown(self):
        self.temp.cleanup()

    def test_archive_contains_one_markdown_metadata_and_referenced_image(self):
        result = create_package(self.markdown, "https://example.org/doc/1",
                                "合成课程", self.output)
        with zipfile.ZipFile(self.output) as archive:
            self.assertEqual(["document.md", "structure/meta.json", "assets/diagram.png"],
                             archive.namelist())
            self.assertEqual(self.markdown.read_bytes(), archive.read("document.md"))
            self.assertEqual({"sourceUrl": "https://example.org/doc/1", "title": "合成课程"},
                             json.loads(archive.read("structure/meta.json")))
            self.assertEqual(b"image fixture", archive.read("assets/diagram.png"))
            self.assertIsNone(archive.testzip())
        self.assertEqual(3, result["files"])

    def test_package_is_deterministic(self):
        second = self.root / "second.zip"
        create_package(self.markdown, "https://example.org/doc/1", "Synthetic course",
                       self.output)
        create_package(self.markdown, "https://example.org/doc/1", "Synthetic course",
                       second)
        self.assertEqual(self.output.read_bytes(), second.read_bytes())

    def test_crlf_input_has_same_canonical_archive_as_lf(self):
        second = self.root / "second.zip"
        create_package(self.markdown, "https://example.org/doc/1", "Title", self.output)
        self.markdown.write_bytes(self.markdown.read_bytes().replace(b"\n", b"\r\n"))
        create_package(self.markdown, "https://example.org/doc/1", "Title", second)
        self.assertEqual(self.output.read_bytes(), second.read_bytes())

    def test_missing_or_unsafe_image_fails_before_output(self):
        self.markdown.write_text("![missing](assets/missing.png)", encoding="utf-8")
        with self.assertRaisesRegex(PackageError, "IMAGE_REFERENCE_INVALID"):
            create_package(self.markdown, "https://example.org/doc/1", "Title", self.output)
        self.assertFalse(self.output.exists())
        self.markdown.write_text("![escape](../outside.png)", encoding="utf-8")
        with self.assertRaisesRegex(PackageError, "IMAGE_REFERENCE_INVALID"):
            create_package(self.markdown, "https://example.org/doc/1", "Title", self.output)

    def test_existing_package_is_not_overwritten(self):
        self.output.write_bytes(b"keep existing")
        with self.assertRaisesRegex(PackageError, "PACKAGE_EXISTS"):
            create_package(self.markdown, "https://example.org/doc/1", "Title", self.output)
        self.assertEqual(b"keep existing", self.output.read_bytes())


if __name__ == "__main__":
    unittest.main()
