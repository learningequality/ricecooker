"""Tests for file downloading and processing"""

import base64
import codecs
import errno
import hashlib
import os.path
import shutil
import struct
import sys
import tempfile
import threading
import zipfile
import zlib
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch
from urllib.parse import urlparse

import pytest
import yt_dlp
from conftest import assert_letterboxed_png
from conftest import sample_path
from fake_session import fake_download_session
from le_utils.constants import file_formats
from le_utils.constants import format_presets
from le_utils.constants import languages
from le_utils.constants.exercises import GRAPHIE_DELIMITER
from pdf2image.exceptions import PDFInfoNotInstalledError
from PIL import Image
from pipeline.helpers import _SVG
from pipeline.helpers import _XML_SVG
from pipeline.helpers import fake_render_page
from pypdf import PdfWriter
from requests import ConnectionError
from requests import HTTPError
from requests.exceptions import ChunkedEncodingError
from requests.exceptions import TooManyRedirects
from vcr_config import my_vcr
from yt_dlp.extractor.vimeo import VimeoAlbumIE
from yt_dlp.extractor.youtube import YoutubeIE
from yt_dlp.extractor.youtube import YoutubeTabIE

from ricecooker import config
from ricecooker.classes.files import _ExerciseBase64ImageFile
from ricecooker.classes.files import _ExerciseGraphieFile
from ricecooker.classes.files import AudioFile
from ricecooker.classes.files import Base64ImageFile
from ricecooker.classes.files import BloomPubFile
from ricecooker.classes.files import DocumentFile
from ricecooker.classes.files import DownloadFile
from ricecooker.classes.files import EPubFile
from ricecooker.classes.files import File
from ricecooker.classes.files import H5PFile
from ricecooker.classes.files import HTMLZipFile
from ricecooker.classes.files import ImageDownloadFile
from ricecooker.classes.files import StudioFile
from ricecooker.classes.files import SubtitleFile
from ricecooker.classes.files import ThumbnailFile
from ricecooker.classes.files import VideoFile
from ricecooker.classes.files import WebVideoFile
from ricecooker.classes.files import YouTubeVideoFile
from ricecooker.exceptions import FileNotFoundException
from ricecooker.utils import proxy
from ricecooker.utils.audio import AudioCompressionError
from ricecooker.utils.pipeline import FilePipeline
from ricecooker.utils.pipeline.convert import ConversionStageHandler
from ricecooker.utils.pipeline.convert import PDFValidationHandler
from ricecooker.utils.pipeline.exceptions import InvalidFileException
from ricecooker.utils.pipeline.extract_metadata import ExtractMetadataStageHandler
from ricecooker.utils.pipeline.file_handler import FileHandler
from ricecooker.utils.pipeline.transfer import DownloadStageHandler
from ricecooker.utils.storage import copy_file_to_storage
from ricecooker.utils.storage import get_hash
from ricecooker.utils.videos import VideoCompressionError
from ricecooker.utils.zip import create_predictable_zip


def test_get_existing_storage_path_missing_raises_descriptive_error():
    missing = "0123456789abcdef0123456789abcdef.mp4"
    storage_path = config.get_storage_path(missing)
    assert not os.path.isfile(storage_path)
    with pytest.raises(FileNotFoundException) as exc_info:
        config.get_existing_storage_path(missing)
    assert storage_path in str(exc_info.value)


def test_get_existing_storage_path_present_returns_path():
    present = "fedcba9876543210fedcba9876543210.mp4"
    storage_path = config.get_storage_path(present)
    with open(storage_path, "wb") as f:
        f.write(b"data")
    try:
        assert config.get_existing_storage_path(present) == storage_path
    finally:
        os.remove(storage_path)


