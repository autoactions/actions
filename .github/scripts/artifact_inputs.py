"""Shared syntax validation for artifact-producing Tasks."""
import posixpath
import re
import unicodedata

REMOTE = re.compile(r'^[A-Za-z][A-Za-z0-9_-]{0,63}$')
WINDOWS_RESERVED = re.compile(r'^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$', re.I)


class InvalidArtifactInput(ValueError):
    """Safe constant codes only; never include caller-controlled strings."""


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidArtifactInput('duplicate_json_key')
        result[key] = value
    return result


def _safe_text(value, maximum, code):
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise InvalidArtifactInput(code)
    if (any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF
            for c in value) or unicodedata.normalize('NFC', value) != value):
        raise InvalidArtifactInput(code)
    return value


def _destination(value):
    dest = _safe_text(value, 1024, 'destination_invalid')
    if (dest.startswith('/') or dest.endswith('/') or '\\' in dest or
            any(c in dest for c in ':%?#') or posixpath.normpath(dest) != dest or
            unicodedata.normalize('NFKC', dest) != dest):
        raise InvalidArtifactInput('destination_invalid')
    parts = dest.split('/')
    if any((not part or part in ('.', '..') or part != part.strip() or
            part.endswith('.') or WINDOWS_RESERVED.fullmatch(part)) for part in parts):
        raise InvalidArtifactInput('destination_invalid')
    return dest
