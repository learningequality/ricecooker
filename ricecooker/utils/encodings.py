import base64
import codecs
import re
import unicodedata
import xml.etree.ElementTree as ET
from xml.parsers.expat import errors as expat_errors

import chardet
from chardet import EncodingEra
from le_utils.constants import file_formats

BASE64_REGEX_STR = r"data:image\/([A-Za-z]*);base64,((?:[A-Za-z0-9+\/]{4})*(?:[A-Za-z0-9+\/]{2}==|[A-Za-z0-9+\/]{3}=)*)"
BASE64_REGEX = re.compile(BASE64_REGEX_STR, flags=re.IGNORECASE)

DATA_URI_BASE64_REGEX = re.compile(
    r"^data:([\w.+-]+/[\w.+-]+)?(?:;[\w-]+=[^;,]+)*;base64,([A-Za-z0-9+/=\s]+)$",
    flags=re.IGNORECASE,
)

XML_ENCODING_DECLARATION_REGEX = re.compile(
    rb"""^(?:\xef\xbb\xbf)?\s*<\?xml\s[^>]*?\bencoding\s*=\s*["']([A-Za-z][\w.:-]*)["']"""
)

# Not from mimetypes: its table differs by OS and Python version.
_MIMETYPE_EXTENSIONS = {
    file_formats.BLOOMPUB_MIMETYPE: ("bloompub",),
    file_formats.EPUB_MIMETYPE: ("epub",),
    file_formats.GIF_MIMETYPE: ("gif",),
    file_formats.HTML5_ARTICLE_MIMETYPE: ("kpub",),
    file_formats.JPG_MIMETYPE: ("jpg", "jpeg", "jpe", "jfif"),
    file_formats.JSON_MIMETYPE: ("json",),
    file_formats.MP4_MIMETYPE: ("mp4", "m4v"),
    file_formats.PDF_MIMETYPE: ("pdf",),
    file_formats.PERSEUS_MIMETYPE: ("perseus",),
    file_formats.PNG_MIMETYPE: ("png",),
    file_formats.SVG_MIMETYPE: ("svg",),
    file_formats.WEBM_MIMETYPE: ("webm",),
    "application/zip": ("zip",),
    "audio/mpeg": ("mp3",),
    "audio/aac": ("aac",),
    "audio/mp4": ("m4a",),
    "audio/ogg": ("ogg", "oga"),
    "audio/wav": ("wav",),
    "audio/x-wav": ("wav",),
    "video/mpeg": ("mpg", "mpeg"),
    "video/ogg": ("ogv",),
    "video/quicktime": ("mov",),
    "video/x-flv": ("flv",),
    "video/x-matroska": ("mkv",),
    "video/x-ms-wmv": ("wmv",),
    "video/x-msvideo": ("avi",),
    "text/vtt": ("vtt",),
    "application/x-subrip": ("srt",),
    "text/srt": ("srt",),
    "application/ttml+xml": ("ttml", "dfxp"),
    "application/ttaf+xml": ("dfxp",),
    "application/x-sami": ("sami", "smi"),
    "text/x-scc": ("scc",),
    "application/rtf": ("rtf",),
    "application/vnd.oasis.opendocument.text": ("odt",),
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": (
        "docx",
    ),
    "text/markdown": ("md", "markdown"),
    "image/avif": ("avif",),
    "image/apng": ("png", "apng"),
    "image/bmp": ("bmp", "dib"),
    "image/fits": ("fits", "fit"),
    "image/icns": ("icns",),
    "image/jp2": ("jp2", "j2k", "jpc", "jpf", "jpx", "j2c"),
    "image/jpx": ("jpx", "jpf"),
    "image/mpo": ("jpg", "mpo"),
    "image/palm": ("palm",),
    "image/pcx": ("pcx",),
    "image/sgi": ("sgi", "rgb", "rgba", "bw"),
    "image/svg+xml": ("svg",),
    "image/tiff": ("tiff", "tif"),
    "image/vnd.adobe.photoshop": ("psd",),
    "image/vnd.microsoft.icon": ("ico",),
    "image/vnd.mozilla.apng": ("png", "apng"),
    "image/webp": ("webp",),
    "image/x-cmu-raster": ("ras",),
    "image/x-icon": ("ico",),
    "image/x-ms-bmp": ("bmp",),
    "image/x-pcx": ("pcx",),
    "image/x-photoshop": ("psd",),
    "image/x-portable-anymap": ("pnm", "pbm", "pgm", "ppm", "pfm"),
    "image/x-portable-bitmap": ("pbm",),
    "image/x-portable-graymap": ("pgm",),
    "image/x-portable-pixmap": ("ppm",),
    "image/x-rgb": ("rgb",),
    "image/x-targa": ("tga",),
    "image/x-tga": ("tga",),
    "image/x-xbitmap": ("xbm",),
    "image/x-xpixmap": ("xpm",),
    "image/xbm": ("xbm",),
    "image/xpm": ("xpm",),
    "font/otf": ("otf",),
    "font/ttf": ("ttf",),
    "font/woff": ("woff",),
    "font/woff2": ("woff2",),
    "application/vnd.ms-fontobject": ("eot",),
    "application/javascript": ("js", "mjs"),
    "text/javascript": ("js", "mjs"),
    "application/xml": ("xml",),
    "text/xml": ("xml",),
    "text/css": ("css",),
    "text/csv": ("csv",),
    "text/html": ("html", "htm"),
    "application/xhtml+xml": ("xhtml",),
    "application/vnd.apple.mpegurl": ("m3u8",),
    "application/x-mpegurl": ("m3u8",),
}


