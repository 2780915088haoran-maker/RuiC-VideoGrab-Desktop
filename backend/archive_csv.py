"""Keep archive text safe in spreadsheet apps and recover the original text."""
import re


VERSION_FIELD = '清单版本'
CSV_VERSION = '2'
GALLERY_COUNT_FIELD = '原图张数'


def _needs_text_mark(text):
    return text.startswith(('=', '+', '-', '@')) or bool(re.fullmatch(r'\d{16,}', text))


def encode_cell(value):
    text = str(value) if value is not None else ''
    if text.startswith("'") or _needs_text_mark(text):
        return "'" + text
    return text


def decode_cell(value, version, *, literal_quote=False):
    if not value or not value.startswith("'"):
        return value
    if version == CSV_VERSION or (not literal_quote and _needs_text_mark(value[1:])):
        return value[1:]
    return value
