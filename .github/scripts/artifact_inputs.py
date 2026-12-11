"""Shared syntax validation for artifact-producing Tasks."""
import ipaddress
import posixpath
import re
import unicodedata
from urllib.parse import unquote, urlsplit

HOST = re.compile(r'^[a-zA-Z0-9.-]{1,253}$')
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


def _public_hostname(hostname):
    if not hostname:
        raise InvalidArtifactInput('source_invalid')
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        if (not HOST.fullmatch(hostname) or '..' in hostname or
                hostname.startswith(('-', '.')) or hostname.endswith(('-', '.')) or
                '.' not in hostname or hostname.lower().endswith(
                    ('.local', '.localhost', '.internal', '.invalid', '.test',
                     '.onion', '.home.arpa'))):
            raise InvalidArtifactInput('source_invalid')
    else:
        if not ip.is_global:
            raise InvalidArtifactInput('source_invalid')


def _source(value):
    url = _safe_text(value, 2048, 'source_invalid')
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ('http', 'https'):
            raise InvalidArtifactInput('source_not_supported')
        if parsed.username or parsed.password or parsed.fragment or parsed.query:
            raise InvalidArtifactInput('source_invalid')
        if (not parsed.path.startswith('/') or unquote(parsed.path).lower().endswith('.torrent')
                or parsed.path.startswith('//')):
            raise InvalidArtifactInput('source_not_supported')
        _public_hostname(parsed.hostname)
        if parsed.port is not None and parsed.port not in (80, 443):
            raise InvalidArtifactInput('source_invalid')
    except (ValueError, UnicodeError) as error:
        if isinstance(error, InvalidArtifactInput):
            raise
        raise InvalidArtifactInput('source_invalid') from None
    return url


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