def get_base64_encoding(text):
    """get_base64_encoding: Get the first base64 match or None
    Args:
        text (str): text to check for base64 encoding
    Returns: First match in text
    """
    return BASE64_REGEX.search(text)


def get_base64_data_uri(text):
    """Match a base64 ``data:`` URI of any mimetype (group 1 = mimetype, group 2 = data), or None."""
    return DATA_URI_BASE64_REGEX.match(text)


_FORMATLESS_TYPES = {"application/octet-stream", "binary/octet-stream", "text/plain"}


def mimetype_from_content_type(content_type):
    if not content_type:
        return None
    return content_type.split(";")[0].strip().lower()


def ext_from_content_type(content_type):
    mimetype = mimetype_from_content_type(content_type)
    if not mimetype or mimetype in _FORMATLESS_TYPES:
        return None
    return next(iter(exts_from_mimetype(mimetype)), None)


def exts_from_mimetype(mimetype):
    return _MIMETYPE_EXTENSIONS.get(mimetype, ())


def ext_from_data_uri_mimetype(mimetype):
    """Map a ``data:`` URI mimetype to a file extension (no dot), or None if undeterminable."""
    if not mimetype or not mimetype.lower().startswith(("image/", "font/")):
        return None
    return ext_from_content_type(mimetype)


# Thai vowel and tone marks are category Mn, which \w does not match.
_WORD = re.compile(r"[^\W\d_](?:[^\W\d_]|[\u0e31\u0e34-\u0e3a\u0e47-\u0e4e])*")
_TAG = re.compile(r"<[!/?A-Za-z][^<>]*>")
_TAG_BYTES = re.compile(_TAG.pattern.encode())
_GLUED = re.compile("LS(?!S)|(?<!S)SL")
_NEXT_TO_LETTER = re.compile(
    r"(?<=[^\W\d_])[^\x00-\x7f‘’“”–—]|[^\x00-\x7f‘’“”–—](?=[^\W\d_])"
)
# MacRoman reads these cp1252 symbols' bytes as letters (Python™ -> Pythonô).
_CP1252_SYMBOLS_READ_AS_LETTERS = "€‚„…†‡‰‹•˜™›§®¯¹»¼½¾¿"
_SPACELESS_SCRIPTS = {
    "CJK",
    "HIRAGANA",
    "KATAKANA",
    "KATAKANA-HIRAGANA",
    "HANGUL",
    "FULLWIDTH",
    "HALFWIDTH",
}
_SINGLE_SCRIPTS = _SPACELESS_SCRIPTS - {"HALFWIDTH"}


def _script(char):
    return unicodedata.name(char, " ").partition(" ")[0] or None


def _is_hangul_with_ascii_trail(word):
    # CP949 encodes Hangul outside KS X 1001 with an ASCII-letter trail byte (¿Y -> 풷).
    return (
        len(word) == 1
        and "\uac00" <= word <= "\ud7a3"
        and word.encode("cp949")[1] < 0x80
    )


def _word_counts(text):
    words = mixed = lone = latin = 0
    found = [
        (word, [_script(c) for c in word])
        for word in _WORD.findall(_TAG.sub(" ", text))
    ]
    single = sum(c in _SINGLE_SCRIPTS for _, chars in found for c in chars) == 1
    for word, chars in found:
        scripts = set(chars) - {None}
        if not scripts - {"LATIN"}:
            latin += 1
        elif scripts & _SPACELESS_SCRIPTS:
            kinds = "".join(
                "S" if c in _SPACELESS_SCRIPTS else "L" if c == "LATIN" else "O"
                for c in chars
            )
            if _GLUED.search(kinds) or _is_hangul_with_ascii_trail(word):
                mixed += 1
            elif single:
                lone += 1
            else:
                words += 1
        elif "LATIN" in scripts:
            mixed += 1
        elif len(chars) == 1:
            lone += 1
        else:
            words += 1
    return words, mixed, lone, latin