def test_stored_file_never_appears_partial(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STORAGE_DIRECTORY", str(tmp_path / "storage"))
    src = tmp_path / "big.bin"
    src.write_bytes(os.urandom(8 << 20))
    dest = config.get_storage_path(f"{get_hash(src)}.bin")
    writer = threading.Thread(target=copy_file_to_storage, args=(str(src),))
    writer.start()
    sizes = set()
    while writer.is_alive():
        if os.path.exists(dest):
            sizes.add(os.path.getsize(dest))
    writer.join()
    assert sizes <= {src.stat().st_size}
    assert os.listdir(os.path.dirname(dest)) == [os.path.basename(dest)]


def test_storing_a_file_held_open_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STORAGE_DIRECTORY", str(tmp_path / "storage"))
    src = tmp_path / "doc.pdf"
    src.write_bytes(b"%PDF-1.4\n")
    filename = copy_file_to_storage(str(src))
    with open(config.get_storage_path(filename), "rb"):
        assert copy_file_to_storage(str(src)) == filename


def test_size_missing_storage_file_raises_descriptive_error():
    # Simulates a .ricecookerfilecache entry whose storage/ file is gone.
    missing = File(filename="0123456789abcdef0123456789abcdef.mp4")
    storage_path = config.get_storage_path(missing.get_filename())
    assert not os.path.isfile(storage_path)
    with pytest.raises(FileNotFoundException) as exc_info:
        _ = missing.size
    assert storage_path in str(exc_info.value)


@pytest.fixture
def mock_filecache():
    """
    Mock cache that stores key/value pairs in a dict
    Useful to have the cache isolated from the other tests
    """

    class MockFileCache:
        def __init__(self):
            self.cache = {}

        def get(self, key):
            return self.cache.get(key)

        def set(self, key, value):
            self.cache[key] = value

    mock_cache = MockFileCache()
    with patch("ricecooker.utils.caching.FILECACHE", mock_cache):
        yield mock_cache


# Process all of the files
def process_files(
    video_file,
    html_file,
    audio_file,
    document_file,
    epub_file,
    thumbnail_file,
    subtitle_file,
):
    video_file.process_file()
    html_file.process_file()
    audio_file.process_file()
    document_file.process_file()
    epub_file.process_file()
    thumbnail_file.process_file()
    subtitle_file.process_file()


""" *********** DOWNLOAD TESTS *********** """


def test_download(
    video_file,
    html_file,
    audio_file,
    document_file,
    epub_file,
    thumbnail_file,
    subtitle_file,
):
    try:
        process_files(
            video_file,
            html_file,
            audio_file,
            document_file,
            epub_file,
            thumbnail_file,
            subtitle_file,
        )
        assert True
    except Exception:
        assert False, "One or more of the files failed to download"


def test_download_filenames(
    video_file,
    video_filename,
    html_file,
    html_filename,
    audio_file,
    audio_filename,
    document_file,
    document_filename,
    epub_file,
    epub_filename,
    thumbnail_file,
    subtitle_file,
    subtitle_filename,
):
    assert video_file.process_file() == video_filename, (
        "Video file should have filename {}".format(video_filename)
    )
    # sample_html.zip inlines a data: URI (in CSS/jquery-ui.css) that the
    # pipeline now explodes into a real file (issue #691), so the archive is
    # reprocessed on download. Its content-derived hash is platform-dependent
    # (HTML rewriting + zip compression), so assert it is a .zip that differs
    # from the raw download hash rather than pinning exact bytes.
    processed_html_filename = html_file.process_file()
    assert processed_html_filename.endswith(".zip"), (
        "HTML file should be stored as a .zip, got {}".format(processed_html_filename)
    )
    assert processed_html_filename != html_filename, (
        "data: URIs should have been exploded, changing the archive hash"
    )
    assert audio_file.process_file() == audio_filename, (
        "Audio file should have filename {}".format(audio_filename)
    )
    assert document_file.process_file() == document_filename, (
        "PDF document file should have filename {}".format(document_filename)
    )
    assert epub_file.process_file() == epub_filename, (
        "ePub document file should have filename {}".format(epub_filename)
    )
    _assert_processes_to_letterboxed_png(thumbnail_file)
    assert subtitle_file.process_file() == subtitle_filename, (
        "Subtitle file should have filename {}".format(subtitle_filename)
    )


def read_file_hash(filepath):
    BUF_SIZE = 65536

    md5 = hashlib.md5()

    with open(filepath, "rb") as f:
        while True:
            data = f.read(BUF_SIZE)
            if not data:
                break
            md5.update(data)
    return md5.hexdigest()


def test_download_to_storage(
    video_file,
    video_filename,
    html_file,
    html_filename,
    audio_file,
    audio_filename,
    document_file,
    document_filename,
    epub_file,
    epub_filename,
    thumbnail_file,
    subtitle_file,
    subtitle_filename,
):
    process_files(
        video_file,
        html_file,
        audio_file,
        document_file,
        epub_file,
        thumbnail_file,
        subtitle_file,
    )
    video_path = config.get_storage_path(video_filename)
    html_path = config.get_storage_path(html_filename)
    audio_path = config.get_storage_path(audio_filename)
    document_path = config.get_storage_path(document_filename)
    epub_path = config.get_storage_path(epub_filename)
    thumbnail_filename = thumbnail_file.get_filename()
    thumbnail_path = config.get_storage_path(thumbnail_filename)
    subtitle_path = config.get_storage_path(subtitle_filename)

    assert os.path.isfile(video_path), "Video should be stored at {}".format(video_path)
    assert read_file_hash(video_path) == video_filename.split(".")[0], (
        "Video hash should match"
    )
    assert os.path.isfile(html_path), "HTML should be stored at {}".format(html_path)
    assert read_file_hash(html_path) == html_filename.split(".")[0], (
        "HTML hash should match"
    )
    assert os.path.isfile(audio_path), "Audio should be stored at {}".format(audio_path)
    assert read_file_hash(audio_path) == audio_filename.split(".")[0], (
        "Audio hash should match"
    )
    assert os.path.isfile(document_path), "PDF document should be stored at {}".format(
        document_path
    )
    assert read_file_hash(document_path) == document_filename.split(".")[0], (
        "PDF hash should match"
    )
    assert os.path.isfile(epub_path), "ePub document should be stored at {}".format(
        epub_path
    )
    assert read_file_hash(epub_path) == epub_filename.split(".")[0], (
        "ePub hash should match"
    )
    assert os.path.isfile(thumbnail_path), "Thumbnail should be stored at {}".format(
        thumbnail_path
    )
    assert read_file_hash(thumbnail_path) == thumbnail_filename.split(".")[0], (
        "Thumbnail hash should match"
    )
    assert os.path.isfile(subtitle_path), "Subtitle should be stored at {}".format(
        subtitle_path
    )
    assert read_file_hash(subtitle_path) == subtitle_filename.split(".")[0], (
        "Subtitle hash should match"
    )


# Base File class method tests


@pytest.fixture
def mock_node():
    """Mock node with source_id for testing truncation logs"""

    class MockNode:
        def __init__(self):
            self.source_id = "test_123"

    return MockNode()


def test_truncate_original_filename(mock_node):
    """Test that original_filename gets truncated to max length"""
    test_file = File()
    test_file.original_filename = "x" * (config.MAX_ORIGINAL_FILENAME_LENGTH + 10)

    test_file.node = mock_node

    test_file.truncate_fields()

    assert len(test_file.original_filename) == config.MAX_ORIGINAL_FILENAME_LENGTH


def test_truncate_source_url(mock_node):
    """Test that source_url gets truncated to max length"""
    test_file = File()
    test_file.source_url = "http://example.com/" + "x" * config.MAX_SOURCE_URL_LENGTH
    test_file.node = mock_node
    test_file.truncate_fields()

    assert len(test_file.source_url) == config.MAX_SOURCE_URL_LENGTH


def test_truncate_preserves_extension(mock_node):
    """Test that truncation preserves the file extension"""
    test_file = File()
    long_name = "x" * config.MAX_ORIGINAL_FILENAME_LENGTH + ".pdf"
    test_file.original_filename = long_name
    test_file.node = mock_node
    test_file.truncate_fields()

    assert test_file.original_filename.endswith(".pdf")
    assert len(test_file.original_filename) == config.MAX_ORIGINAL_FILENAME_LENGTH


@pytest.mark.parametrize("ext", [".pdf", ".webp", ""])
def test_truncate_keeps_dotted_stem(mock_node, ext):
    test_file = File()
    stem = "Chapter 1.2 Intro " + "x" * config.MAX_ORIGINAL_FILENAME_LENGTH
    test_file.original_filename = stem + ext
    test_file.node = mock_node
    test_file.truncate_fields()

    assert (
        test_file.original_filename
        == stem[: config.MAX_ORIGINAL_FILENAME_LENGTH - len(ext)] + ext
    )


def test_truncate_non_ascii(mock_node):
    """Test truncation with non-ASCII characters"""
    test_file = File()
    # Unicode characters: é (2 bytes), 世 (3 bytes), 🌍 (4 bytes)
    test_file.original_filename = "é世🌍" * (config.MAX_ORIGINAL_FILENAME_LENGTH)
    test_file.node = mock_node
    test_file.truncate_fields()

    assert len(test_file.original_filename) == config.MAX_ORIGINAL_FILENAME_LENGTH
    # Verify we still have valid UTF-8 after truncation
    assert (
        test_file.original_filename.encode("utf-8").decode("utf-8")
        == test_file.original_filename
    )


# Basic file download error handling tests


@pytest.fixture
def mock_session():
    with patch.object(config, "DOWNLOAD_SESSION") as mock_session:
        yield mock_session


def test_download_file_404_error(mock_session):
    """Test that 404 errors are properly caught"""
    mock_session.get.side_effect = HTTPError("404 Client Error: Not Found")

    download_file = DownloadFile("http://fake.url/file.txt")
    result = download_file.process_file()

    assert result is None
    assert "404 Client Error" in download_file.error
    assert download_file in config.FAILED_FILES


_PNG_1x1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
    b"\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01"
    b"\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def test_thumbnail_url_without_image_extension_stored_by_content():
    url = "https://site.example/thumb.php?id=1"
    thumbnail = ThumbnailFile(url)

    with fake_download_session({url: _PNG_1x1}, {url: "image/png"}):
        assert thumbnail.process_file().endswith(".png")
    assert thumbnail.error is None


def test_download_file_connection_timeout(mock_session):
    """Test handling of connection timeouts"""
    mock_session.get.side_effect = ConnectionError("Connection timed out")

    download_file = DownloadFile("http://fake.url/file.txt")
    result = download_file.process_file()

    assert result is None
    assert "Connection timed out" in download_file.error
    assert download_file in config.FAILED_FILES


def _drop_mid_download(chunk_size=8192):
    yield b"partial"
    raise ChunkedEncodingError("Connection broken: IncompleteRead")


@pytest.mark.parametrize(
    "get,expected",
    [
        (
            {"side_effect": TooManyRedirects("Exceeded 30 redirects.")},
            "Exceeded 30 redirects",
        ),
        (
            {
                "return_value": SimpleNamespace(
                    headers={},
                    raise_for_status=lambda: None,
                    iter_content=_drop_mid_download,
                )
            },
            "Connection broken",
        ),
    ],
    ids=["redirect-loop", "dropped-mid-download"],
)
def test_download_failure_fails_only_that_file(mock_session, get, expected):
    mock_session.get.configure_mock(**get)

    download_file = DownloadFile("http://fake.url/file.txt")

    assert download_file.process_file() is None
    assert expected in download_file.error
    assert download_file in config.FAILED_FILES


_BOMB_IHDR = b"IHDR" + struct.pack(">IIBBBBB", 20000, 20000, 8, 6, 0, 0, 0)


# PIL raises OSError for the 20-byte cut, SyntaxError for the 60-byte one and
# DecompressionBombError for the 20000x20000 header.
@pytest.mark.parametrize(
    "content",
    [
        _PNG_1x1[:20],
        _PNG_1x1[:60],
        _PNG_1x1[:8]
        + struct.pack(">I", 13)
        + _BOMB_IHDR
        + struct.pack(">I", zlib.crc32(_BOMB_IHDR))
        + _PNG_1x1[33:],
    ],
    ids=["truncated-20", "truncated-60", "decompression-bomb"],
)
def test_bad_image_fails_only_that_file(tmp_path, content):
    path = tmp_path / "thumb.png"
    path.write_bytes(content)

    thumbnail = ThumbnailFile(str(path))

    assert thumbnail.process_file() is None
    assert "did not pass verification" in thumbnail.error
    assert thumbnail in config.FAILED_FILES


def test_storage_error_during_image_conversion_propagates(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STORAGE_DIRECTORY", str(tmp_path / "storage"))
    path = tmp_path / "thumb.bmp"
    Image.new("RGB", (1, 1)).save(path)
    real_copy = shutil.copy

    def copy(src, dst):
        if ".png" in os.path.basename(dst):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_copy(src, dst)

    with patch.object(shutil, "copy", copy):
        with pytest.raises(OSError, match="No space left"):
            ThumbnailFile(str(path)).process_file()


@pytest.mark.parametrize(
    "content",
    [
        *(
            pytest.param(
                f'<?xml version="1.0" encoding="{encoding}"?><svg><title>図</title></svg>'.encode(
                    encoding
                ),
                id=encoding,
            )
            for encoding in ["Shift_JIS", "GBK"]
        ),
        pytest.param(
            b'<?xml version="1.0" encoding="Shift_JIS"?><svg><image href="data:image/png;base64,'
            + b"A" * 11_000_000
            + b'"/></svg>',
            id="large-data-uri",
        ),
        pytest.param(
            b"<svg>" + b"<g>" * 3000 + b"</g>" * 3000 + b"</svg>",
            id="beyond-libxml2-depth",
        ),
    ],
)
def test_valid_svg_processes(tmp_path, content):
    path = tmp_path / "thumb.svg"
    path.write_bytes(content)

    thumbnail = ImageDownloadFile(str(path))

    assert thumbnail.process_file()
    assert thumbnail.error is None


def test_svg_thumbnail_is_rejected(tmp_path):
    path = tmp_path / "thumb.svg"
    path.write_bytes(_SVG)

    thumbnail = ThumbnailFile(str(path))

    assert thumbnail.process_file() is None
    assert thumbnail in config.FAILED_FILES


SVG_PROLOGS = [
    pytest.param("", id="elementtree"),
    pytest.param('<?xml version="1.0" encoding="Shift_JIS"?>', id="lxml"),
]


@pytest.mark.parametrize("prolog", SVG_PROLOGS)
def test_svg_billion_laughs_is_not_expanded(tmp_path, prolog):
    path = tmp_path / "thumb.svg"
    path.write_bytes(
        prolog.encode()
        + b'<!DOCTYPE svg [<!ENTITY lol0 "lol">'
        + b"".join(
            f'<!ENTITY lol{i} "{f"&lol{i - 1};" * 10}">'.encode() for i in range(1, 10)
        )
        + b"]><svg><text>&lol9;</text></svg>"
    )

    thumbnail = ImageDownloadFile(str(path))
    thumbnail.process_file()

    # expat and libxml2 >= 2.11 reject the amplification; older libxml2 parses without expanding
    assert thumbnail.error is None or thumbnail.error.startswith(
        "SVG file did not pass verification"
    )


@pytest.mark.parametrize("prolog", SVG_PROLOGS)
def test_svg_external_entity_is_not_read(tmp_path, prolog):
    secret = tmp_path / "secret.txt"
    secret.write_text("<unclosed")
    path = tmp_path / "thumb.svg"
    path.write_text(
        f'{prolog}<!DOCTYPE svg [<!ENTITY x SYSTEM "{secret.as_uri()}">]><svg><text>&x;</text></svg>'
    )

    thumbnail = ImageDownloadFile(str(path))
    thumbnail.process_file()

    # expat rejects the entity as undefined; lxml leaves it unexpanded
    assert thumbnail.error is None or "undefined entity" in thumbnail.error


# Check basic caching for downloaded files


def test_downloadfile_basic_caching(document_file):
    """Test that DocumentFile caches processed files"""
    # First download should process and cache
    filename1 = document_file.process_file()
    assert filename1 is not None

    # Second download should use cache
    doc_file2 = DocumentFile(document_file.path)
    with patch(
        "ricecooker.utils.pipeline.transfer.DiskResourceHandler.handle_file"
    ) as mock_write:
        filename2 = doc_file2.process_file()
        assert not mock_write.called
        assert filename2 == filename1


def test_file_cache_invalidation_with_update(document_file):
    """Test cache invalidation when UPDATE flag is set"""
    # Initial download
    filename1 = document_file.process_file()
    assert filename1 is not None

    # With UPDATE flag should reprocess
    with patch("ricecooker.config.UPDATE", True):
        doc_file2 = DocumentFile(document_file.path)
        filename2 = doc_file2.process_file()
        # But should get same hash since content unchanged
        assert filename2 == filename1


# Test caching and error handling for media compression


def test_videofile_compression_caching(video_file):
    """Test VideoFile caches both raw and compressed versions"""
    # Process with no compression
    filename1 = video_file.process_file()
    assert filename1 is not None

    # Process with compression settings
    video_file2 = VideoFile(video_file.path, ffmpeg_settings={"max_height": 480})
    filename2 = video_file2.process_file()

    # Should get different cache entries due to different settings
    assert filename2 != filename1

    with patch("ricecooker.utils.pipeline.convert.compress_video") as mock_compress:
        # Third file with same settings should use cache
        video_file3 = VideoFile(video_file.path, ffmpeg_settings={"max_height": 480})
        filename3 = video_file3.process_file()
        assert not mock_compress.called
        assert filename3 == filename2


def test_video_compression_error():
    """Test that video compression errors are properly handled"""
    with patch("ricecooker.utils.pipeline.convert.compress_video") as mock_compress:
        mock_compress.side_effect = VideoCompressionError("FFmpeg failed")

        video_file = VideoFile(
            sample_path("high_res_sample.mp4"), ffmpeg_settings={"crf": 32}
        )
        result = video_file.process_file()

        assert result is None
        assert video_file in config.FAILED_FILES


def test_audiofile_compression_caching(audio_file):
    """Test AudioFile caches compressed versions separately"""
    # Process with default compression
    filename1 = audio_file.process_file()
    assert filename1 is not None

    # Process with custom compression
    audio_file2 = AudioFile(audio_file.path, ffmpeg_settings={"bit_rate": 32})
    filename2 = audio_file2.process_file()

    # Should be different cache entries
    assert filename2 != filename1

    # Same settings should use cache
    audio_file3 = AudioFile(audio_file.path, ffmpeg_settings={"bit_rate": 32})
    with patch("ricecooker.utils.pipeline.convert.compress_audio") as mock_compress:
        filename3 = audio_file3.process_file()
        assert not mock_compress.called
        assert filename3 == filename2


def test_audio_compression_error(audio_file):
    """Test that audio compression errors are properly handled"""
    with patch("ricecooker.utils.pipeline.convert.compress_audio") as mock_compress:
        mock_compress.side_effect = AudioCompressionError("Audio compression failed")

        audio_file = AudioFile(audio_file.path, ffmpeg_settings={"bitrate": "32k"})
        result = audio_file.process_file()

        assert result is None
        assert audio_file in config.FAILED_FILES


def test_set_language():
    sub1 = SubtitleFile("path", language="en")
    sub2 = SubtitleFile("path", language=languages.getlang("es"))
    assert isinstance(sub1.language, str), (
        "Subtitles must be converted to Language class"
    )
    assert isinstance(sub2.language, str), "Subtitles can be passed as Langauge models"
    assert sub1.language == "en", "Subtitles must have a language"
    assert sub2.language == "es", "Subtitles must have a language"
    pytest.raises(TypeError, SubtitleFile, "path", language="notalanguage")


@pytest.mark.parametrize(
    "cls,kwargs",
    [(VideoFile, {}), (AudioFile, {}), (SubtitleFile, {"language": "en"})],
    ids=["video", "audio", "subtitle"],
)
def test_processed_extension_outside_allowed_formats_fails_the_file(
    tmp_path, cls, kwargs
):
    path = tmp_path / "media.xyz"
    path.write_bytes(b"junk")
    media = cls(str(path), **kwargs)

    assert media.process_file() is None
    assert f".xyz, incompatible with {cls.__name__}" in media.error
    assert str(path) not in media.error
    assert media in config.FAILED_FILES


@pytest.mark.parametrize("name", ["lecture.mov", "notes.md"])
def test_known_extension_outside_allowed_formats_fails_before_processing(
    tmp_path, name
):
    path = tmp_path / name
    path.write_bytes(b"junk")
    audio = AudioFile(str(path))

    assert audio.process_file() is None
    assert f"Incompatible extension {path.suffix[1:]} for AudioFile" in audio.error
    assert str(path) not in audio.error
    assert audio in config.FAILED_FILES


@pytest.mark.parametrize(
    "url,body",
    [
        (
            "https://s.example/sub?id=vtt",
            b"WEBVTT\n\n00:00.000 --> 00:01.000\nHi\n",
        ),
        (
            "https://s.example/sub?id=srt",
            b"1\n00:00:00,000 --> 00:00:01,000\nHi\n",
        ),
        (
            "https://s.example/sub?id=srt-quoting-webvtt",
            b"1\n00:00:01,000 --> 00:00:02,000\nSave as WEBVTT\n",
        ),
    ],
    ids=["vtt", "srt", "srt-quoting-webvtt"],
)
def test_extensionless_subtitle_url_processes_to_vtt(url, body):
    with fake_download_session({url: body}, {url: "text/plain"}):
        sub = SubtitleFile(url, language="en")
        filename = sub.process_file()
    assert sub.error is None
    assert filename.endswith(".vtt")
    with open(config.get_storage_path(filename), encoding="utf-8") as f:
        assert body.decode().splitlines()[-1] in f.read()


def _process_download(
    file_class, url, path, content_type=None, disposition=None, **kwargs
):
    with open(path, "rb") as f:
        body = f.read()
    with fake_download_session(
        {url: body},
        {url: content_type} if content_type else None,
        {url: disposition} if disposition else None,
    ):
        file = file_class(url, **kwargs)
        return file, file.process_file()


def test_subtitle_default_ext_keyword_on_yt_dlp_url_processes_to_vtt():
    url = "https://www.youtube.com/api/timedtext?v=abcdefghijk&lang=ar&fmt=srt"
    sub, filename = _process_download(
        SubtitleFile,
        url,
        sample_path("testsubtitles_ar.srt"),
        language="ar",
        default_ext="srt",
    )
    assert sub.error is None
    assert filename.endswith(".vtt")


@pytest.mark.parametrize(
    "file_class,sample,kwargs,ext",
    [
        (VideoFile, "low_res_sample.webm", {"default_ext": "webm"}, ".webm"),
        (ImageDownloadFile, "thumbnail.jpg", {"default_ext": "jpg"}, ".jpg"),
        (ImageDownloadFile, "thumbnail.jpg", {"default_ext": "JPG"}, ".jpg"),
        (WebVideoFile, "low_res_sample.webm", {"default_ext": "webm"}, ".webm"),
        (
            DownloadFile,
            "thumbnail.png",
            {"default_ext": ".png", "preset": format_presets.AUDIO_THUMBNAIL},
            ".png",
        ),
    ],
)
def test_extensionless_url_is_stored_with_default_ext(file_class, sample, kwargs, ext):
    url = "https://s.example/file?id={}-{}".format(
        file_class.__name__, kwargs["default_ext"]
    )
    file, filename = _process_download(file_class, url, sample_path(sample), **kwargs)
    assert file.error is None
    name = os.path.basename(filename)
    assert name.endswith(ext) and name.count(".") == 1


@pytest.mark.parametrize(
    "file_class,sample,default_ext,kwargs",
    [
        (VideoFile, "sample_audio.mp3", "mp3", {}),
        (WebVideoFile, "sample_audio.mp3", "mp3", {}),
        (DownloadFile, "testsubtitles_ar.srt", "vtt", {}),
        (SubtitleFile, "testsubtitles_ar.srt", "mp4", {"language": "ar"}),
        (
            EPubFile,
            "testdocument.epub",
            "zip",
            {"content_type": "application/epub+zip"},
        ),
    ],
)
def test_rejected_default_ext_keyword_fails_file(
    file_class, sample, default_ext, kwargs
):
    url = "https://s.example/file?id=rejected-{}-{}-{}".format(
        file_class.__name__, default_ext, "content_type" in kwargs
    )
    file, filename = _process_download(
        file_class, url, sample_path(sample), default_ext=default_ext, **kwargs
    )
    assert filename is None
    assert "Incompatible default_ext" in file.error


def test_rejected_default_ext_keyword_fails_cached_download(tmp_path):
    url = "https://s.example/file?id=cached-rejected"
    path = tmp_path / "thumbnail"
    copyfile(sample_path("thumbnail.jpg"), path)
    with fake_download_session({url: path.read_bytes()}):
        for source in (url, str(path)):
            assert ThumbnailFile(source).process_file() is not None
            file = ThumbnailFile(source, default_ext="pdf")
            assert file.process_file() is None
            assert "Incompatible default_ext" in file.error


def _zip_bytes(files):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buffer.getvalue()


@contextmanager
def _fake_html_session(
    url,
    content_type="text/html",
    body=b"<!doctype html><html></html>",
):
    with (
        fake_download_session({url: body}, {url: content_type}),
        patch(
            "ricecooker.utils.pipeline.transfer.render_page",
            side_effect=fake_render_page(),
        ) as render,
    ):
        yield render


@pytest.mark.parametrize("file_class", [DownloadFile, WebVideoFile])
def test_rejected_default_ext_keyword_fails_html_response(file_class):
    url = "https://s.example/subs?id=html-{}".format(file_class.__name__)
    with _fake_html_session(url) as render:
        assert DownloadFile(url).process_file() is not None
        file = file_class(url, default_ext="vtt")
        assert file.process_file() is None
    assert "Incompatible default_ext vtt" in file.error
    assert render.call_count == 1


@pytest.mark.parametrize(
    "file_class,url,kwargs,content_type",
    [
        (
            HTMLZipFile,
            "https://s.example/get?id=html",
            {"default_ext": "html"},
            "text/html",
        ),
        (
            DownloadFile,
            "https://s.example/get?id=xhtml",
            {"default_ext": "xhtml", "preset": format_presets.HTML5_ZIP},
            "application/xhtml+xml",
        ),
        (
            DownloadFile,
            "https://s.example/lesson.html",
            {"default_ext": "vtt", "preset": format_presets.HTML5_ZIP},
            "text/html",
        ),
    ],
)
def test_html_response_renders_despite_default_ext(
    file_class, url, kwargs, content_type
):
    with _fake_html_session(url, content_type):
        file = file_class(url, **kwargs)
        filename = file.process_file()
    assert filename is not None, file.error
    assert filename.endswith(".zip")


@pytest.mark.parametrize(
    "file_class",
    [
        ThumbnailFile,
        AudioFile,
        VideoFile,
        DocumentFile,
        EPubFile,
        BloomPubFile,
        H5PFile,
        WebVideoFile,
    ],
)
def test_html_response_fails_non_html_file_as_incompatible(file_class):
    url = "https://s.example/get?id=norender-{}".format(file_class.__name__)
    with _fake_html_session(url) as render:
        file = file_class(url)
        assert file.process_file() is None
    assert "incompatible" in file.error.lower()
    assert render.call_count == 0


@pytest.mark.parametrize(
    "file_class,url",
    [
        (VideoFile, "https://x.example/page-at-ext/clip.mp4"),
        (AudioFile, "https://x.example/page-at-ext/clip.mp3"),
        (DocumentFile, "https://x.example/page-at-ext/doc.pdf"),
        (ThumbnailFile, "https://x.example/page-at-ext/thumb.png"),
        (EPubFile, "https://x.example/page-at-ext/book.epub"),
        (H5PFile, "https://x.example/page-at-ext/app.h5p"),
        (SubtitleFile, "https://x.example/page-at-ext/subs.vtt"),
    ],
)
@pytest.mark.parametrize("content_type", ["text/html", "application/xhtml+xml"])
def test_html_page_at_file_ext_fails(file_class, url, content_type):
    kwargs = {"language": "en"} if file_class is SubtitleFile else {}
    url += "?type=" + content_type
    body = b"<!doctype html><html><body>Not Found</body></html>"
    with _fake_html_session(url, content_type=content_type, body=body) as render:
        file = file_class(url, **kwargs)
        assert file.process_file() is None
    assert "was answered with an HTML page" in file.error
    assert render.call_count == 0


_PNG_BODIES = pytest.mark.parametrize(
    "body", [_PNG_1x1, [_PNG_1x1[:1], _PNG_1x1[1:]]], ids=["one-chunk", "split-chunks"]
)


@_PNG_BODIES
def test_png_served_as_html_processes_as_thumbnail(body):
    url = "https://site.example/thumb.php?id=1"
    with (
        patch("ricecooker.config.UPDATE", True),
        _fake_html_session(url, "text/html; charset=UTF-8", body),
    ):
        file = ThumbnailFile(url)
        filename = file.process_file()
    assert file.error is None
    assert filename.endswith(".png")


@pytest.mark.parametrize(
    "url",
    [
        "https://site.example/clip.mp4",
        "https://site.example/clip.mp3",
        "https://site.example/clip",
        "https://site.example/clip?id=1",
    ],
)
@pytest.mark.parametrize("file_class", [VideoFile, AudioFile])
@_PNG_BODIES
def test_png_served_as_html_fails_media_file_as_incompatible(file_class, url, body):
    with (
        patch("ricecooker.config.UPDATE", True),
        _fake_html_session(url, body=body) as render,
    ):
        file = file_class(url)
        assert file.process_file() is None
    assert "incompatible" in file.error.lower()
    assert render.call_count == 0


@pytest.fixture
def fresh_pipeline(monkeypatch):
    monkeypatch.setattr(config, "FILE_PIPELINE", FilePipeline())


@pytest.mark.parametrize(
    "file_class,url,body,ext",
    [
        (DownloadFile, "https://site.example/img.php?id=3", _PNG_1x1, ".png"),
        (
            DownloadFile,
            "https://site.example/img.php?id=3",
            [_PNG_1x1[:1], _PNG_1x1[1:]],
            ".png",
        ),
        (
            HTMLZipFile,
            "https://site.example/app.php?id=5",
            _zip_bytes({"index.html": "<html><body>App</body></html>"}),
            ".zip",
        ),
        (DownloadFile, "https://site.example/chart.php?id=3", _XML_SVG, ".svg"),
        (
            DownloadFile,
            "https://site.example/chart.php?id=3",
            b"<!-- chart -->\n" + _SVG,
            ".svg",
        ),
    ],
    ids=["png", "split-png", "zip", "xml-svg", "comment-svg"],
)
@pytest.mark.usefixtures("fresh_pipeline")
def test_binary_served_as_html_downloads(file_class, url, body, ext):
    with (
        patch("ricecooker.config.UPDATE", True),
        _fake_html_session(url, body=body) as render,
    ):
        file = file_class(url)
        filename = file.process_file()
    assert file.error is None
    assert filename.endswith(ext)
    assert render.call_count == 0


@pytest.mark.parametrize(
    "file_class,url",
    [
        (DownloadFile, "https://site.example/img.php?id=3"),
        (HTMLZipFile, "https://site.example/app.php?id=5"),
    ],
)
@pytest.mark.usefixtures("fresh_pipeline")
def test_html_page_at_binary_url_renders(file_class, url):
    with (
        patch("ricecooker.config.UPDATE", True),
        _fake_html_session(url) as render,
    ):
        file = file_class(url)
        filename = file.process_file()
    assert file.error is None
    assert filename.endswith(".zip")
    assert render.call_count == 1


@pytest.mark.parametrize(
    "file_class,sample,default_ext,url,disposition,content_type",
    [
        (
            ImageDownloadFile,
            "thumbnail.jpg",
            "pdf",
            "https://s.example/f.jpg?id=named-path",
            None,
            "image/jpeg",
        ),
        (
            ImageDownloadFile,
            "thumbnail.jpg",
            "pdf",
            "https://s.example/get?id=named-disposition",
            "f.jpg",
            "image/jpeg",
        ),
        (
            VideoFile,
            "low_res_sample.mp4",
            "mp3",
            "https://www.dropbox.com/s/abc123/get?id=named-disposition",
            "f.mp4",
            "video/mp4",
        ),
    ],
)
def test_named_response_ignores_default_ext_keyword(
    file_class, sample, default_ext, url, disposition, content_type
):
    file, filename = _process_download(
        file_class,
        url,
        sample_path(sample),
        default_ext=default_ext,
        content_type=content_type,
        disposition=disposition,
    )
    assert file.error is None
    assert filename.endswith(os.path.splitext(sample)[1])


@pytest.mark.parametrize(
    "file_class,sample,kwargs,ext",
    [
        (
            SubtitleFile,
            "testsubtitles_ar.srt",
            {"language": "ar", "subtitlesformat": "srt", "default_ext": "mp4"},
            ".vtt",
        ),
        (
            DownloadFile,
            "thumbnail.jpg",
            {
                "context": {"ext": "jpg"},
                "default_ext": "srt",
                "preset": format_presets.AUDIO_THUMBNAIL,
            },
            ".jpg",
        ),
    ],
)
def test_declared_ext_ignores_default_ext_keyword(file_class, sample, kwargs, ext):
    url = "https://s.example/get?id=named-{}".format(file_class.__name__)
    file, filename = _process_download(file_class, url, sample_path(sample), **kwargs)
    assert file.error is None
    assert filename.endswith(ext)


def test_base64_image_ignores_default_ext_keyword():
    img = _ExerciseBase64ImageFile(TEST_PNG_BASE64, default_ext="vtt")
    filename = img.process_file()
    assert filename == f"{EXPECTED_PNG_MD5}.png", img.error


def test_extensionless_url_is_stored_with_class_default_ext(valid_h5p):
    url = "https://s.example/file?id=h5p"
    file, filename = _process_download(H5PFile, url, valid_h5p)
    assert file.error is None
    assert filename.endswith(".h5p")


def test_extensionless_subtitle_response_to_download_file_fails_file():
    url = "http://fake/subs?id=1"
    with fake_download_session({url: b"WEBVTT\n"}, {url: "text/vtt"}):
        download = DownloadFile(url)
        assert download.process_file() is None
    assert "no language was given" in download.error


@pytest.mark.parametrize("subtitle_first", [True, False])
def test_subtitle_and_download_file_at_one_url_do_not_share_download(
    subtitle_first,
):
    url = f"http://fake/subs.php?first={subtitle_first}"
    with fake_download_session(
        {url: b"WEBVTT\n\n00:00.000 --> 00:01.000\nHi\n"}, {url: "text/vtt"}
    ):
        sub = SubtitleFile(url, language="en")
        download = DownloadFile(url)
        files = [sub, download] if subtitle_first else [download, sub]
        for f in files:
            f.process_file()
    assert sub.error is None and sub.filename.endswith(".vtt")
    assert download.error is None and download.filename.endswith(".php")


def test_local_subtitle_download_file_without_language_raises(tmp_path):
    path = tmp_path / "subs.srt"
    path.write_bytes(b"1\n00:00:00,000 --> 00:00:01,000\nHi\n")
    with pytest.raises(ValueError, match="Missing required context"):
        DownloadFile(str(path)).process_file()


@pytest.mark.parametrize(
    "mimetype,fmt,suffix",
    [
        ("image/x-ms-bmp", "BMP", ".png"),
        ("image/x-portable-pixmap", "PPM", ".png"),
        ("image/x-targa", "TGA", ".png"),
        ("image/apng", "PNG", ".png"),
        ("image/mpo", "JPEG", ".jpg"),
    ],
)
def test_base64_legacy_image_mimetype_converts_to_uploadable_ext(mimetype, fmt, suffix):
    buf = BytesIO()
    Image.new("RGB", (1, 1)).save(buf, fmt)
    encoding = f"data:{mimetype};base64," + base64.b64encode(buf.getvalue()).decode()
    image = _ExerciseBase64ImageFile(encoding)
    filename = image.process_file()
    assert image.error is None
    assert filename.endswith(suffix)


@pytest.mark.parametrize("mimetype", ["image/emf", "image/wmf"])
def test_thumbnail_served_as_windows_metafile_fails_file(mimetype):
    url = f"https://site.example/thumb.php?type={mimetype}"
    emf_zero_frame = b"\x01\x00\x00\x00" + b"\x00" * 36 + b" EMF" + b"\x00" * 60
    thumbnail = ThumbnailFile(url)

    with fake_download_session({url: emf_zero_frame}, {url: mimetype}):
        assert thumbnail.process_file() is None
    assert thumbnail in config.FAILED_FILES


def test_missing_language_validation():
    """Test validation fails when language is not specified"""
    with pytest.raises(AssertionError) as excinfo:
        SubtitleFile("/path/to/subs.vtt")  # No language specified
    assert "Subtitles must have a language" in str(excinfo.value)


# Zip file validation tests


@pytest.fixture
def valid_zip():
    # Create a temporary zip file with index.html
    fd, path = tempfile.mkstemp(suffix=".zip")
    os.close(fd)

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("index.html", "<html><body>Test</body></html>")

    yield path
    os.unlink(path)


@pytest.fixture
def invalid_zip():
    # Create a temporary zip file without any HTML file
    fd, path = tempfile.mkstemp(suffix=".zip")
    os.close(fd)

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("script.js", "console.log('test');")

    yield path
    os.unlink(path)


@pytest.fixture
def non_index_entry_zip():
    # Create a temporary zip file whose only HTML file is not index.html
    fd, path = tempfile.mkstemp(suffix=".zip")
    os.close(fd)

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("notindex.html", "<html><body>Test</body></html>")

    yield path
    os.unlink(path)


@pytest.fixture
def nested_index_zip():
    # Create a temporary zip file with nested index.html
    fd, path = tempfile.mkstemp(suffix=".zip")
    os.close(fd)

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("folder/index.html", "<html><body>Test</body></html>")

    yield path
    os.unlink(path)


def test_valid_htmlzip_validation(valid_zip):
    html_file = HTMLZipFile(valid_zip)
    html_file.process_file()

    assert html_file.filename is not None
    assert html_file.error is None


def test_invalid_htmlzip_validation(invalid_zip):
    html_file = HTMLZipFile(invalid_zip)
    html_file.process_file()

    assert html_file.filename is None
    assert html_file.error is not None
    assert "no HTML file" in html_file.error


@pytest.mark.parametrize(
    "file_class,name,content",
    [
        (VideoFile, "bad.mp4", b"This is not a valid media file"),
        (VideoFile, "concat.mp4", b"ffconcat version 1.0\nfile 'part1.mp4'\n"),
        (VideoFile, "bad.avi", b"This is not a valid media file"),
        (AudioFile, "bad.mp3", b"This is not a valid media file"),
        (AudioFile, "bad.wav", b"This is not a valid media file"),
        (ThumbnailFile, "bad.png", b"not an image"),
        (ImageDownloadFile, "bad.svg", b"<svg><g></svg>"),
        (
            ImageDownloadFile,
            "bogus.svg",
            b'<?xml version="1.0" encoding="bogus"?><svg/>',
        ),
        (
            ImageDownloadFile,
            "nul.svg",
            b'<?xml version="1.0" encoding="Shift_JIS"?><svg>\x00</svg>',
        ),
        pytest.param(
            VideoFile,
            "mp3.mp4",
            Path(sample_path("sample_audio.mp3")).read_bytes(),
            id="VideoFile-mp3.mp4",
        ),
        pytest.param(
            AudioFile,
            "mp4.mp3",
            Path(sample_path("low_res_sample.mp4")).read_bytes(),
            id="AudioFile-mp4.mp3",
        ),
    ],
)
def test_corrupt_media_error_is_one_line_without_storage_path(
    tmp_path, file_class, name, content
):
    path = tmp_path / name
    path.write_bytes(content)
    media_file = file_class(str(path))

    assert media_file.process_file() is None
    assert media_file.error
    assert "\n" not in media_file.error
    assert os.path.abspath(config.STORAGE_DIRECTORY) not in media_file.error


def test_truncated_utf16_member_left_unchanged(tmp_path):
    other = (
        "<html><body><img src='https://ex.com/a.png'></body></html>".encode("utf-16")
        + b"\n"
    )
    path = tmp_path / "site.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("index.html", "<html><body>Test</body></html>")
        zf.writestr("other.html", other)
    html_file = HTMLZipFile(str(path))
    with fake_download_session({}):
        filename = html_file.process_file()

    assert html_file.error is None
    with zipfile.ZipFile(config.get_storage_path(filename)) as zf:
        assert zf.read("other.html") == other


def _epub_container(encoding="utf-8"):
    return (
        f'<?xml version="1.0" encoding="{encoding}"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )


def _epub_opf(encoding="utf-8", title="x"):
    return (
        f'<?xml version="1.0" encoding="{encoding}"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>{title}</dc:title></metadata>"
        '<manifest><item id="c" href="c.html" media-type="application/xhtml+xml"/></manifest>'
        '<spine><itemref idref="c"/></spine></package>'
    )


def _epub_zip(container, opf=None, chapter=None):
    entries = {"mimetype": "application/epub+zip", "META-INF/container.xml": container}
    if opf is not None:
        entries["content.opf"] = opf
    if chapter is not None:
        entries["c.html"] = chapter
    return _zip_bytes(entries)


@pytest.mark.parametrize(
    "file_class,name,content,reason",
    [
        (HTMLZipFile, "bad.zip", b"not a zip", "not a valid zip archive"),
        (
            HTMLZipFile,
            "empty.zip",
            _zip_bytes({"index.html": "<html><body></body></html>"}),
            "index.html is empty",
        ),
        (
            HTMLZipFile,
            "nohtml.zip",
            _zip_bytes({"a.txt": "x"}),
            "no HTML file was found",
        ),
        (
            H5PFile,
            "bad.h5p",
            _zip_bytes({"content/content.json": "{}"}),
            "h5p.json is missing",
        ),
        (
            EPubFile,
            "bad.epub",
            _zip_bytes({"mimetype": "text/plain"}),
            "mimetype is incorrect",
        ),
        (
            EPubFile,
            "bad.epub",
            _epub_zip(_epub_container("bogus")),
            "container manifest is not well-formed",
        ),
        (
            EPubFile,
            "bad.epub",
            _epub_zip(_epub_container("Shift_JIS")[:-1]),
            "container manifest is not well-formed",
        ),
        (
            EPubFile,
            "bad.epub",
            _epub_zip(_epub_container(), _epub_opf("bogus")),
            "OPF file is not well-formed",
        ),
        (
            BloomPubFile,
            "bad.bloompub",
            _zip_bytes({"meta.json": "{}"}),
            "meta.json missing required fields",
        ),
    ],
    ids=[
        "html5",
        "html5-empty-entry",
        "html5-no-html",
        "h5p",
        "epub",
        "epub-container-unknown-encoding",
        "epub-container-multibyte-malformed",
        "epub-opf-unknown-encoding",
        "bloom",
    ],
)
def test_invalid_archive_error_omits_storage_path(
    tmp_path, file_class, name, content, reason
):
    path = tmp_path / name
    path.write_bytes(content)
    archive_file = file_class(str(path))

    assert archive_file.process_file() is None
    assert reason in archive_file.error
    assert "\n" not in archive_file.error
    assert os.path.abspath(config.STORAGE_DIRECTORY) not in archive_file.error


@pytest.mark.parametrize(
    "encoding,bom",
    [
        ("Shift_JIS", b""),
        ("MS932", b""),
        ("utf8", b""),
        ("utf8", codecs.BOM_UTF8),
        ("ISO-2022-JP", b""),
    ],
    ids=["Shift_JIS", "MS932", "utf8", "utf8-bom", "ISO-2022-JP"],
)
def test_epub_with_multibyte_encoded_xml_processes(tmp_path, encoding, bom):
    path = tmp_path / "multibyte.epub"
    path.write_bytes(
        _epub_zip(
            bom + _epub_container(encoding).encode(encoding),
            bom + _epub_opf(encoding, title="日本語の本").encode(encoding),
            "<html><body><p>hi</p></body></html>",
        )
    )
    epub_file = EPubFile(str(path))

    assert epub_file.process_file() is not None
    assert epub_file.error is None


def test_non_index_entry_htmlzip_validation(non_index_entry_zip):
    # A zip whose only HTML file is not index.html is valid; the entry
    # point is detected and recorded in extra_fields.options.entry.
    html_file = HTMLZipFile(non_index_entry_zip)
    html_file.process_file()

    assert html_file.filename is not None
    assert html_file.error is None


def test_nested_index_htmlzip_validation(nested_index_zip):
    # A zip whose files all live under a common parent directory is
    # denested so that index.html ends up at the root.
    html_file = HTMLZipFile(nested_index_zip)
    html_file.process_file()

    assert html_file.filename is not None
    assert html_file.error is None


@pytest.mark.skip(
    "Currently leaving this disabled as it is not a common use case - and the new validation is too strict for this case"
)
def test_dependency_zip_validation(invalid_zip):
    html_file = HTMLZipFile(invalid_zip, preset=format_presets.HTML5_DEPENDENCY_ZIP)
    html_file.process_file()

    assert html_file.filename is not None
    assert html_file.error is None


# H5P file validation tests


@pytest.fixture
def valid_h5p():
    # Create a temporary h5p file with valid json files
    fd, path = tempfile.mkstemp(suffix=".h5p")
    os.close(fd)

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("h5p.json", '{"valid": "json"}')
        zf.writestr("content/content.json", '{"valid": "content"}')

    yield path
    os.unlink(path)


@pytest.fixture
def missing_h5p_json():
    fd, path = tempfile.mkstemp(suffix=".h5p")
    os.close(fd)

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("content/content.json", '{"valid": "content"}')

    yield path
    os.unlink(path)


@pytest.fixture
def missing_content_json():
    fd, path = tempfile.mkstemp(suffix=".h5p")
    os.close(fd)

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("h5p.json", '{"valid": "json"}')

    yield path
    os.unlink(path)


@pytest.fixture
def malformed_jsons():
    fd, path = tempfile.mkstemp(suffix=".h5p")
    os.close(fd)

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("h5p.json", "{invalid json")
        zf.writestr("content/content.json", "{also invalid")

    yield path
    os.unlink(path)


def test_valid_h5p_validation(valid_h5p):
    h5p_file = H5PFile(valid_h5p)
    h5p_file.process_file()

    assert h5p_file.filename is not None
    assert h5p_file.error is None


def test_missing_h5p_json_validation(missing_h5p_json):
    h5p_file = H5PFile(missing_h5p_json)
    h5p_file.process_file()

    assert h5p_file.filename is None
    assert h5p_file.error is not None
    assert "h5p.json" in h5p_file.error


def test_missing_content_json_validation(missing_content_json):
    h5p_file = H5PFile(missing_content_json)
    h5p_file.process_file()

    assert h5p_file.filename is None
    assert h5p_file.error is not None
    assert "content.json" in h5p_file.error


def test_malformed_json_validation(malformed_jsons):
    h5p_file = H5PFile(malformed_jsons)
    h5p_file.process_file()

    assert h5p_file.filename is None
    assert h5p_file.error is not None
    # The error from zipfile will be about not finding valid JSON files
    # since it won't be able to parse them
    assert any(x in h5p_file.error for x in ["h5p.json", "content.json"])


@pytest.mark.skip(
    "Skipping one-off create_predictable_zip stress test because long running..."
)
def test_create_many_predictable_zip_files(ndirs=8193):
    """
    Regression test for `OSError: [Errno 24] Too many open files` when using
    ricecooker.utils.zip.create_predictable_zip helper method:
    https://github.com/learningequality/ricecooker/issues/185
    Run `ulimit -a` to see the limits for # open files on your system and set ndirs
    to higher number to use this test. Also comment out the @pytest.mark.skip
    """
    zip_paths = []
    for _ in range(0, ndirs):
        inputdir = tempfile.mkdtemp()
        with open(os.path.join(inputdir, "index.html"), "w") as testf:
            testf.write("something something")
        zip_path = create_predictable_zip(inputdir)
        zip_paths.append(zip_path)
    assert len(zip_paths) == ndirs, "wrong number of zip files created"


""" *********** YOUTUBEVIDEOFILE TESTS *********** """


class FakeYoutubeDL:
    fake = None

    def __init__(self, params):
        self.fake.params = params

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def extract_info(self, url, **kwargs):
        if "extract_info" in self.fake.errors:
            raise self.fake.errors["extract_info"]
        return {"id": "fake", "url": url}

    def process_ie_result(self, ie_result, **kwargs):
        if "process_ie_result" in self.fake.errors:
            raise self.fake.errors["process_ie_result"]
        copyfile(sample_path("low_res_sample.mp4"), self.fake.params["outtmpl"])
        return ie_result


@pytest.fixture
def fake_yt_dlp(monkeypatch, mock_session):
    fake = SimpleNamespace(params=None, errors={})
    monkeypatch.setattr(FakeYoutubeDL, "fake", fake)
    mock_session.head.side_effect = mock_session.get.side_effect = ConnectionError(
        "offline"
    )
    monkeypatch.setattr(
        "ricecooker.utils.pipeline.transfer.yt_dlp.YoutubeDL", FakeYoutubeDL
    )
    return fake


@my_vcr.use_cassette
def test_youtubevideo_process_file(youtube_video_dict):
    video_file = YouTubeVideoFile(youtube_id=youtube_video_dict["youtube_id"])
    filename = video_file.process_file()
    assert filename is not None, "Processing YouTubeVideoFile file failed"
    assert filename.endswith(".mp4"), "Wrong extenstion for video"


@pytest.mark.parametrize(
    "useproxy,url",
    [(False, "https://vimeo.com/76979871"), (True, "https://vimeo.com/76979872")],
)
def test_webvideo_downloads_vimeo_with_yt_dlp(fake_yt_dlp, monkeypatch, useproxy, url):
    monkeypatch.setattr(config, "USEPROXY", useproxy)
    video_file = WebVideoFile(url)
    filename = video_file.process_file()
    assert filename is not None, video_file.error
    assert filename.endswith(".mp4")


PLAYLIST_URL = "https://www.youtube.com/playlist?list=PL472BC6F4F2C3ABEF"
VIMEO_SHOWCASE_URL = "https://vimeo.com/showcase/7008490"
# YoutubeTab returns a url result for a watch URL without v=
REDIRECT_URL = "https://www.youtube.com/watch?list=PL472BC6F4F2C3ABEF"
PLAYLIST = {
    "_type": "playlist",
    "id": "PL472BC6F4F2C3ABEF",
    "entries": [{"_type": "url", "url": "https://www.youtube.com/watch?v=aaaaaaaaaaa"}],
}


@pytest.mark.parametrize("useproxy", [False, True], ids=["direct", "proxy"])
@pytest.mark.parametrize(
    "url,results",
    [
        (PLAYLIST_URL, {PLAYLIST_URL: PLAYLIST}),
        (
            REDIRECT_URL,
            {
                REDIRECT_URL: {"_type": "url", "url": PLAYLIST_URL},
                PLAYLIST_URL: PLAYLIST,
            },
        ),
        (VIMEO_SHOWCASE_URL, {VIMEO_SHOWCASE_URL: PLAYLIST}),
    ],
    ids=["playlist", "redirect", "vimeo"],
)
def test_webvideo_playlist_url_fails_before_entries_resolve(
    mock_session, monkeypatch, url, results, useproxy
):
    monkeypatch.setattr(config, "USEPROXY", useproxy)
    monkeypatch.setenv("PROXY_LIST", "proxy.invalid:3128")
    monkeypatch.setattr(proxy, "PROXY_LIST", [])
    mock_session.head.side_effect = mock_session.get.side_effect = ConnectionError(
        "offline"
    )
    monkeypatch.setattr(
        yt_dlp.YoutubeDL, "urlopen", MagicMock(side_effect=ConnectionError("offline"))
    )
    for extractor in (YoutubeTabIE, VimeoAlbumIE):
        monkeypatch.setattr(extractor, "_real_extract", lambda self, u: results[u])
    resolved = []
    monkeypatch.setattr(
        YoutubeIE, "_real_extract", lambda self, u: resolved.append(u) or {}
    )
    video_file = WebVideoFile(url)
    assert video_file.process_file() is None
    assert "playlist" in video_file.error
    assert video_file in config.FAILED_FILES
    assert resolved == []


@pytest.mark.parametrize(
    "method,error",
    [
        ("extract_info", yt_dlp.utils.DownloadError("Video unavailable")),
        ("extract_info", TypeError("extractor bug")),
        (
            "process_ie_result",
            yt_dlp.utils.ExtractorError("Requested format is not available"),
        ),
        ("process_ie_result", TypeError("extractor bug")),
    ],
)
@pytest.mark.parametrize(
    "url", ["https://www.youtube.com/watch?v=unavailable", "https://vimeo.com/76979874"]
)
def test_webvideo_yt_dlp_error_fails_the_file(fake_yt_dlp, url, method, error):
    fake_yt_dlp.errors = {method: error}
    video_file = WebVideoFile(url)
    assert video_file.process_file() is None
    assert str(error) in video_file.error
    assert video_file in config.FAILED_FILES


def test_youtubevideo_download_settings_keep_default_format(fake_yt_dlp):
    YouTubeVideoFile(
        "c00kiefile1", download_settings={"cookiefile": "c.txt"}, maxheight=360
    ).process_file()
    assert fake_yt_dlp.params["cookiefile"] == "c.txt"
    assert "height<=360" in fake_yt_dlp.params.get("format", "")


def test_youtubevideo_download_settings_format_overrides_default(fake_yt_dlp):
    YouTubeVideoFile(
        "userformat1", download_settings={"format": "worst"}, maxheight=360
    ).process_file()
    assert fake_yt_dlp.params["format"] == "worst"


@pytest.mark.parametrize("useproxy", [False, True], ids=["direct", "proxy"])
def test_webvideo_rejected_default_ext_keyword_fails_before_extraction(
    fake_yt_dlp, monkeypatch, useproxy
):
    monkeypatch.setattr(config, "USEPROXY", useproxy)
    monkeypatch.setenv("PROXY_LIST", "proxy.invalid:3128")
    monkeypatch.setattr(proxy, "PROXY_LIST", [])
    fake_yt_dlp.errors = {
        "extract_info": AssertionError("extracted"),
        "process_ie_result": AssertionError("downloaded"),
    }
    video_file = WebVideoFile(
        "https://www.youtube.com/watch?v=abcdefghijk", default_ext="m4a"
    )
    assert video_file.process_file() is None
    assert "Incompatible default_ext" in video_file.error


@pytest.mark.parametrize(
    "url,default_ext",
    [
        ("https://vimeo.com/2", "vtt"),
        ("https://vimeo.com/7", "pdf"),
        ("https://www.youtube.com/watch?v=abcdefghijk", "mp3"),
    ],
)
def test_download_file_rejected_default_ext_keyword_fails_yt_dlp_url(
    fake_yt_dlp, url, default_ext
):
    fake_yt_dlp.errors = {"process_ie_result": AssertionError("downloaded")}
    download_file = DownloadFile(
        url, default_ext=default_ext, preset=format_presets.VIDEO_HIGH_RES
    )
    assert download_file.process_file() is None
    assert "Incompatible default_ext {}".format(default_ext) in download_file.error


def test_webvideo_rejected_default_ext_keyword_fails_cached_download(fake_yt_dlp):
    url = "https://www.youtube.com/watch?v=cachedvideo"
    assert WebVideoFile(url).process_file() is not None
    video_file = WebVideoFile(url, default_ext="m4a")
    assert video_file.process_file() is None
    assert "Incompatible default_ext" in video_file.error


@pytest.mark.parametrize(
    "file_class,url,kwargs",
    [
        (VideoFile, "https://i.imgur.com/A61SaA1.mp4", {}),
        (WebVideoFile, "https://commons.wikimedia.org/wiki/File:Foo.webm", {}),
        (WebVideoFile, "https://vimeo.com/3", {"context": {"ext": "mp4"}}),
        (
            DownloadFile,
            "https://vimeo.com/4",
            {"context": {"ext": "mp4"}, "preset": format_presets.VIDEO_HIGH_RES},
        ),
    ],
)
def test_video_url_with_ext_ignores_rejected_default_ext_keyword(
    fake_yt_dlp, file_class, url, kwargs
):
    video_file = file_class(url, default_ext="mp3", **kwargs)
    filename = video_file.process_file()
    assert filename is not None, video_file.error
    assert filename.endswith(".mp4")


""" *********** SUBTITLEFILE TESTS *********** """


def test_convertible_substitles_ar_srt():
    """
    Basic check that srt --> vtt conversion works.
    """
    local_path = os.path.join("tests", "testcontent", "samples", "testsubtitles_ar.srt")
    assert os.path.exists(local_path)
    subtitle_file = SubtitleFile(local_path, language="ar")
    filename = subtitle_file.process_file()
    assert filename, "converted filename must exist"
    assert filename.endswith(".vtt"), "converted filename must have .vtt extension"
    storage_path = config.get_storage_path(filename)
    with open(storage_path, encoding="utf-8") as converted_vtt:
        filecontents = converted_vtt.read()
        check_words = "لناس على"
        assert check_words in filecontents, "expected words not found in converted subs"


def test_non_utf8_subtitle_converts_in_its_encoding(tmp_path):
    path = tmp_path / "c.srt"
    path.write_bytes("1\n00:00:01,000 --> 00:00:02,000\nCafé\n".encode("cp1252"))

    filename = SubtitleFile(str(path), language="en").process_file()

    assert filename.endswith(".vtt")
    with open(config.get_storage_path(filename), encoding="utf-8") as f:
        assert "Café" in f.read()


_CYRILLIC_WITH_MIXED_WORDS = (
    "Сегодня мы изучаем математику и физику. Учитель объясняет новую тему. " * 4
    + "Мы изучаем гeoметрию на iPadе."
)
# chardet 7.7.0 names MacRoman for this cp1252 text.
_PORTUGUESE_NAMED_MACROMAN = (
    "há of você the for the student that of this em by com was número this "
    "português in e há at class professor that with with that was a for on lesson "
    "em at to of this was at às to to in matemática from em class há que by that "
    "que by ciência"
)
# chardet 7.7.0 names MacRoman above MINIMUM_THRESHOLD for this cp1252 text.
_PORTUGUESE_EDGE_ACCENTS_NAMED_MACROMAN = (
    "the teacher said você está in the class. the student said só às até in the "
    "lesson. it is já há é for this lesson. that was the class with the teacher. "
    "from the student to the teacher at the lesson. "
) * 2


@pytest.mark.parametrize(
    "codec, text, expected",
    [
        pytest.param(
            "cp1252", "«\xa0Ça va\xa0?\xa0»", None, id="low-confidence-legacy"
        ),
        pytest.param(
            "cp1252", "Bienvenue à la classe", None, id="lone-letter-confident-legacy"
        ),
        pytest.param(
            "cp1252", "Isso é bom", None, id="lone-letter-low-confidence-modern"
        ),
        pytest.param("cp1252", "È", None, id="lone-letter-alone"),
        pytest.param(
            "cp1252", "lezione però di", None, id="confident-modern-mixed-word"
        ),
        pytest.param("cp1252", "üç ve", None, id="latin-majority"),
        pytest.param("cp1252", "1990–’95", None, id="two-byte-punctuation"),
        pytest.param("cp1252", "½–¼", None, id="halfwidth-pair"),
        pytest.param("cp1251", "Да.", None, id="short-cyrillic"),
        pytest.param("cp1251", "Я и ты", None, id="cyrillic-recovered"),
        pytest.param(
            "cp1251",
            "Сегодня мы изучаем математику и физику на iPadе.",
            None,
            id="cyrillic-with-latin-word",
        ),
        pytest.param("cp1251", "<i>Я и ты</i>", "Я и ты", id="tagged-cyrillic"),
        pytest.param(
            "cp1251",
            '<font color="yellow">Да</font>',
            "Да",
            id="tagged-short-cyrillic",
        ),
        pytest.param("gbk", "第1课", None, id="short-chinese"),
        pytest.param("gbk", "使用Python编程", None, id="chinese-with-latin-word"),
        pytest.param("cp932", "Webページの作り方", None, id="japanese-with-latin-word"),
        pytest.param("cp874", "ที่นี่", None, id="thai-marks"),
        pytest.param("iso8859-5", "книга учитель", None, id="short-iso8859-5"),
        pytest.param("cp866", "Привет учитель", None, id="short-cp866"),
        pytest.param("cp1252", "für et frère", None, id="short-macroman-guess"),
        pytest.param(
            "cp1252",
            "Aprenda Python™ e Java™ com o professor",
            None,
            id="symbol-macroman-reads-as-letter",
        ),
        pytest.param(
            "mac-roman",
            "Le garçon et la fille étudient à l’école.",
            None,
            id="short-macroman",
        ),
        pytest.param(
            "iso8859-5", _CYRILLIC_WITH_MIXED_WORDS, None, id="long-iso8859-5"
        ),
        pytest.param(
            "mac-cyrillic", _CYRILLIC_WITH_MIXED_WORDS, None, id="long-mac-cyrillic"
        ),
        pytest.param("cp866", _CYRILLIC_WITH_MIXED_WORDS, None, id="long-cp866"),
        pytest.param(
            "mac-roman",
            "Le garçon et la fille étudient à l’école. " * 8,
            None,
            id="mac-roman-fr",
        ),
        pytest.param(
            "mac-roman",
            "Die Schüler lernen heute über die Größe der Fläche. " * 8,
            None,
            id="mac-roman-de",
        ),
        pytest.param(
            "mac-roman",
            "¿Qué día es hoy? El niño también lee la lección de matemáticas "
            "con el señor. " * 6,
            None,
            id="mac-roman-es",
        ),
        # chardet 7.7.0 names MacRoman above MINIMUM_THRESHOLD for this one.
        pytest.param(
            "mac-roman",
            "O aluno do 1 ano estuda a lição n 3 com a professora. " * 30,
            None,
            id="mac-roman-pt-confident",
        ),
        pytest.param(
            "cp1252", _PORTUGUESE_NAMED_MACROMAN, None, id="cp1252-named-macroman"
        ),
        pytest.param(
            "cp1252",
            _PORTUGUESE_EDGE_ACCENTS_NAMED_MACROMAN,
            None,
            id="cp1252-edge-accents-named-macroman",
        ),
        pytest.param("cp1252", "¿Y usted? ¿Y ella?", None, id="cp1252-named-cp949"),
        pytest.param("cp1252", "¿Por si es", None, id="cp1252-inverted-question"),
        pytest.param("utf-16", "The change Δx is small", None, id="utf-16-greek"),
        pytest.param("utf-16", "Esta é a 1ª aula", None, id="utf-16-latin"),
        pytest.param("utf-32", "The cell is 10 µm wide", None, id="utf-32"),
    ],
)
def test_subtitle_converts_in_its_encoding(tmp_path, codec, text, expected):
    path = tmp_path / "c.srt"
    path.write_bytes(
        "1\n00:00:01,000 --> 00:00:02,000\n{}\n".format(text).encode(codec)
    )

    filename = SubtitleFile(str(path), language="en").process_file()

    assert filename.endswith(".vtt")
    with open(config.get_storage_path(filename), encoding="utf-8") as f:
        assert (expected or text) in f.read()


def test_utf8_subtitle_with_bom_converts(tmp_path):
    path = tmp_path / "bom.srt"
    path.write_bytes(b"\xef\xbb\xbf1\n00:00:01,000 --> 00:00:02,000\nCaf\xc3\xa9\n")

    filename = SubtitleFile(str(path), language="en").process_file()

    assert filename.endswith(".vtt")
    with open(config.get_storage_path(filename), encoding="utf-8") as f:
        text = f.read()
    assert "Café" in text
    assert "\ufeff" not in text


def test_undecodable_subtitle_fails_only_that_file(tmp_path):
    path = tmp_path / "c.srt"
    # \x81 is undefined in cp1252.
    path.write_bytes(b"1\n00:00:01,000 --> 00:00:02,000\nCaf\xe9 \x81 cr\xe8me\n")

    subtitle = SubtitleFile(str(path), language="en")

    assert subtitle.process_file() is None
    assert "not readable in" in subtitle.error
    assert subtitle in config.FAILED_FILES


@pytest.mark.parametrize(
    "cue",
    [
        pytest.param(b"\xe9\x81l\xe8ve", id="cp932"),
        pytest.param(b"l\x81\xe0", id="windows-1251"),
        pytest.param(b"cr\xe8m\x81e \xe9l\xe8ve", id="cp932-two-words"),
        pytest.param(
            _PORTUGUESE_NAMED_MACROMAN.encode("cp1252") + b" \x81", id="mac-roman"
        ),
        pytest.param(
            _PORTUGUESE_EDGE_ACCENTS_NAMED_MACROMAN.encode("cp1252") + b" \x81",
            id="mac-roman-edge-accents",
        ),
        pytest.param(
            "to in “quoted” student that".encode("cp1252") + b"\x81",
            id="mac-roman-curly-quotes",
        ),
        pytest.param(
            "Aprenda Python™ e Java™ com o professor".encode("cp1252") + b"\x81",
            id="mac-roman-symbol-as-letter",
        ),
    ],
)
def test_undecodable_subtitle_misread_as_legacy_fails(tmp_path, cue):
    path = tmp_path / "c.srt"
    path.write_bytes(b"1\n00:00:01,000 --> 00:00:02,000\n" + cue + b"\n")

    subtitle = SubtitleFile(str(path), language="en")

    assert subtitle.process_file() is None
    assert "not readable in" in subtitle.error


def test_multi_language_subtitle_converts_each_language(tmp_path):
    path = tmp_path / "a.sami"
    path.write_text(
        '<SAMI><HEAD><STYLE TYPE="text/css"><!-- '
        ".ENCC {Name: English; lang: en;} .FRCC {Name: French; lang: fr;} "
        "--></STYLE></HEAD><BODY><SYNC Start=1000>"
        "<P Class=ENCC>Hello<P Class=FRCC>Bonjour</BODY></SAMI>"
    )
    SubtitleFile(str(path), language="en").process_file()

    filename = SubtitleFile(str(path), language="fr").process_file()

    with open(config.get_storage_path(filename), encoding="utf-8") as f:
        assert "Bonjour" in f.read()


_TTML = '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>{}</div></body></tt>'
_SAMI = '<SAMI><HEAD><STYLE TYPE="text/css"><!-- {} --></STYLE></HEAD><BODY><SYNC Start=0><P Class=ENUSCC>x</SAMI>'


def test_ttml_subtitle_quoting_webvtt_converts(tmp_path):
    path = tmp_path / "w.ttml"
    path.write_text(
        _TTML.format('<p begin="00:00:01.000" end="00:00:02.000">Save as WEBVTT</p>'),
        encoding="utf-8",
    )

    subtitle = SubtitleFile(str(path), language="en")
    filename = subtitle.process_file()

    assert subtitle.error is None
    with open(config.get_storage_path(filename), encoding="utf-8") as f:
        assert "Save as WEBVTT" in f.read()


@pytest.mark.parametrize(
    "name, contents",
    [
        ("b.srt", "1\n00:00 --> junk\n"),
        ("b.srt", "1\n"),
        ("b.srt", "1\naa:bb:cc,ddd --> 00:00:02,000\nx\n"),
        ("b.sami", _SAMI.format("P {margin: 0} .ENUSCC {Name: English; lang: en US;}")),
        (
            "b.sami",
            _SAMI.format("P {color: foo;} .ENUSCC {Name: English; lang: en-US;}"),
        ),
        ("b.dfxp", _TTML.format('<p begin="junk" end="x">x</p>')),
        ("b.dfxp", _TTML.format('<p begin="00:00:01.000">x</p>')),
        ("b.dfxp", _TTML.format('<p begin="10000000t" end="20000000t">x</p>')),
        ("b.sami", "<SAMI><BODY><SYNC Start=1e400><P>x</SAMI>"),
        (
            "b.sami",
            _SAMI.format("P {margin-le@t: 1pt;} .ENUSCC {Name: English; lang: en-US;}"),
        ),
        (
            "b.dfxp",
            _TTML.format(
                '<p begin="00:00:01.000" end="00:00:02.000">{}x{}</p>'.format(
                    "<span>" * sys.getrecursionlimit(),
                    "</span>" * sys.getrecursionlimit(),
                )
            ),
        ),
    ],
    ids=[
        "issue-srt",
        "srt-cue-number-only",
        "srt-bad-timestamp",
        "sami-bad-lang-selector",
        "sami-bad-css-color",
        "dfxp-bad-begin",
        "dfxp-no-end",
        "dfxp-tick-offset",
        "sami-infinite-start",
        "sami-css-typeerror",
        "dfxp-deep-nesting",
    ],
)
def test_malformed_subtitle_fails_only_that_file(tmp_path, name, contents):
    path = tmp_path / name
    path.write_text(contents)

    subtitle = SubtitleFile(str(path), language="en")

    assert subtitle.process_file() is None
    assert subtitle.error
    assert subtitle in config.FAILED_FILES


@pytest.fixture
def bad_subtitles_file():
    local_path = os.path.join("tests", "testcontent", "generated", "unconvetible.sub")
    if not os.path.exists(local_path):
        with open(local_path, "wb") as f:
            f.write(b"this is an invalid subtitle file that cant be converted.")
            f.flush()
    else:
        f = open(local_path, "rb")
        f.close()
    return f  # returns a closed file descriptor which we use for name attribute


def test_bad_subtitles_raises(bad_subtitles_file):
    subs_file = SubtitleFile(bad_subtitles_file.name, language="en")
    assert subs_file.process_file() is None


PRESSURECOOKER_SUBS_FIXTURES = [
    {
        "srcfilename": "basic.srt",
        "subtitlesformat": "srt",
        "language": languages.getlang("ar"),
        "check_words": "البعض أكثر",
    },
    {
        "srcfilename": "encapsulated.sami",
        "subtitlesformat": "sami",
        "language": "en",
        "check_words": "we have this vision of Einstein",
    },
    {
        "srcfilename": "basic.vtt",
        "subtitlesformat": "vtt",
        "language": "ar",
        "check_words": "البعض أكثر",
    },
    {
        "srcfilename": "encapsulated.vtt",
        "subtitlesformat": "vtt",
        "language": "en",
        "check_words": "we have this vision of Einstein",
    },
]


def resolve_fixture_files(fixtures_list):
    """
    Resolve the committed subtitle test files and return as list of fixture dicts.
    """
    fixtures = []
    for fixture in fixtures_list:
        fixture["localpath"] = sample_path("subtitles", fixture["srcfilename"])
        fixtures.append(fixture)
    return fixtures


@pytest.fixture
def pressurecooker_test_files():
    """
    Resolve all the subtitles test files and return as list of fixture dicts.
    """
    return resolve_fixture_files(PRESSURECOOKER_SUBS_FIXTURES)


def test_convertible_subtitles_from_pressurecooker(pressurecooker_test_files):
    """
    Try to load all the test files used in pressurecooker as ricecooker `SubtitleFile`s.
    All subs have the appropriate extension so no need to specify `subtitlesformat`.
    """
    for fixture in pressurecooker_test_files:
        localpath = fixture["localpath"]
        assert os.path.exists(localpath), "Error mising local test file " + localpath
        subtitle_file = SubtitleFile(localpath, language=fixture["language"])
        filename = subtitle_file.process_file()
        assert filename, "converted filename must exist"
        assert filename.endswith(".vtt"), "converted filename must have .vtt extension"
        storage_path = config.get_storage_path(filename)
        with open(storage_path, encoding="utf-8") as converted_vtt:
            filecontents = converted_vtt.read()
            assert fixture["check_words"] in filecontents, (
                "missing check_words in converted subs"
            )


def test_convertible_substitles_ar_ttml():
    """
    Regression test to make sure correct lang_code is detected from .ttml data.
    """
    local_path = os.path.abspath(
        os.path.join(
            os.path.dirname(__file__),
            "testcontent",
            "samples",
            "testsubtitles_ar.ttml",
        )
    )

    assert os.path.exists(local_path)
    subtitle_file = SubtitleFile(local_path, language="ar")
    filename = subtitle_file.process_file()
    assert filename, "converted filename must exist"
    assert filename.endswith(".vtt"), "converted filename must have .vtt extension"


def test_convertible_subtitles_noext_subtitlesformat():
    """
    Check that we handle correctly cases when path doesn't contain extension.
    """
    local_path = os.path.abspath(
        os.path.join(
            os.path.dirname(__file__),
            "testcontent",
            "samples",
            "testsubtitles_ar.ttml",
        )
    )
    assert os.path.exists(local_path)
    local_path_no_ext = local_path.replace(".ttml", "")
    copyfile(local_path, local_path_no_ext)
    assert os.path.exists(local_path_no_ext)
    try:
        subtitle_file = SubtitleFile(
            local_path_no_ext,
            language="ar",
            subtitlesformat="ttml",  # settting subtitlesformat becaue no ext
        )
        filename = subtitle_file.process_file()
        assert filename, "converted filename must exist"
        assert filename.endswith(".vtt"), "converted filename must have .vtt extension"
    finally:
        os.remove(local_path_no_ext)


def test_convertible_substitles_weirdext_subtitlesformat():
    """
    Check that we handle cases when ext cannot be guessed from URL or localpath.
    Passing `subtitlesformat` allows chef authors to manually specify subs format.
    """
    # Create a temporary file copy without extension
    source_path = os.path.join(
        os.path.dirname(__file__), "testcontent", "samples", "testsubtitles_ar.srt"
    )
    temp_file = tempfile.NamedTemporaryFile(suffix="", delete=False)
    temp_file.close()

    try:
        copyfile(source_path, temp_file.name)

        subtitle_file = SubtitleFile(
            temp_file.name,
            language="ar",
            subtitlesformat="srt",  # set subtitlesformat when can't inferr ext form url
        )
        filename = subtitle_file.process_file()
        assert filename, "converted filename must exist"
        assert filename.endswith(".vtt"), "converted filename must have .vtt extension"
        storage_path = config.get_storage_path(filename)
        with open(storage_path, encoding="utf-8") as converted_vtt:
            filecontents = converted_vtt.read()
            assert "لناس على" in filecontents, "missing check words in converted subs"
    finally:
        # Clean up temporary file
        if os.path.exists(temp_file.name):
            os.remove(temp_file.name)


@pytest.fixture
def subtitle_server():
    bodies = {
        "/getsub.php": sample_path("subtitles", "basic.srt"),
        "/subs.json": sample_path("subtitles", "basic.srt"),
        "/captions/lecture1.mp4": sample_path("subtitles", "basic.srt"),
        "/subs.vtt": sample_path("subtitles", "basic.vtt"),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self._respond(send_body=False)

        def do_GET(self):
            self._respond(send_body=True)

        def _respond(self, send_body):
            with open(bodies[urlparse(self.path).path], "rb") as fh:
                body = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=UTF-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if send_body:
                self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    "url_path", ["/getsub.php?id=5", "/subs.json", "/captions/lecture1.mp4?lang=en"]
)
def test_subtitlesformat_is_fallback_for_unknown_url_extension(
    subtitle_server, url_path
):
    subtitle_file = SubtitleFile(
        f"{subtitle_server}{url_path}", language="en", subtitlesformat="srt"
    )
    filename = subtitle_file.process_file()

    assert filename.endswith(".vtt"), subtitle_file.error
    with open(config.get_storage_path(filename), encoding="utf-8") as fh:
        assert "البعض أكثر" in fh.read()


def test_url_subtitle_type_beats_subtitlesformat(subtitle_server):
    subtitle_file = SubtitleFile(
        f"{subtitle_server}/subs.vtt", language="en", subtitlesformat="srt"
    )
    filename = subtitle_file.process_file()

    assert filename.endswith(".vtt"), subtitle_file.error
    with open(config.get_storage_path(filename), encoding="utf-8") as fh:
        assert "أمضيت ما يقرب من العقدين" in fh.read()


def test_subtitle_file_uses_chef_pipeline(monkeypatch):
    class ChefSubtitleHandler(FileHandler):
        def should_handle(self, path, context=None):
            return path.startswith("chef-subs://")

        def handle_file(self, path):
            with self.write_file(file_formats.SRT) as fh:
                with open(sample_path("subtitles", "basic.srt"), "rb") as src:
                    fh.write(src.read())

    download_stage = DownloadStageHandler(
        children=[ChefSubtitleHandler()]
        + [handler() for handler in DownloadStageHandler.DEFAULT_CHILDREN]
    )
    pipeline = FilePipeline(
        children=[
            download_stage,
            ConversionStageHandler(),
            ExtractMetadataStageHandler(),
        ]
    )
    monkeypatch.setattr(config, "FILE_PIPELINE", pipeline)

    subtitle_file = SubtitleFile("chef-subs://lecture1", language="en")
    filename = subtitle_file.process_file()

    assert filename.endswith(".vtt"), subtitle_file.error
    with open(config.get_storage_path(filename), encoding="utf-8") as fh:
        assert "البعض أكثر" in fh.read()


def test_pipeline_output_without_extension_fails_the_file(monkeypatch):
    class ExtensionlessHandler(FileHandler):
        def should_handle(self, path, context=None):
            return path.startswith("drive-like://")

        def handle_file(self, path):
            with self.write_file("") as fh:
                fh.write(b"%PDF-1.4")

    pipeline = FilePipeline(
        children=[
            DownloadStageHandler(children=[ExtensionlessHandler()]),
            ConversionStageHandler(),
            ExtractMetadataStageHandler(),
        ]
    )
    monkeypatch.setattr(config, "FILE_PIPELINE", pipeline)

    document = DocumentFile("drive-like://worksheet")

    assert document.process_file() is None
    assert "incompatible with DocumentFile" in document.error
    assert document in config.FAILED_FILES


# Tests for Base64 image files


def create_test_image(format="PNG", size=(1, 1), color="black"):
    """Create a test image and return its base64 encoding and MD5 hash"""
    img = Image.new("RGB", size, color=color)

    # Save to bytes buffer and get MD5
    buffer = BytesIO()
    img.save(buffer, format=format)
    raw_bytes = buffer.getvalue()
    md5 = hashlib.md5(raw_bytes).hexdigest()

    # Convert to base64 with data URI scheme
    b64 = base64.b64encode(raw_bytes).decode("utf-8")
    data_uri = f"data:image/{format.lower()};base64,{b64}"

    return data_uri, md5


# Generate test image data
TEST_PNG_BASE64, EXPECTED_PNG_MD5 = create_test_image(format="PNG")
TEST_JPG_BASE64, EXPECTED_JPG_MD5 = create_test_image(format="JPEG")


def test_png_hash():
    """Test that a base64 PNG gets converted correctly"""
    img = _ExerciseBase64ImageFile(TEST_PNG_BASE64)
    filename = img.process_file()
    assert filename == f"{EXPECTED_PNG_MD5}.png"


def test_jpeg_hash():
    """Test that a base64 JPEG gets converted correctly"""
    img = _ExerciseBase64ImageFile(TEST_JPG_BASE64)
    filename = img.process_file()
    assert filename == f"{EXPECTED_JPG_MD5}.jpg"


def test_invalid_base64():
    """Test handling of invalid base64 encoding"""
    invalid_data = "data:image/png;base64,THIS_IS_NOT_VALID_BASE64!@#$"
    img = Base64ImageFile(encoding=invalid_data)
    filename = img.process_file()
    assert filename is None
    assert img.error is not None
    assert img in config.FAILED_FILES


def test_wrong_header():
    """Test handling of base64 data with invalid header"""
    # Valid base64 but wrong header
    wrong_header = "data:text/plain;base64," + TEST_PNG_BASE64.split("base64,")[1]
    img = Base64ImageFile(encoding=wrong_header)
    filename = img.process_file()
    assert filename is None
    assert img.error is not None
    assert img in config.FAILED_FILES


def test_non_image_data():
    """Test handling of base64 data that isn't an image"""
    # Valid base64 of non-image data
    text_bytes = b"This is not an image"
    b64_text = base64.b64encode(text_bytes).decode("utf-8")
    data_uri = f"data:image/png;base64,{b64_text}"

    img = Base64ImageFile(encoding=data_uri)
    filename = img.process_file()
    assert filename is None
    assert img.error is not None
    assert img in config.FAILED_FILES


def test_caching():
    """Test that converted files are properly cached"""
    # First conversion
    img1 = _ExerciseBase64ImageFile(TEST_PNG_BASE64)
    filename1 = img1.process_file()

    # Second conversion of same content
    img2 = _ExerciseBase64ImageFile(TEST_PNG_BASE64)
    filename2 = img2.process_file()

    # Should return same filename
    assert filename1 == filename2
    assert filename1 == f"{EXPECTED_PNG_MD5}.png"

    # Key encoding tests
    def test_missing_header():
        """Test handling of base64 without required data URI header"""
        # Just the base64 part without header
        raw_base64 = TEST_PNG_BASE64.split("base64,")[1]
        img = Base64ImageFile(encoding=raw_base64)
        filename = img.process_file()
        assert filename is None
        assert img.error is not None
        assert img in config.FAILED_FILES


def test_different_images():
    """Test that different images get different hashes"""
    # Create two different test images
    base64_1, md5_1 = create_test_image(size=(1, 1), color="black")
    base64_2, md5_2 = create_test_image(size=(1, 1), color="white")

    img1 = Base64ImageFile(encoding=base64_1)
    img2 = Base64ImageFile(encoding=base64_2)

    assert img1.process_file() != img2.process_file()


def _assert_processes_to_letterboxed_png(file):
    filename = file.process_file()
    assert filename, file.error
    path = config.get_storage_path(filename)
    assert_letterboxed_png(path)


def test_base64_image_file_is_letterboxed_png():
    data_uri, _ = create_test_image(size=(300, 800), color="red")
    _assert_processes_to_letterboxed_png(Base64ImageFile(data_uri))


def test_base64_svg_thumbnail_is_rejected():
    data_uri = "data:image/svg+xml;base64," + base64.b64encode(_SVG).decode()
    thumbnail = Base64ImageFile(data_uri)

    assert thumbnail.process_file() is None
    assert thumbnail in config.FAILED_FILES


# Tests for Graphie files


# Sample SVG and JSON content for tests
SAMPLE_SVG = """<?xml version="1.0" encoding="UTF-8"?>
<svg width="100" height="100" xmlns="http://www.w3.org/2000/svg">
    <rect width="100" height="100" fill="blue"/>
</svg>"""

SAMPLE_JSON = """{
    "version": 0.1,
    "elements": {
        "rect1": {"type": "rect", "x": 0, "y": 0, "width": 100, "height": 100}
    }
}"""


@pytest.fixture
def mock_download_session():
    """Mock the download session to return appropriate content for SVG and JSON requests"""
    with patch("ricecooker.config.DOWNLOAD_SESSION") as mock_session:
        mock_response = MagicMock()
        mock_response.headers = {}

        def iter_content(chunk_size=None):
            content = None
            if mock_response.url.endswith(".svg"):
                content = SAMPLE_SVG.encode("utf-8")
            elif mock_response.url.endswith("-data.json"):
                content = SAMPLE_JSON.encode("utf-8")
            else:
                raise Exception(f"Unexpected URL pattern: {mock_response.url}")

            if chunk_size is None:
                yield content
                return

            # Yield content in chunks of specified size
            for i in range(0, len(content), chunk_size):
                yield content[i : i + chunk_size]

        mock_response.iter_content.side_effect = iter_content
        mock_response.__iter__.side_effect = iter_content

        def get_content(url, stream=True):
            # Track requested URL path since iter_content needs it
            mock_response.url = url
            return mock_response

        mock_session.get.side_effect = get_content
        yield mock_session


def test_graphie_url_processing(mock_download_session):
    """Test processing of web+graphie:// URLs"""
    path = "https://example.com/graphie/test-graph"
    graphie = _ExerciseGraphieFile(path, "en")
    filename = graphie.process_file()

    assert filename is not None

    # Verify correct URLs were requested
    calls = mock_download_session.get.call_args_list
    assert len(calls) == 2
    assert calls[0][0][0] == "https://example.com/graphie/test-graph.svg"
    assert calls[1][0][0] == "https://example.com/graphie/test-graph-data.json"


def test_graphie_content_combination(mock_download_session):
    """Test that SVG and JSON content are properly combined"""
    path = "https://example.com/graphie/test-graph"
    graphie = _ExerciseGraphieFile(path, "en")
    filename = graphie.process_file()

    assert filename is not None

    # Read generated file and verify contents
    with open(config.get_storage_path(filename), "rb") as f:
        content = f.read()

    # Split on delimiter and verify parts
    svg_part, json_part = content.split(GRAPHIE_DELIMITER.encode("utf-8"))

    assert svg_part.decode("utf-8").strip() == SAMPLE_SVG.strip()
    assert json_part.decode("utf-8").strip() == SAMPLE_JSON.strip()


def test_graphie_download_failure(mock_download_session):
    """Test handling of download failures"""
    mock_download_session.get.side_effect = HTTPError("Download failed")

    path = "https://error.com/graphie/test-graph"
    graphie = _ExerciseGraphieFile(path, "en")
    filename = graphie.process_file()

    assert filename is None
    assert graphie in config.FAILED_FILES


def test_graphie_get_replacement_str():
    """Test get_replacement_str with https URLs"""
    path = "https://site.com/content/graph-name"
    graphie = _ExerciseGraphieFile(path, "en")
    # The replacement string should be the base filename without https:// prefix
    assert graphie.get_replacement_str() == "graph-name"


def test_graphie_original_filename():
    """Test extraction of original filename from https URLs"""
    path = "https://site.com/content/graph-name"
    graphie = _ExerciseGraphieFile(path, "en")
    assert graphie.original_filename == "graph-name"


def test_graphie_caching(mock_download_session):
    """Test caching of downloaded graphie files"""
    # Use different path to other tests to avoid cache hits
    path = "https://exemple.com/graphie/test-graph"

    # First run
    graphie1 = _ExerciseGraphieFile(path, "en")
    filename1 = graphie1.process_file()
    assert filename1 is not None

    # Second run - should use cached file
    graphie2 = _ExerciseGraphieFile(path, "en")
    filename2 = graphie2.process_file()

    assert filename1 == filename2
    # Verify downloads only happened once
    assert mock_download_session.get.call_count == 2  # Once for SVG, once for JSON


# Tests to ensure that cache keys remains stable as we update ricecooker code


def test_video_compression_cache_keys_with_settings(
    mock_filecache, video_file, video_filename
):
    """Test cache key generation for video compression with custom settings"""
    path = video_file.path
    video = VideoFile(path, ffmpeg_settings={"max_height": 480, "crf": 28})
    video.process_file()

    # Verify exact cache keys generated
    expected_keys = {
        f"DOWNLOAD:{path}",
        f"COMPRESSED: {video_filename} [('crf', 28), ('max_height', 480)]",
    }
    # We only assert that the above keys are in the cache
    # as the key for the EXTRACT_METADATA step will depend on the exact hash
    # of the video compression - which is not stable across invocations of ffmpeg
    # on different software.
    assert set(mock_filecache.cache.keys()) > expected_keys


def test_video_compression_cache_keys_no_settings(
    mock_filecache, video_file, video_filename
):
    """Test cache key generation for video compression without settings"""
    path = video_file.path
    video = VideoFile(path)
    video.process_file()

    expected_keys = {
        f"DOWNLOAD:{path}",
        f"COMPRESSED: {video_filename}  (default compression)",
    }
    # We only assert that the above keys are in the cache
    # as the key for the EXTRACT_METADATA step will depend on the exact hash
    # of the video compression - which is not stable across invocations of ffmpeg
    # on different software.
    assert set(mock_filecache.cache.keys()) > expected_keys


def test_audio_compression_cache_keys_with_settings(
    mock_filecache, audio_file, audio_filename
):
    """Test cache key generation for audio compression with custom settings"""
    path = audio_file.path
    audio = AudioFile(path, ffmpeg_settings={"bit_rate": 32})
    audio.process_file()

    expected_keys = {
        f"DOWNLOAD:{path}",
        f"COMPRESSED: {audio_filename} [('bit_rate', 32)]",
    }
    # We only assert that the above keys are in the cache
    # as the key for the EXTRACT_METADATA step will depend on the exact hash
    # of the video compression - which is not stable across invocations of ffmpeg
    # on different software.
    assert set(mock_filecache.cache.keys()) > expected_keys


def test_audio_compression_cache_keys_no_settings(
    mock_filecache, audio_file, audio_filename
):
    """Test cache key generation for audio compression without settings"""
    path = audio_file.path
    audio = AudioFile(path)
    audio.process_file()

    expected_keys = {
        f"DOWNLOAD:{path}",
        f"COMPRESSED: {audio_filename}  (default compression)",
    }
    # We only assert that the above keys are in the cache
    # as the key for the EXTRACT_METADATA step will depend on the exact hash
    # of the video compression - which is not stable across invocations of ffmpeg
    # on different software.
    assert set(mock_filecache.cache.keys()) > expected_keys


# Assuming document_file is a fixture from conftest.py that provides a DocumentFile object
def test_pdf_validation_handler_valid_pdf(document_file):
    """
    Test that PDFValidationHandler does not raise an exception for a valid PDF.
    """
    handler = PDFValidationHandler()
    try:
        handler.execute(document_file.path)
    except InvalidFileException:
        pytest.fail(
            "PDFValidationHandler raised InvalidFileException unexpectedly for a valid PDF."
        )


def test_pdf_validation_handler_invalid_pdf():
    """
    Test that PDFValidationHandler raises an InvalidFileException for an invalid PDF.
    """
    handler = PDFValidationHandler()
    broken_pdf_path = os.path.join(
        os.path.dirname(__file__), "testcontent", "samples", "broken.pdf"
    )
    # Ensure the broken PDF file actually exists for the test
    if not os.path.exists(broken_pdf_path):
        # Create a dummy broken PDF file if it doesn't exist.
        with open(broken_pdf_path, "w") as f:
            f.write("This is definitely not a PDF.")

    with pytest.raises(InvalidFileException):
        handler.execute(broken_pdf_path)


def test_pdf_validation_handler_empty_pdf(tmpdir):
    """
    Test that PDFValidationHandler raises an InvalidFileException for a PDF with no pages.
    """
    handler = PDFValidationHandler()
    empty_pdf_path = os.path.join(str(tmpdir), "empty.pdf")

    writer = PdfWriter()
    with open(empty_pdf_path, "wb") as f:
        writer.write(f)

    with pytest.raises(InvalidFileException, match="^PDF has no pages$"):
        handler.execute(empty_pdf_path)


@pytest.mark.parametrize(
    "name", ["aes128_owner_password.pdf", "aes256_owner_password.pdf"]
)
def test_owner_password_pdf_passes_validation(name):
    pdf = DocumentFile(sample_path(name))
    assert pdf.process_file().endswith(".pdf")
    assert pdf not in config.FAILED_FILES


@pytest.mark.parametrize("name", ["aes128_user_password.pdf", "zlib_error.pdf"])
def test_unreadable_pdf_fails_only_that_file(name):
    pdf = DocumentFile(sample_path(name))
    assert pdf.process_file() is None
    assert pdf in config.FAILED_FILES
    assert pdf.error.startswith("PDF did not pass validation: ")
    assert "\n" not in pdf.error
    assert os.path.abspath(config.STORAGE_DIRECTORY) not in pdf.error


@pytest.mark.skipif(sys.platform == "win32", reason="shell-script pdfinfo stub")
def test_pdf_validation_timeout_fails_only_that_file(monkeypatch, tmp_path):
    stub = tmp_path / "pdfinfo"
    stub.write_text("#!/bin/sh\nexec sleep 30\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(PDFValidationHandler, "TIMEOUT", 1)
    monkeypatch.setattr(config, "UPDATE", True)

    pdf = DocumentFile(sample_path("aes128_owner_password.pdf"))

    assert pdf.process_file() is None
    assert pdf in config.FAILED_FILES
    assert "timed out" in pdf.error


def test_pdf_validation_requires_poppler(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "UPDATE", True)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(PDFInfoNotInstalledError):
        DocumentFile(sample_path("aes128_owner_password.pdf")).process_file()


def test_subtitle_cache_keys_with_format(mock_filecache, subtitle_file):
    """Test cache key generation for subtitle processing with format specified"""
    path = subtitle_file.path
    sub = SubtitleFile(
        path,
        language="en",
    )
    sub.process_file()

    expected_keys = {
        f"DOWNLOAD:{path}",
        f"CONVERT:{sub.filename}:language=en",
        f"EXTRACT_METADATA:{sub.filename}",
    }
    assert set(mock_filecache.cache.keys()) == expected_keys


def test_html5_zip_cache_keys(mock_filecache, html_file, html_filename):
    """Test cache key generation for HTML5 zip processing.

    The fixture inlines two ``data:image/gif`` assets, which CONVERT now
    explodes into real files (issue #691). So the zip spine (DOWNLOAD →
    CONVERT → EXTRACT_METADATA) is joined by a CONVERT key for each exploded
    gif. CONVERT rewrites the archive, so its input filename is the downloaded
    zip (``html_filename``) while EXTRACT runs on the rewritten zip.
    """
    path = html_file.path
    html = HTMLZipFile(path)
    html.process_file()

    keys = set(mock_filecache.cache.keys())
    assert f"DOWNLOAD:{path}" in keys
    assert f"CONVERT:{html_filename}" in keys
    assert f"EXTRACT_METADATA:{html.filename}" in keys
    gif_convert_keys = {
        k for k in keys if k.startswith("CONVERT:") and k.endswith(".gif")
    }
    assert len(gif_convert_keys) == 2


def test_base64_image_cache_keys(mock_filecache):
    """Test cache key generation for base64 image processing"""
    img_data = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="

    img = Base64ImageFile(img_data)
    img.process_file()

    # Hash of the base64 content
    content_hash = "8e49fd838705faf3665e6f1ec22b0e3f"  # example hash
    decoded_hash = hashlib.md5(base64.b64decode(img_data.split(",")[1])).hexdigest()
    expected_keys = {
        f"ENCODED: {content_hash} (base64 encoded)",
        f"CONVERT:{decoded_hash}.png:400x225:fit",
    }
    assert set(mock_filecache.cache.keys()) == expected_keys


# StudioFile tests - regression test for constructor ordering bug


def test_studiofile_initialization():
    """Test that StudioFile initializes correctly with proper constructor ordering"""
    checksum = "abc123def456"
    ext = "mp4"
    preset = format_presets.VIDEO_HIGH_RES

    studio_file = StudioFile(checksum=checksum, ext=ext, preset=preset)

    # Verify basic properties are set correctly
    assert studio_file.filename == f"{checksum}.{ext}"
    assert studio_file.get_preset() == preset
    assert studio_file.skip_upload is True
    assert studio_file.is_primary is False
    assert studio_file._validated is False


def test_studiofile_with_primary():
    """Test StudioFile initialization with is_primary=True"""
    checksum = "def789ghi012"
    ext = "pdf"
    preset = format_presets.DOCUMENT

    studio_file = StudioFile(checksum=checksum, ext=ext, preset=preset, is_primary=True)

    assert studio_file.filename == f"{checksum}.{ext}"
    assert studio_file.is_primary is True


@patch("ricecooker.config.get_storage_url")
def test_studiofile_validation_success(mock_get_storage_url):
    """Test that StudioFile validation works when file exists on remote"""
    checksum = "valid123hash456"
    ext = "mp3"
    preset = format_presets.AUDIO

    # Mock successful HEAD request
    with patch("ricecooker.config.DOWNLOAD_SESSION") as mock_session:
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_session.head.return_value = mock_response
        mock_get_storage_url.return_value = (
            f"https://storage.example.com/{checksum}.{ext}"
        )

        studio_file = StudioFile(checksum=checksum, ext=ext, preset=preset)
        studio_file.validate()  # Should not raise exception

        assert studio_file._validated is True
        mock_session.head.assert_called_once()
        mock_get_storage_url.assert_called_with(f"{checksum}.{ext}")


@patch("ricecooker.config.get_storage_url")
def test_studiofile_validation_failure(mock_get_storage_url):
    """Test that StudioFile validation fails when file doesn't exist on remote"""
    checksum = "missing123hash456"
    ext = "png"
    preset = format_presets.EXERCISE_IMAGE

    # Mock failed HEAD request
    with patch("ricecooker.config.DOWNLOAD_SESSION") as mock_session:
        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = HTTPError("404 Not Found")
        mock_session.head.return_value = mock_response
        mock_get_storage_url.return_value = (
            f"https://storage.example.com/{checksum}.{ext}"
        )

        studio_file = StudioFile(checksum=checksum, ext=ext, preset=preset)

        with pytest.raises(ValueError) as excinfo:
            studio_file.validate()

        assert "Could not find remote file" in str(excinfo.value)
        assert f"{checksum}.{ext}" in str(excinfo.value)
        assert studio_file._validated is False


def test_studiofile_str_representation():
    """Test StudioFile string representation"""
    checksum = "str123test456"
    ext = "zip"
    preset = format_presets.HTML5_ZIP

    studio_file = StudioFile(checksum=checksum, ext=ext, preset=preset)

    assert str(studio_file) == f"{checksum}.{ext}"
