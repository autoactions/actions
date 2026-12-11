"""Preserve shared artifact source and destination validation."""
import json
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
from artifact_inputs import InvalidArtifactInput, _source, _destination, _unique_pairs

class ArtifactInputTests(unittest.TestCase):
    def test_public_source(self):
        self.assertEqual("https://example.org/a", _source("https://example.org/a"))
        for url in ("magnet:?xt=urn:btih:"+"a"*40, "ftp://example.org/a",
                    "https://example.org/a.torrent", "https://example.org/a%2Etorrent",
                    "file:///etc/passwd", "http://127.0.0.1/a", "https://[::1]/a",
                    "http://169.254.169.254/latest", "https://10.2.3.4/a", "https://a.local/a",
                    "https://user:pass@example.org/a", "https://example.org/a?token=1",
                    "https://example.org/a#secret", "https://example.org:8080/a"):
            with self.subTest(url=url), self.assertRaises(InvalidArtifactInput):
                _source(url)

    def test_relative_destination(self):
        self.assertEqual("build/artifacts", _destination("build/artifacts"))
        for value in ("", "/", "/build", "build/", "./build", "build/../test",
                      "build//test", "a:b", "a?b", "a#b", "a%20", "trail.", " a ", "a/COM1"):
            with self.subTest(value=value), self.assertRaises(InvalidArtifactInput):
                _destination(value)

    def test_duplicate_key_rejected(self):
        with self.assertRaises(InvalidArtifactInput):
            json.loads('{"url":"a","url":"b"}', object_pairs_hook=_unique_pairs)