def _guess_encoding(data, start):
    sample = data[start : start + 4096]
    # chardet 7 names Windows-1252 at about 0.03 for non-Latin text inside XML tags.
    stripped = _TAG_BYTES.sub(b" ", sample)
    if stripped.strip():
        sample = stripped
    detected = chardet.detect(sample)
    encoding = detected["encoding"] or "latin-1"
    try:
        name = codecs.lookup(encoding).name
    except LookupError:
        return "latin-1"
    if name.startswith(("utf-16", "utf-32")):
        return encoding
    # Multi-byte CJK codecs use trail bytes >=0x40.
    while start and data[start - 1] >= 0x40:
        start -= 1
    window = data[start : start + 4096]
    if name == "mac-roman" and _reads_as_macroman(window):
        return encoding
    # chardet >=7 scores short text, and most MacRoman text, at or below
    # MINIMUM_THRESHOLD and names legacy DOS/Mac/ISO codecs there.
    confident = detected["confidence"] > chardet.MINIMUM_THRESHOLD
    modern_encoding = chardet.detect(sample, encoding_era=EncodingEra.MODERN_WEB)[
        "encoding"
    ]
    modern = modern_encoding == encoding
    if confident or modern:
        text = window.decode(encoding, errors="replace")
        return encoding if _reads_as(text, confident, modern) else "cp1252"
    for candidate in filter(None, (modern_encoding, encoding)):
        if _reads_as(window.decode(candidate, errors="replace"), False, False):
            return candidate
    # chardet >=7.6 returns only codecs that decode every byte.
    return "cp1252"


def _reads_as_macroman(window):
    # chardet 7.7.0 names MacRoman for some cp1252 text of 50-200 words. Each
    # codec reads the other's accented letters as symbols, capitals or undefined
    # bytes (cp1252 você -> vocÍ, MacRoman está -> est‡). Probe of fr/pt/es/de/it
    # lines: no cp1252 or cp1252 + \x81 line read as MacRoman.
    text = window.decode("mac-roman")
    if any(_word_counts(text)[:3]):
        return False
    cp1252_text = window.decode("cp1252", errors="replace")
    return _misfits(text) < _misfits(cp1252_text, _CP1252_SYMBOLS_READ_AS_LETTERS)


def _misfits(text, skip=""):
    count = 0
    for match in _NEXT_TO_LETTER.finditer(text):
        char, before = match.group(), text[match.start() - 1 : match.start()]
        if char in skip:
            continue
        count += not char.isalpha() or (char.isupper() and before.islower())
    return count


def _reads_as(text, confident, modern):
    words, mixed, lone, latin = _word_counts(text)
    if confident and modern:
        return bool(words) or not (mixed or lone)
    if confident and words > mixed:
        return True
    if not words or mixed:
        return False
    return modern or words > latin


def decode_text(data):
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError as e:
        encoding = _guess_encoding(data, e.start)
        try:
            return data.decode(encoding, errors="surrogateescape"), encoding
        except UnicodeDecodeError:
            # surrogateescape can't absorb a truncated UTF-16/32 code unit.
            return data.decode("latin-1"), "latin-1"


class UnknownEncodingError(ET.ParseError):
    pass


def _expat_misread_encoding(error, data):
    # expat maps non-native encodings such as "utf8" or ISO-2022-JP one
    # byte per character, so their valid multi-byte text is an invalid token
    return isinstance(data, bytes) and error.code in (
        expat_errors.codes[expat_errors.XML_ERROR_INVALID_TOKEN],
        expat_errors.codes[expat_errors.XML_ERROR_UNKNOWN_ENCODING],
    )


def parse_xml(data):
    """Parse XML bytes or text into an ``xml.etree`` root; raise ``ET.ParseError`` on any failure."""
    try:
        return ET.fromstring(data)
    except LookupError as e:
        raise UnknownEncodingError(str(e)) from e
    except ET.ParseError as e:
        if not _expat_misread_encoding(e, data):
            raise
        expat_error = e
    except ValueError as e:
        # expat can't decode multi-byte encodings such as Shift_JIS, and
        # raises UnicodeError for codecs such as "undefined" on some Pythons
        expat_error = ET.ParseError(str(e))
    declaration = isinstance(data, bytes) and XML_ENCODING_DECLARATION_REGEX.match(data)
    if not declaration:
        raise expat_error
    try:
        text = data.decode(declaration.group(1).decode("ascii"))
    except UnicodeDecodeError as e:
        raise ET.ParseError(str(e)) from e
    except (LookupError, UnicodeError) as e:
        raise UnknownEncodingError(str(e)) from e
    # expat ignores the XML declaration's encoding when parsing a str
    return ET.fromstring(text)


def encode_text(text, encoding):
    return text.encode(encoding, errors="surrogateescape")


def write_base64_to_file(encoding, fpath_out):
    """write_base64_to_file: Convert base64 image to file
    Args:
        encoding (str): base64 encoded string
        fpath_out (str): path to file to write
    Returns: None
    """

    encoding_match = get_base64_encoding(encoding)

    assert encoding_match, "Error writing to file: Invalid base64 encoding"

    with open(fpath_out, "wb") as target_file:
        target_file.write(base64.decodebytes(encoding_match.group(2).encode("utf-8")))


def encode_file_to_base64(fpath_in, prefix):
    """encode_file_to_base64: gets base64 encoding of file
    Args:
        fpath_in (str): path to file to encode
        prefix (str): file data for encoding (e.g. 'data:image/png;base64,')
    Returns: base64 encoding of file
    """
    with open(fpath_in, "rb") as file_obj:
        return prefix + base64.b64encode(file_obj.read()).decode("utf-8")
