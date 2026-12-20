"""Preserve shared artifact input and destination validation."""
import json
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
from artifact_inputs import InvalidArtifactInput, _destination, _unique_pairs

class ArtifactInputTests(unittest.TestCase):
    def test_relative_destination(self):
        self.assertEqual("build/artifacts", _destination("build/artifacts"))
        for value in ("", "/", "/build", "build/", "./build", "build/../test",
                      "build//test", "a:b", "a?b", "a#b", "a%20", "trail.", " a ", "a/COM1"):
            with self.subTest(value=value), self.assertRaises(InvalidArtifactInput):
                _destination(value)

    def test_duplicate_key_rejected(self):
        with self.assertRaises(InvalidArtifactInput):
            json.loads('{"url":"a","url":"b"}', object_pairs_hook=_unique_pairs)
