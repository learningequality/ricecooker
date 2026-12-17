"""Tests for audio and video compression in archive files."""

import base64
import hashlib
import json
import logging
import os
import posixpath
import random
import re
import shutil
import struct
import subprocess
import tempfile
import time
import zipfile
from collections import defaultdict
from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import unquote
from urllib.parse import urljoin
from urllib.parse import urlsplit

import pytest
import requests
import yt_dlp
from bs4 import BeautifulSoup
from cachecontrol.caches.file_cache import FileCache
from conftest import assert_letterboxed_png
from conftest import read_file_hash
from conftest import sample_path
from fake_session import fake_download_session
from le_utils.constants import content_kinds
from le_utils.constants import exercises
from le_utils.constants import format_presets
from le_utils.constants import licenses
from le_utils.constants import modalities
from le_utils.constants.labels import learning_activities
from le_utils.constants.labels import resource_type
from lxml import etree
from PIL import ExifTags
from PIL import Image
from PIL.ImageCms import ImageCmsProfile
from pypdf import PdfWriter
from pypdf.errors import PdfStreamError
from pypdf.generic import IndirectObject
from pypdf.generic import NameObject
from vcr_config import my_vcr

from pipeline.test_transfer import _video_info
from pipeline.test_transfer import fake_extractors
from pipeline.test_transfer import YoutubeIE
from ricecooker import config
from ricecooker.classes.files import DownloadFile
from ricecooker.classes.files import EPubFile
from ricecooker.classes.files import H5PFile
from ricecooker.classes.files import HTMLZipFile
from ricecooker.classes.files import SubtitleFile
from ricecooker.classes.licenses import get_license
from ricecooker.classes.nodes import ChannelNode
from ricecooker.classes.nodes import ContentNode
from ricecooker.classes.nodes import CustomNavigationNode
from ricecooker.classes.nodes import HTML5AppNode
from ricecooker.exceptions import InvalidNodeException
from ricecooker.managers.tree import ChannelManager
from ricecooker.utils import archive_assets
from ricecooker.utils import caching
from ricecooker.utils import videos
from ricecooker.utils.archive_dependencies import SharedAssetExtractor
from ricecooker.utils.audio import compress_audio
from ricecooker.utils.images import SRGB_PROFILE
from ricecooker.utils.images import THUMBNAIL_RESIZE
from ricecooker.utils.imscp import IMSCPPackage
from ricecooker.utils.pipeline import FilePipeline
from ricecooker.utils.pipeline import transfer
from ricecooker.utils.pipeline.convert import AudioCompressionHandler
from ricecooker.utils.pipeline.convert import BloomConversionHandler
from ricecooker.utils.pipeline.convert import DocumentConversionHandler
from ricecooker.utils.pipeline.convert import EPUBConversionHandler
from ricecooker.utils.pipeline.convert import H5PContentMapper
from ricecooker.utils.pipeline.convert import H5PConversionHandler
from ricecooker.utils.pipeline.convert import HTML5ConversionHandler
from ricecooker.utils.pipeline.convert import ImageConversionHandler
from ricecooker.utils.pipeline.convert import KPUBConversionHandler
from ricecooker.utils.pipeline.convert import PandocMissingError
from ricecooker.utils.pipeline.convert import PDFValidationHandler
from ricecooker.utils.pipeline.convert import VideoCompressionHandler
from ricecooker.utils.pipeline.exceptions import ExpectedFileException
from ricecooker.utils.pipeline.exceptions import InvalidFileException
from ricecooker.utils.qti.items import item_vocabulary
from ricecooker.utils.qti.upgrade import QTI2Converter
from ricecooker.utils.references import CSSMapper
from ricecooker.utils.references import DEFAULT_MAPPERS
from ricecooker.utils.references import is_data_uri
from ricecooker.utils.references import is_external_url
from ricecooker.utils.references import mapper_for
from ricecooker.utils.storage import copy_file_to_storage
from ricecooker.utils.videos import display_size
from ricecooker.utils.videos import is_faststart
from ricecooker.utils.videos import probe_media
from ricecooker.utils.videos import web_faststart_video
from ricecooker.utils.zip import create_predictable_zip
from ricecooker.utils.zip import directory_member_names

from .helpers import _PNG_1x1
from .helpers import _SVG
from .helpers import _XML_SVG
from .helpers import fake_render_page


def _write_stub_output(input_path, output_path, **kwargs):
    """Stand in for compress_video/compress_audio: write a non-empty output.

    The conversion handlers write the compressed result through ``write_file``,
    which rejects an empty file, so a mocked compressor must produce some bytes.
    """
    with open(output_path, "wb") as fh:
        fh.write(b"compressed")


def test_html5_archive_with_mp4_compression(audio_file):
    """MP4 and MP3 files within HTML5 archives are compressed when settings are provided."""
    # Create temporary HTML5 archive with media files
    temp_archive = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    temp_archive.close()

    try:
        with zipfile.ZipFile(temp_archive.name, "w") as zf:
            zf.writestr("index.html", "<html><body>Test content</body></html>")
            # Add media files by reading from fixture files
            with open(sample_path("high_res_sample.mp4"), "rb") as vf:
                zf.writestr("video/sample.mp4", vf.read())
            with open(audio_file.path, "rb") as af:
                zf.writestr("audio/sample.mp3", af.read())

        with (
            patch(
                "ricecooker.utils.pipeline.convert.compress_video"
            ) as mock_video_compress,
            patch(
                "ricecooker.utils.pipeline.convert.compress_audio"
            ) as mock_audio_compress,
        ):
            # The conversion handlers require the compressor to write a
            # non-empty output file, so fake that instead of a no-op.
            mock_video_compress.side_effect = _write_stub_output
            mock_audio_compress.side_effect = _write_stub_output

            # Compression settings flow through the pipeline's default context,
            # just as the chef supplies them for --compress.
            pipeline = FilePipeline(
                default_context={
                    "video_settings": {"crf": 32},
                    "audio_settings": {"bit_rate": 96},
                }
            )
            result = pipeline.execute(temp_archive.name, skip_cache=True)

            # Verify both compression functions were called
            assert mock_video_compress.called, (
                "Video compression should be called for MP4 files"
            )
            assert mock_audio_compress.called, (
                "Audio compression should be called for MP3 files"
            )
            assert result is not None, "Processing should succeed"

    finally:
        os.unlink(temp_archive.name)


def test_h5p_archive_with_webm_compression(video_file):
    """WebM files within H5P archives are compressed when settings are provided."""
    # Create temporary H5P archive with WebM file
    temp_archive = tempfile.NamedTemporaryFile(suffix=".h5p", delete=False)
    temp_archive.close()

    try:
        with zipfile.ZipFile(temp_archive.name, "w") as zf:
            zf.writestr("h5p.json", '{"valid": "json"}')
            zf.writestr("content/content.json", '{"valid": "content"}')
            # Add video file but with .webm extension to test WebM handling
            with open(video_file.path, "rb") as vf:
                zf.writestr("videos/sample.webm", vf.read())

        with patch("ricecooker.utils.pipeline.convert.compress_video") as mock_compress:
            # The conversion handler requires the compressor to write a
            # non-empty output file, so fake that instead of a no-op.
            mock_compress.side_effect = _write_stub_output

            # Compression settings flow through the pipeline's default context.
            pipeline = FilePipeline(default_context={"video_settings": {"crf": 32}})
            result = pipeline.execute(temp_archive.name, skip_cache=True)

            # Verify compression was called
            assert mock_compress.called, (
                "Video compression should be called for WebM files"
            )
            assert result is not None, "Processing should succeed"

    finally:
        os.unlink(temp_archive.name)


def test_archive_no_compression_without_settings(video_file, audio_file):
    """Archive media files are not compressed when no settings are provided."""
    # Create temporary HTML5 archive with media files
    temp_archive = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    temp_archive.close()

    try:
        with zipfile.ZipFile(temp_archive.name, "w") as zf:
            zf.writestr("index.html", "<html><body>Test content</body></html>")
            with open(video_file.path, "rb") as vf:
                zf.writestr("video/sample.mp4", vf.read())
            with open(audio_file.path, "rb") as af:
                zf.writestr("audio/sample.mp3", af.read())

        with (
            patch(
                "ricecooker.utils.pipeline.convert.compress_video"
            ) as mock_video_compress,
            patch(
                "ricecooker.utils.pipeline.convert.compress_audio"
            ) as mock_audio_compress,
        ):
            # No compression settings in the default context.
            result = FilePipeline().execute(temp_archive.name, skip_cache=True)

            # Verify compression functions were not called
            assert not mock_video_compress.called, (
                "Video compression should not be called without settings"
            )
            assert not mock_audio_compress.called, (
                "Audio compression should not be called without settings"
            )
            assert result is not None, "Processing should still succeed"

    finally:
        os.unlink(temp_archive.name)


@pytest.mark.parametrize(
    "sample, context",
    [
        ("low_res_sample.mp4", {"video_settings": {}}),
        ("low_res_sample.mp4", {"video_settings": {"crf": 32}}),
        ("sample_audio.mp3", {"audio_settings": {}}),
        ("sample_audio.mp3", {"audio_settings": {"bit_rate": 96}}),
    ],
)
@pytest.mark.parametrize(
    "binary,timeout", [("ffmpeg", "STALL_TIMEOUT"), ("ffprobe", "PROBE_TIMEOUT")]
)
def test_hung_ffmpeg_fails_file(
    sample, context, binary, timeout, stub_on_path, monkeypatch
):
    calls = stub_on_path(binary)
    monkeypatch.setattr(videos, timeout, 2)
    start = time.monotonic()
    with pytest.raises(InvalidFileException):
        FilePipeline(default_context=context).execute(
            sample_path(sample), skip_cache=True
        )
    assert time.monotonic() - start < 4
    assert calls.read_text().count("\n") == 1


def test_timed_out_packet_scan_reencodes(faststart_240p, stub_on_path, monkeypatch):
    ffprobe = shutil.which("ffprobe")
    stub_on_path(
        "ffprobe", f'case "$*" in *packet=*) exec sleep 30;; esac\nexec {ffprobe} "$@"'
    )
    monkeypatch.setattr(videos, "PROBE_TIMEOUT", 2)
    output = _compress(
        VideoCompressionHandler(), faststart_240p, video_settings={"crf": 32}
    )
    assert read_file_hash(output) != read_file_hash(faststart_240p)


def _compress(handler, path, **settings):
    [result] = handler.execute(path, context=settings, skip_cache=True)
    return result.path


def _audio_only(path, bit_rate="128k", cover=False):
    cover_args = []
    if cover:
        cover_args = ["-f", "lavfi", "-i", "color=size=64x64:duration=0.04"]
        cover_args += ["-map", "0", "-map", "1", "-c:v", "mjpeg"]
        cover_args += ["-disposition:v:0", "attached_pic"]
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", *cover_args]
        + ["-ac", "2", "-b:a", bit_rate, "-movflags", "+faststart", str(path)],
        check=True,
    )
    return str(path)


@pytest.fixture
def audio_only_mp4(tmp_path):
    return _audio_only(tmp_path / "music.mp4")


@pytest.fixture
def audio_only_webm(tmp_path):
    return _audio_only(tmp_path / "music.webm")


@pytest.fixture
def cover_audio_mp4(tmp_path):
    return _audio_only(tmp_path / "cover_music.mp4", cover=True)


@pytest.fixture
def cover_audio_256k_mp4(tmp_path):
    return _audio_only(tmp_path / "cover_music.mp4", bit_rate="256k", cover=True)


@pytest.mark.parametrize(
    "sample", ["faststart_240p", "audio_only_mp4", "audio_only_webm", "cover_audio_mp4"]
)
def test_compliant_video_passes_through(sample, request):
    path = request.getfixturevalue(sample)
    output = _compress(VideoCompressionHandler(), path, video_settings={"crf": 32})
    assert read_file_hash(output) == read_file_hash(path)


@pytest.fixture
def multitrack_240p(tmp_path):
    srt = tmp_path / "subs.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
    path = str(tmp_path / "multitrack.mp4")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", sample_path("low_res_sample.mp4")]
        + ["-f", "lavfi", "-i", "sine=duration=1", "-i", str(srt)]
        + ["-map", "0", "-map", "1", "-map", "2", "-c:v", "copy", "-c:a", "aac"]
        + ["-c:s", "mov_text", "-timecode", "00:00:00:00", path],
        check=True,
    )
    return path


@pytest.mark.parametrize("sample", ["low_res", "multitrack_240p"])
def test_compliant_mp4_without_faststart_is_remuxed(sample, request):
    if sample == "low_res":
        path = sample_path("low_res_sample.mp4")
    else:
        path = request.getfixturevalue(sample)
    assert not is_faststart(path)
    output = _compress(VideoCompressionHandler(), path, video_settings={"crf": 32})
    assert is_faststart(output)
    assert probe_media(output)["streams"] == probe_media(path)["streams"]


def _lavfi_clip(path, source, *codec_args):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source]
        + ["-f", "lavfi", "-i", "sine", "-shortest", *codec_args, str(path)],
        check=True,
    )
    return str(path)


GRAIN_720P = "testsrc2=size=1280x720:rate=15:duration=2,noise=alls=10:allf=t"


@pytest.fixture
def high_bitrate_720p(tmp_path):
    return _lavfi_clip(
        tmp_path / "high_bitrate.mp4",
        "testsrc2=size=1280x720:rate=30:duration=2",
        *["-c:v", "libx264", "-crf", "12", "-movflags", "+faststart"],
    )


@pytest.fixture
def high_bitrate_720p_webm(tmp_path):
    return _lavfi_clip(
        tmp_path / "high_bitrate.webm",
        GRAIN_720P,
        *["-c:v", "libvpx-vp9", "-b:v", "9M", "-maxrate", "9M", "-bufsize", "9M"],
        *["-deadline", "realtime"],
    )


@pytest.fixture
def grain_720p_mkv(tmp_path):
    return _lavfi_clip(
        tmp_path / "grain.mkv", GRAIN_720P, "-c:v", "libx264", "-crf", "0"
    )


@pytest.fixture
def small_144p_mkv(tmp_path):
    return _lavfi_clip(
        tmp_path / "small.mkv",
        "testsrc2=size=256x144:rate=30:duration=1",
        *["-c:v", "libx264", "-crf", "0"],
    )


@pytest.mark.parametrize(
    "sample,crf",
    [
        ("high_res_sample.mp4", 32),
        ("high_res_sample.mp4", 10),
        ("high_res_sample.webm", 32),
        ("high_bitrate_720p", 32),
        ("grain_720p_mkv", 32),
        ("small_144p_mkv", 32),
    ],
)
def test_compressed_output_passes_through(sample, crf, request):
    if not sample.endswith((".mp4", ".webm")):
        path = request.getfixturevalue(sample)
    else:
        path = sample_path(sample)
    settings = {"crf": crf, "max_height": 720}
    output = _compress(VideoCompressionHandler(), path, video_settings=settings)
    passed = _compress(VideoCompressionHandler(), output, video_settings=settings)
    assert read_file_hash(passed) == read_file_hash(output)


def test_is_faststart_rejects_malformed_box(tmp_path):
    path = tmp_path / "bad.mp4"
    path.write_bytes(b"\x00\x00\x00\x01ftyp" + b"\x00" * 8)
    assert not is_faststart(str(path))


@pytest.mark.parametrize(
    "sample,settings,height",
    [
        ("high_res_sample.mp4", {"crf": 32, "max_height": 720}, 720),
        ("high_res_sample.webm", {"crf": 32, "max_height": 720}, 720),
        ("low_res_sample.mp4", {"crf": 32, "max_height": 144}, 144),
    ],
)
def test_noncompliant_video_is_reencoded(sample, settings, height):
    output = _compress(
        VideoCompressionHandler(),
        sample_path(sample),
        video_settings=settings,
    )
    [video] = [s for s in probe_media(output)["streams"] if s["codec_type"] == "video"]
    assert video["height"] == height


@pytest.mark.parametrize("sample", ["high_bitrate_720p", "high_bitrate_720p_webm"])
def test_high_bitrate_video_within_height_is_reencoded(sample, request):
    path = request.getfixturevalue(sample)
    output = _compress(
        VideoCompressionHandler(),
        path,
        video_settings={"crf": 32, "max_height": 720},
    )
    [video] = [s for s in probe_media(output)["streams"] if s["codec_type"] == "video"]
    assert video["height"] == 720
    assert os.path.getsize(output) < os.path.getsize(path) / 2


@pytest.fixture
def surround_ac3_240p(tmp_path):
    return _lavfi_clip(
        tmp_path / "surround.mp4",
        "testsrc2=size=426x240:rate=30:duration=1",
        *["-c:v", "libx264", "-c:a", "ac3", "-b:a", "448k", "-ac", "6"],
        *["-movflags", "+faststart"],
    )


@pytest.fixture
def two_language_240p(tmp_path):
    # The default-flagged track comes second.
    path = str(tmp_path / "two_language.mp4")
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=426x240:duration=1",
        ]
        + [
            "-f",
            "lavfi",
            "-i",
            "sine=duration=1",
            "-f",
            "lavfi",
            "-i",
            "sine=f=880:duration=1",
        ]
        + [
            "-map",
            "0",
            "-map",
            "1",
            "-map",
            "2",
            "-c:v",
            "libx264",
            "-c:a",
            "ac3",
            "-b:a",
            "448k",
        ]
        + ["-metadata:s:a:0", "language=fra", "-metadata:s:a:1", "language=eng"]
        + [
            "-disposition:a:0",
            "0",
            "-disposition:a:1",
            "default",
            "-movflags",
            "+faststart",
            path,
        ],
        check=True,
    )
    return path


def _audio_languages(path):
    output = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "a"]
        + ["-show_entries", "stream_tags=language", "-of", "csv=p=0", path],
        text=True,
    )
    return output.split()


@pytest.mark.parametrize(
    "sample,language",
    [
        ("surround_ac3_240p", "und"),
        ("cover_audio_256k_mp4", "und"),
        ("two_language_240p", "eng"),
    ],
)
def test_video_with_noncompliant_audio_is_reencoded(sample, language, request):
    output = _compress(
        VideoCompressionHandler(),
        request.getfixturevalue(sample),
        video_settings={"crf": 32, "max_height": 720},
    )
    [audio] = [s for s in probe_media(output)["streams"] if s["codec_type"] == "audio"]
    assert audio["codec_name"] == "aac"
    assert int(audio["bit_rate"]) <= VideoCompressionHandler.MAX_AUDIO_BIT_RATE
    assert _audio_languages(output) == [language]


def _pgs_sup(path):
    PDS, ODS, PCS, WDS, END = 0x14, 0x15, 0x16, 0x17, 0x80

    def segment(kind, data):
        return b"PG" + struct.pack(">IIBH", 9000, 0, kind, len(data)) + data

    rle = bytes([0, 0x80 | 16, 1, 0, 0]) * 16
    path.write_bytes(
        segment(
            PCS,
            struct.pack(
                ">HHBHBBBBHBBHH", 426, 240, 0x10, 0, 0x80, 0, 0, 1, 0, 0, 0, 10, 10
            ),
        )
        + segment(WDS, struct.pack(">BBHHHH", 1, 0, 10, 10, 16, 16))
        + segment(PDS, bytes([0, 0, 1, 235, 128, 128, 255]))
        + segment(
            ODS,
            struct.pack(">HBB", 0, 0, 0xC0)
            + (len(rle) + 4).to_bytes(3, "big")
            + struct.pack(">HH", 16, 16)
            + rle,
        )
        + segment(END, b"")
    )
    return path


def _subtitled_mkv(path, bitmap_first=False):
    srt = path.with_suffix(".srt")
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
    subtitles = [_pgs_sup(path.with_suffix(".sup")), srt] if bitmap_first else [srt]
    inputs = [arg for subtitle in subtitles for arg in ("-i", str(subtitle))]
    maps = [arg for i in range(len(subtitles) + 2) for arg in ("-map", str(i))]
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=426x240:duration=1",
        ]
        + ["-f", "lavfi", "-i", "sine=duration=1", *inputs, *maps]
        + ["-c:v", "libx264", "-c:s", "copy", str(path)],
        check=True,
    )
    return str(path)


@pytest.mark.parametrize("bitmap_first", [False, True])
@pytest.mark.parametrize("settings", [{}, {"crf": 32, "max_height": 720}])
def test_converted_webm_keeps_text_subtitles(settings, bitmap_first, tmp_path):
    path = _subtitled_mkv(tmp_path / "subtitled.mkv", bitmap_first)
    output = _compress(VideoCompressionHandler(), path, video_settings=settings)
    streams = probe_media(output)["streams"]
    assert [s["codec_name"] for s in streams if s["codec_type"] == "subtitle"] == [
        "webvtt"
    ]


CHEF_DEFAULTS = {
    "compress": True,
    "video_settings": {"crf": 32, "max_height": 720},
    "audio_settings": {"bit_rate": 96},
}


@pytest.fixture
def rotated_720p(tmp_path):
    path = _lavfi_clip(
        tmp_path / "landscape.mp4",
        "testsrc2=size=1280x720:rate=10:duration=1",
        *["-c:v", "libx264", "-crf", "32", "-c:a", "aac", "-b:a", "32k"],
    )
    rotated = str(tmp_path / "portrait.mp4")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-display_rotation", "90", "-i", path]
        + ["-c", "copy", "-movflags", "+faststart", rotated],
        check=True,
    )
    return rotated


@pytest.fixture
def yuv444_240p(tmp_path):
    return _lavfi_clip(
        tmp_path / "yuv444.mp4",
        "testsrc2=size=426x240:rate=10:duration=1",
        *["-c:v", "libx264", "-crf", "32", "-pix_fmt", "yuv444p"],
        *["-c:a", "aac", "-b:a", "32k", "-movflags", "+faststart"],
    )


@pytest.mark.parametrize("sample", ["rotated_720p", "yuv444_240p"])
def test_video_unplayable_as_is_is_reencoded(sample, request):
    [result] = FilePipeline(default_context=CHEF_DEFAULTS).execute(
        request.getfixturevalue(sample), skip_cache=True
    )
    [video] = [
        s for s in probe_media(result.path)["streams"] if s["codec_type"] == "video"
    ]
    assert display_size(video)[1] <= 720
    assert video["pix_fmt"] == "yuv420p"


@pytest.mark.parametrize("ext", ["mpg", "mpeg"])
def test_mpg_video_converts_through_video_handler(tmp_path, ext):
    path = _lavfi_clip(
        tmp_path / f"clip.{ext}",
        "testsrc2=size=160x120:rate=25:duration=0.4",
        *["-c:v", "mpeg1video", "-c:a", "mp2"],
    )
    [result] = FilePipeline(default_context=CHEF_DEFAULTS).execute(
        path, skip_cache=True
    )
    assert result.path.endswith(".webm")
    assert any(s["codec_type"] == "video" for s in probe_media(result.path)["streams"])


@pytest.fixture
def faststart_240p(tmp_path):
    path = str(tmp_path / "faststart.mp4")
    web_faststart_video(sample_path("low_res_sample.mp4"), path)
    return path


@pytest.fixture
def mp3_48k(tmp_path):
    path = str(tmp_path / "48k.mp3")
    compress_audio(sample_path("sample_audio.mp3"), path, bit_rate=48)
    return path


@pytest.mark.parametrize(
    "sample,context,reencoded",
    [
        ("faststart_240p", None, False),
        ("faststart_240p", {"video_settings": {"crf": 40}}, True),
        ("mp3_48k", None, False),
        ("mp3_48k", {"audio_settings": {"bit_rate": 64}}, True),
    ],
)
@pytest.mark.parametrize("in_archive", [False, True])
def test_explicit_settings_reencode_compliant_media(
    sample, context, reencoded, in_archive, request, tmp_path
):
    path = request.getfixturevalue(sample)
    name = os.path.basename(path)
    with open(path, "rb") as fh:
        original = fh.read()
    if in_archive:
        path = str(tmp_path / "app.zip")
        _create_archive(path, {"index.html": "<p>Media</p>", name: original})
    [result] = FilePipeline(default_context=CHEF_DEFAULTS).execute(
        path, context=context, skip_cache=True
    )
    if in_archive:
        output = _zip_members(result.path)[name]
    else:
        with open(result.path, "rb") as fh:
            output = fh.read()
    assert (output != original) == reencoded


def test_opted_out_archive_leaves_downloaded_media_uncompressed(tmp_path):
    url = "https://cdn.example.org/opted-out.mp4"
    with open(sample_path("high_res_sample.mp4"), "rb") as fh:
        mp4 = fh.read()
    path = str(tmp_path / "app.zip")
    _create_archive(path, {"index.html": f"<video src='{url}'></video>"})
    cache = FileCache(str(tmp_path / "cache"), forever=True)
    with fake_download_session({url: mp4}), patch.object(caching, "FILECACHE", cache):
        [result] = FilePipeline(default_context=CHEF_DEFAULTS).execute(
            path, context={"compress": False}, skip_cache=True
        )
    assert mp4 in _zip_members(result.path).values()


def _random_bytes(path):
    path.write_bytes(random.Random(0).randbytes(4096))


def _wav_with_nine_channel_header(path):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=2", str(path)],
        check=True,
    )
    data = bytearray(path.read_bytes())
    # The mono samples still decode, but the encoder can't downmix 9 channels.
    data[22:24] = struct.pack("<H", 9)
    path.write_bytes(data)


def _mkv_with_decode_warnings_then_nine_channels(path):
    sines = "|".join(f"sin({i + 1}*440*2*PI*t)" for i in range(9))
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi"]
        + ["-i", "testsrc2=s=160x120:d=2:r=25,noise=alls=30:allf=t"]
        + ["-itsoffset", "1", "-f", "lavfi", "-i", f"aevalsrc={sines}:d=1:s=8000"]
        + ["-map", "0", "-map", "1", "-c:v", "libx264", "-crf", "18"]
        + ["-c:a", "pcm_s16le", str(path)],
        check=True,
    )
    data = bytearray(path.read_bytes())
    rng = random.Random(0)
    # Garbled H.264 still decodes, with warnings ahead of the encoder's cause.
    for _ in range(30):
        offset = rng.randrange(len(data) * 5 // 100, len(data) * 40 // 100)
        data[offset : offset + 32] = rng.randbytes(32)
    path.write_bytes(data)


@pytest.mark.parametrize(
    "ext,cause,write",
    [
        ("mp4", "moov atom not found", _random_bytes),
        # ffmpeg 6.1 and earlier: "Could not seek".
        ("mp3", "Could not seek|two consecutive MPEG audio frames", _random_bytes),
        ("avi", "Invalid data found when processing input", _random_bytes),
        ("wav", "Invalid data found when processing input", _random_bytes),
        # ffmpeg master: "Invalid data found".
        (
            "m4v",
            "header damaged|Invalid data found when processing input",
            _random_bytes,
        ),
        ("wav", "^Rematrix is needed", _wav_with_nine_channel_header),
        ("mkv", "^Rematrix is needed", _mkv_with_decode_warnings_then_nine_channels),
    ],
)
def test_corrupt_media_reports_its_cause(tmp_path, ext, cause, write):
    path = tmp_path / f"bad.{ext}"
    write(path)
    with pytest.raises(
        (InvalidFileException, ExpectedFileException), match=cause
    ) as excinfo:
        FilePipeline(default_context=CHEF_DEFAULTS).execute(str(path), skip_cache=True)
    error = str(excinfo.value)
    assert "\n" not in error
    assert os.path.abspath(config.STORAGE_DIRECTORY) not in error


@pytest.mark.parametrize("ext", ["avi", "wav"])
def test_missing_ffmpeg_fails_file(tmp_path, empty_path, ext):
    path = tmp_path / f"bad.{ext}"
    _random_bytes(path)
    # Windows: "The system cannot find the file specified".
    with pytest.raises(
        ExpectedFileException, match="No such file or directory|cannot find the file"
    ):
        FilePipeline(default_context={"compress": False}).execute(
            str(path), skip_cache=True
        )


def test_converted_audio_ignores_undecodable_cover_art(tmp_path):
    cover = tmp_path / "cover.jpg"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x240:d=1"]
        + ["-frames:v", "1", str(cover)],
        check=True,
    )
    data = cover.read_bytes()
    # Drop the scan data so the image no longer decodes.
    cover.write_bytes(data[: data.find(b"\xff\xda")])
    path = str(tmp_path / "cover.m4a")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", "-i", cover]
        + ["-map", "0", "-map", "1", "-c:a", "aac", "-c:v", "copy"]
        + ["-disposition:v", "attached_pic", path],
        check=True,
    )
    output = _compress(AudioCompressionHandler(), path, audio_settings={})
    assert output.endswith(".mp3")


@pytest.mark.parametrize(
    "on_arg,error,cause",
    [
        ("copy) echo remux boom >&2; exit 1;;", ExpectedFileException, "remux boom"),
        (
            "copy) echo cause >&2; echo teardown >&2; exit 1;;",
            ExpectedFileException,
            "^cause$",
        ),
        ("copy) exec sleep 30;;", InvalidFileException, "ffmpeg timed out after 2s"),
        (
            "copy) kill -KILL $$;;",
            ExpectedFileException,
            "^ffmpeg killed by SIGKILL$",
        ),
        # Partial output, e.g. a disk filling up mid-encode.
        (
            'copy) for o; do :; done; echo partial > "$o"; '
            'echo "[out#0/mp4 @ 0x1] Error writing trailer: No space left on device" >&2; exit 1;;',
            ExpectedFileException,
            "^Error writing trailer: No space left on device$",
        ),
        # A corrupt mp4 whose decode check fails too.
        (
            'copy|null) echo "[mov @ 0x1] moov atom not found" >&2; exit 1;;',
            InvalidFileException,
            "^Video file did not pass verification: moov atom not found$",
        ),
    ],
)
def test_failed_faststart_remux_reports_its_cause(
    on_arg, error, cause, stub_on_path, monkeypatch
):
    ffmpeg = shutil.which("ffmpeg")
    stub_on_path(
        "ffmpeg",
        f'for a in "$@"; do case "$a" in {on_arg} esac; done\nexec {ffmpeg} "$@"',
    )
    monkeypatch.setattr(videos, "STALL_TIMEOUT", 2)
    with pytest.raises(error, match=cause):
        FilePipeline(default_context=CHEF_DEFAULTS).execute(
            sample_path("low_res_sample.mp4"), skip_cache=True
        )
    partial = hashlib.md5(b"partial\n").hexdigest()
    assert not os.path.exists(config.get_storage_path(f"{partial}.mp4"))


def test_compliant_audio_passes_through(mp3_48k):
    output = _compress(
        AudioCompressionHandler(), mp3_48k, audio_settings={"bit_rate": 96}
    )
    assert read_file_hash(output) == read_file_hash(mp3_48k)


def test_noncompliant_audio_is_reencoded():
    output = _compress(
        AudioCompressionHandler(),
        sample_path("sample_audio.mp3"),
        audio_settings={"bit_rate": 96},
    )
    assert probe_media(output)["streams"][0]["bit_rate"] == "96000"


def test_reencoded_audio_keeps_cover_art_as_is(tmp_path):
    cover = str(tmp_path / "cover.jpg")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1000x1000"]
        + ["-vf", "noise=alls=40", "-frames:v", "1", cover],
        check=True,
    )
    path = str(tmp_path / "cover.mp3")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=5", "-i", cover]
        + ["-map", "0", "-map", "1", "-b:a", "192k", "-c:v", "copy"]
        + ["-disposition:v", "attached_pic", path],
        check=True,
    )
    output = _compress(AudioCompressionHandler(), path, audio_settings={"bit_rate": 96})
    assert probe_media(output)["streams"][1]["codec_name"] == "mjpeg"
    assert os.path.getsize(output) < os.path.getsize(path)


# HTML5 Conversion Tests
# These test the HTML5ConversionHandler validation logic


def _create_archive(path, files_dict):
    """Helper to create a zip archive with given files."""
    with zipfile.ZipFile(path, "w") as zf:
        for filename, content in files_dict.items():
            if isinstance(content, str):
                content = content.encode("utf-8")
            zf.writestr(filename, content)


@contextmanager
def _archive(files):
    with tempfile.TemporaryDirectory() as tmpdir:
        path = os.path.join(tmpdir, "test.zip")
        _create_archive(path, files)
        yield path


def _make_node(path, via_file=True, node_class=HTML5AppNode, **kwargs):
    source = {"files": [HTMLZipFile(path)]} if via_file else {"uri": path}
    return node_class(
        source_id="node",
        title="Node",
        license=get_license("CC BY", copyright_holder="Holder"),
        pipeline=FilePipeline(),
        **source,
        **kwargs,
    )


def _process_node(files, **kwargs):
    with _archive(files) as path:
        node = _make_node(path, **kwargs)
        node.process_files()
    return node


class TestHTML5Validation:
    """Regression tests for HTML5ConversionHandler body validation."""

    def _validate(self, files):
        """Create an HTML5 archive with given files and validate it."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "test.zip")
            _create_archive(path, files)
            HTML5ConversionHandler().validate_archive(path)

    def test_empty_body_rejected(self):
        with pytest.raises(InvalidFileException, match="(?i)empty"):
            self._validate({"index.html": "<html><body></body></html>"})

    def test_whitespace_only_body_rejected(self):
        with pytest.raises(InvalidFileException, match="(?i)empty"):
            self._validate({"index.html": "<html><body>   \n  </body></html>"})

    def test_body_with_child_element_accepted(self):
        self._validate({"index.html": "<html><body><p>Hello</p></body></html>"})

    def test_body_with_text_only_accepted(self):
        self._validate({"index.html": "<html><body>Hello world</body></html>"})


class TestHTML5EntryPoint:
    """Tests for HTML entry point detection and zip denesting,
    mirroring Studio's findFirstHtml/cleanHTML5Zip behavior."""

    VALID_HTML = "<html><body><p>Hello</p></body></html>"

    def _execute(self, files):
        """Create an HTML5 archive with given files and run the handler."""
        with _archive(files) as path:
            return HTML5ConversionHandler().execute(path, skip_cache=True)

    def test_no_html_file_rejected(self):
        with pytest.raises(InvalidFileException, match="(?i)no HTML file"):
            self._execute({"script.js": "console.log('hello');"})

    def test_non_index_entry_accepted_and_recorded(self):
        results = self._execute(
            {"app.html": self.VALID_HTML, "script.js": "console.log('hello');"}
        )
        assert results[0].content_node_metadata.extra_fields == {
            "options": {"entry": "app.html"}
        }

    def test_non_index_entry_body_validated(self):
        with pytest.raises(InvalidFileException, match="(?i)empty"):
            self._execute({"app.html": "<html><body></body></html>"})

    def test_root_index_entry_not_recorded(self):
        results = self._execute({"index.html": self.VALID_HTML})
        assert results[0].content_node_metadata is None

    def test_nested_archive_denested(self):
        results = self._execute(
            {
                "dist/index.html": self.VALID_HTML,
                "dist/js/app.js": "console.log('hello');",
            }
        )
        # The common root is stripped, so index.html ends up at the root
        # and no entry point needs to be recorded.
        assert results[0].content_node_metadata is None
        with zipfile.ZipFile(results[0].path) as zf:
            names = set(zf.namelist())
        assert "index.html" in names
        assert "js/app.js" in names

    def test_nested_non_index_entry_denested_and_recorded(self):
        results = self._execute({"dist/app.html": self.VALID_HTML})
        assert results[0].content_node_metadata.extra_fields == {
            "options": {"entry": "app.html"}
        }
        with zipfile.ZipFile(results[0].path) as zf:
            assert "app.html" in zf.namelist()

    @pytest.mark.parametrize("via_file", [True, False])
    def test_detected_entry_uploaded(self, via_file):
        node = _process_node({"app.html": self.VALID_HTML}, via_file=via_file)
        assert node.extra_fields == {"options": {"entry": "app.html"}}

    @pytest.mark.parametrize("via_file", [True, False])
    @pytest.mark.parametrize(
        "entrypoint,options",
        [("dist/app.html", {"entry": "app.html"}), ("dist/index.html", {})],
    )
    def test_htmlzipfile_entrypoint_rebased_when_denested(
        self, entrypoint, options, via_file
    ):
        node = _process_node(
            {"dist/index.html": self.VALID_HTML, "dist/app.html": self.VALID_HTML},
            via_file=via_file,
            entrypoint=entrypoint,
        )
        assert node.extra_fields == {"options": options}
        with zipfile.ZipFile(config.get_storage_path(node.files[0].filename)) as zf:
            assert {"index.html", "app.html"} <= set(zf.namelist())

    @pytest.mark.parametrize("via_file", [True, False])
    @pytest.mark.parametrize(
        "entrypoint,options",
        [
            ("./app.html", {"entry": "app.html"}),
            ("/app.html", {"entry": "app.html"}),
            ("app.html#top", {"entry": "app.html#top"}),
            ("app.html?x=1", {"entry": "app.html?x=1"}),
            ("index.html#top", {"entry": "index.html#top"}),
            ("./index.html", {}),
        ],
    )
    def test_entrypoint_url_forms_uploaded(self, entrypoint, options, via_file):
        node = _process_node(
            {"index.html": self.VALID_HTML, "app.html": self.VALID_HTML},
            via_file=via_file,
            entrypoint=entrypoint,
        )
        assert node.extra_fields == {"options": options}

    @pytest.mark.parametrize("via_file", [True, False])
    @pytest.mark.parametrize(
        "entrypoint,member,html",
        [
            ("app.html", "app.html", "<script src='app.js'></script>"),
            ("frames.html", "frames.html", "<frameset><frame src='a.html'>"),
            ("my%20page.html", "my page.html", VALID_HTML),
        ],
    )
    def test_explicit_entrypoint_only_needs_to_exist(
        self, entrypoint, member, html, via_file
    ):
        node = _process_node(
            {"index.html": self.VALID_HTML, member: html},
            via_file=via_file,
            entrypoint=entrypoint,
        )
        assert node.extra_fields == {"options": {"entry": entrypoint}}

    @pytest.mark.parametrize("via_file", [True, False])
    def test_missing_htmlzipfile_entrypoint_fails_node(self, via_file):
        with _archive({"index.html": self.VALID_HTML}) as path:
            node = _make_node(path, via_file=via_file, entrypoint="missing.html")
            clone = node.copy()
            with pytest.raises(InvalidNodeException, match="missing.html"):
                node.process_files()
        assert node.extra_fields == {"options": {"entry": "missing.html"}}
        assert clone.extra_fields == {"options": {"entry": "missing.html"}}

    @pytest.mark.parametrize("via_file", [True, False])
    def test_detected_entry_keeps_modality(self, via_file):
        node = _process_node(
            {"app.html": self.VALID_HTML},
            via_file=via_file,
            node_class=CustomNavigationNode,
        )
        assert node.extra_fields == {
            "options": {"modality": "CUSTOM_NAVIGATION", "entry": "app.html"}
        }

    @pytest.mark.parametrize("via_file", [True, False])
    def test_detected_entry_leaves_shared_extra_fields(self, via_file):
        shared = {"options": {}}
        for entry in ["app.html", "index.html"]:
            _process_node(
                {entry: self.VALID_HTML},
                via_file=via_file,
                extra_fields=shared,
            )
        assert "entry" not in shared["options"]

    def test_custom_navigation_uri_rejects_other_kinds(self):
        node = _make_node(
            sample_path("41568-pdf.pdf"),
            via_file=False,
            node_class=CustomNavigationNode,
        )
        with pytest.raises(InvalidNodeException, match="Inferred kind document"):
            node.process_files()


class TestKPUBValidation:
    """Tests for KPUBConversionHandler validation."""

    def _validate(self, files):
        """Create a KPUB archive with given files and validate it."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "test.kpub")
            _create_archive(path, files)
            KPUBConversionHandler().validate_archive(path)

    def test_valid_archive(self):
        self._validate({"index.html": "<html><body><p>Hello world</p></body></html>"})

    def test_non_index_entry_point_accepted(self):
        # Kolibri's KPUB renderer honours extra_fields.options.entry, so the
        # entry point need not be a root index.html.
        self._validate({"content.html": "<html><body><p>Hello</p></body></html>"})

    def test_no_html_file_rejected(self):
        with pytest.raises(InvalidFileException, match="(?i)no HTML file"):
            self._validate({"notes.txt": "no markup here"})

    def test_javascript_rejected(self):
        with pytest.raises(InvalidFileException, match="(?i)javascript"):
            self._validate(
                {
                    "index.html": "<html><body><p>Hello</p></body></html>",
                    "script.js": "console.log('hello');",
                }
            )

    def test_css_file_rejected(self):
        with pytest.raises(InvalidFileException, match="(?i)css"):
            self._validate(
                {
                    "index.html": "<html><body><p>Hello</p></body></html>",
                    "styles.css": "body { color: red; }",
                }
            )

    def test_inline_script_rejected(self):
        with pytest.raises(InvalidFileException, match="(?i)javascript"):
            self._validate(
                {
                    "index.html": "<html><body><p>Hello</p><script>alert('hi');</script></body></html>",
                }
            )

    def test_inline_styles_allowed(self):
        self._validate(
            {"index.html": '<html><body><p style="color: red;">Hello</p></body></html>'}
        )

    def test_images_allowed(self):
        self._validate(
            {
                "index.html": '<html><body><img src="image.png"></body></html>',
                "image.png": _PNG_1x1,
            }
        )

    def test_empty_body_rejected(self):
        with pytest.raises(InvalidFileException, match="(?i)empty"):
            self._validate({"index.html": "<html><body></body></html>"})

    def test_whitespace_only_body_rejected(self):
        with pytest.raises(InvalidFileException, match="(?i)empty"):
            self._validate({"index.html": "<html><body>   \n  </body></html>"})

    def test_invalid_zip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "test.kpub")
            with open(path, "wb") as f:
                f.write(b"not a zip file")
            with pytest.raises(InvalidFileException, match="(?i)zip"):
                KPUBConversionHandler().validate_archive(path)


class TestKPUBSanitization:
    """Full-pipeline tests that KPUB CSS is sanitized in the produced archive."""

    @contextmanager
    def _run(self, index_html):
        """Build a KPUB, run the pipeline, yield the produced ``index.html`` text."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "test.kpub")
            _create_archive(path, {"index.html": index_html})
            result = FilePipeline(default_context={}).execute(path, skip_cache=True)
            with zipfile.ZipFile(result[0].path) as zf:
                yield zf.read("index.html").decode("utf-8")

    def test_style_block_stripped(self):
        html = "<html><head><style>p{color:red}</style></head><body><p>Hi</p></body></html>"
        with self._run(html) as produced:
            assert "<style" not in produced

    def test_allowlisted_inline_style_survives(self):
        html = '<html><body><p style="text-align:center">Hi</p></body></html>'
        with self._run(html) as produced:
            assert "text-align" in produced

    def test_disallowed_inline_style_dropped(self):
        html = '<html><body><p style="position:absolute">Hi</p></body></html>'
        with self._run(html) as produced:
            assert "position" not in produced

    def test_mixed_inline_style_partial(self):
        html = '<html><body><p style="color:red;position:absolute">Hi</p></body></html>'
        with self._run(html) as produced:
            assert "color" in produced
            assert "position" not in produced

    @pytest.mark.parametrize(
        "prop,value",
        [
            ("text-decoration", "underline"),
            ("text-decoration-line", "underline"),
            ("text-decoration-style", "wavy"),
            ("text-decoration-color", "red"),
            ("text-decoration-thickness", "2px"),
        ],
    )
    def test_text_decoration_styles_survive(self, prop, value):
        html = f'<html><body><p style="{prop}:{value}">Hi</p></body></html>'
        with self._run(html) as produced:
            assert f"{prop}:{value}" in produced

    def test_sanitizer_logs_removed(self, caplog):
        html = '<html><body><p style="position:absolute">Hi</p></body></html>'
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "test.kpub")
            _create_archive(path, {"index.html": html})
            with caplog.at_level("INFO"):
                result = FilePipeline(default_context={}).execute(path, skip_cache=True)
            assert result is not None
            assert any("position" in record.getMessage() for record in caplog.records)

    def test_stripped_refs_are_not_downloaded(self):
        # Sanitization runs before reference resolution, so a resource referenced
        # only from content the sanitizer removes — a url() inside a <style> block
        # or a dropped, non-allowlisted style= property — is never fetched, while a
        # legitimate <img src> still is.
        html = (
            "<html><head><style>body{background:url(https://ex.com/bg.png)}</style></head>"
            '<body><p style="background-image:url(https://ex.com/inline.png)">Hi</p>'
            '<img src="https://ex.com/keep.png"></body></html>'
        )
        url_to_content = {
            "https://ex.com/bg.png": _PNG_1x1,
            "https://ex.com/inline.png": _PNG_1x1,
            "https://ex.com/keep.png": _PNG_1x1,
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "test.kpub")
            _create_archive(path, {"index.html": html})
            with fake_download_session(url_to_content) as fetched:
                FilePipeline(default_context={}).execute(path, skip_cache=True)
        assert "https://ex.com/keep.png" in fetched
        assert "https://ex.com/bg.png" not in fetched
        assert "https://ex.com/inline.png" not in fetched


def _make_source(tmpdir, ext, markdown):
    """Build a source document in ``ext`` from markdown (pandoc is a system dep)."""
    src = os.path.join(tmpdir, f"in.{ext}")
    if ext in ("md", "markdown"):
        with open(src, "w", encoding="utf-8") as f:
            f.write(markdown)
    else:
        subprocess.run(
            ["pandoc", "-f", "markdown", "-o", src],
            input=markdown,
            text=True,
            check=True,
        )
    return src


class TestPDFValidation:
    @pytest.mark.parametrize(
        "pages, metadata, dangling_annots",
        [
            (
                1,
                {"/Title": "Chapter 1\nPages: x", "/Subject": "Chapter 1\nPages: x"},
                False,
            ),
            (2, {"/GTS_PDFXVersion": "PDF/X-1a\nPages: 0"}, False),
            (2, {"/Title": "Chapter 1\nPages: x"}, True),
        ],
        ids=["unparseable", "zero-after-page-count", "unparseable-with-warnings"],
    )
    def test_pages_line_in_metadata_passes(
        self, tmp_path, pages, metadata, dangling_annots
    ):
        path = tmp_path / "doc.pdf"
        writer = PdfWriter()
        for _ in range(pages):
            writer.add_blank_page(100, 100)
        if dangling_annots:
            # pdfinfo exits 0 but writes "Syntax Error: Invalid XRef entry 99" to stderr.
            writer.pages[0][NameObject("/Annots")] = IndirectObject(99, 0, writer)
        writer.add_metadata(metadata)
        writer.write(path)

        PDFValidationHandler().handle_file(str(path))

    def test_pages_line_in_aes256_encrypted_pdf_passes(self, tmp_path):
        path = tmp_path / "doc.pdf"
        writer = PdfWriter()
        writer.add_blank_page(100, 100)
        writer.add_metadata({"/Title": "Chapter 1\nPages: x"})
        writer.encrypt(user_password="", owner_password="own", algorithm="AES-256")
        writer.write(path)

        PDFValidationHandler().handle_file(str(path))

    @pytest.mark.parametrize(
        "error, failure",
        [
            (PdfStreamError("Stream has ended unexpectedly"), InvalidFileException),
            (NotImplementedError("Encryption V=3 NOT supported"), InvalidFileException),
            (KeyError("/Root"), KeyError),
        ],
        ids=["pypdf-error", "unsupported-encryption", "bug-propagates"],
    )
    def test_pypdf_failure_after_unparseable_pages_line(
        self, tmp_path, monkeypatch, stub_on_path, error, failure
    ):
        path = tmp_path / "doc.pdf"
        writer = PdfWriter()
        writer.add_blank_page(100, 100)
        writer.write(path)
        stub_on_path("pdfinfo", 'echo "Pages: x"')

        def raise_error(_path):
            raise error

        monkeypatch.setattr("ricecooker.utils.pipeline.convert.PdfReader", raise_error)
        with pytest.raises(failure):
            PDFValidationHandler().handle_file(str(path))


class TestDocumentConversion:
    """Document (docx/odt/rtf/md/markdown) -> KPUB conversion via pandoc."""

    @contextmanager
    def _convert(self, ext, markdown):
        """Convert a source doc through the pipeline, yield ``(result, ZipFile)``."""
        with tempfile.TemporaryDirectory() as tmpdir:
            src = _make_source(tmpdir, ext, markdown)
            result = FilePipeline(default_context={}).execute(src, skip_cache=True)
            with zipfile.ZipFile(result[0].path) as zf:
                yield result, zf

    @pytest.mark.parametrize("ext", ["docx", "odt", "rtf", "md", "markdown"])
    def test_each_format_converts_to_kpub(self, ext):
        with self._convert(ext, "# Title\n\nHello world") as (result, zf):
            assert result[0].preset == format_presets.KPUB_ZIP
            names = zf.namelist()
            assert "index.html" in names
            index = zf.read("index.html").decode("utf-8")
            body = BeautifulSoup(index, "lxml").find("body")
            assert body is not None
            assert body.get_text(strip=True)
            assert "<script" not in index
            assert "<style" not in index
            assert not any(n.lower().endswith((".js", ".css")) for n in names)

    def test_math_becomes_mathml(self):
        with self._convert("md", "# T\n\nInline $a^2+b^2$") as (_result, zf):
            index = zf.read("index.html").decode("utf-8")
            assert "<math" in index

    def test_images_land_under_media(self):
        data_uri = "data:image/png;base64," + base64.b64encode(_PNG_1x1).decode("ascii")
        markdown = f"# T\n\n![alt]({data_uri})"
        with self._convert("md", markdown) as (_result, zf):
            names = zf.namelist()
            assert any(n.startswith("media/") for n in names)
            index = zf.read("index.html").decode("utf-8")
            assert "media/" in index
            assert "data:image/png" not in index

    def test_pandoc_missing_raises(self):
        # The missing-pandoc guard raises before the source path is read, so no
        # real document is needed (building one would itself require pandoc).
        handler = DocumentConversionHandler()
        with patch("ricecooker.utils.pipeline.convert.shutil.which", return_value=None):
            with pytest.raises(PandocMissingError, match="(?i)install"):
                handler.handle_file("in.docx")

    def test_hung_pandoc_fails_file(self, stub_on_path, monkeypatch, tmp_path):
        src = tmp_path / "in.md"
        src.write_text("# Title\n\nHello world", encoding="utf-8")
        stub_on_path("pandoc")
        monkeypatch.setattr(DocumentConversionHandler, "TIMEOUT", 1)
        with pytest.raises(InvalidFileException, match="pandoc timed out"):
            FilePipeline(default_context={}).execute(str(src), skip_cache=True)

    @pytest.mark.parametrize(
        "script,cause",
        [
            (
                # A multi-line warning, then pandoc 3.9's error on `---\ntitle: [unclosed\n---`
                'echo "[WARNING] Could not convert TeX math x, rendering as TeX:" >&2\n'
                'echo "  x" >&2\n'
                'echo "Error parsing YAML metadata at \\"$1\\" (line 1, column 1):" >&2\n'
                'echo "YAML parse exception at line 2, column 0," >&2\n'
                'echo "while parsing a flow sequence:" >&2\n'
                "echo \"did not find expected ',' or ']'\" >&2\nexit 64",
                'Error parsing YAML metadata at "the document" (line 1, column 1): YAML parse exception at line 2, column 0, '
                "while parsing a flow sequence: did not find expected ',' or ']'",
            ),
            (
                # pandoc 3.9's IO error, with its GHC backtrace
                'echo "pandoc: $1: withBinaryFile: does not exist (No such file or directory)" >&2\n'
                'echo "HasCallStack backtrace:" >&2\n'
                'echo "  ioException, called at libraries/ghc-internal/src/GHC/Internal/IO/Exception.hs:319:20 in ghc-internal:GHC.Internal.IO.Exception" >&2\n'
                "exit 1",
                "pandoc: the document: withBinaryFile: does not exist (No such file or directory)",
            ),
            (
                'echo "[WARNING] Could not fetch resource $1.png: not found" >&2\nexit 3',
                "exit status 3",
            ),
            (
                'printf "pandoc: \\377 in %s\\n" "$1" >&2\nexit 92',
                "pandoc: \ufffd in the document",
            ),
            (
                # Under LC_ALL=C pandoc re-encodes non-ASCII bytes of its input path.
                "printf 'pandoc: %s: bad\\n' \"$1\" | LC_ALL=C tr '\\200-\\377' '?' >&2\nexit 1",
                "pandoc: the document: bad",
            ),
        ],
        ids=[
            "yaml-metadata",
            "read-error",
            "warnings-only",
            "non-utf8-stderr",
            "mangled-storage-path",
        ],
    )
    def test_pandoc_failure_is_one_path_free_line(
        self, stub_on_path, tmp_path, monkeypatch, script, cause
    ):
        monkeypatch.setattr(config, "STORAGE_DIRECTORY", str(tmp_path / "störage"))
        src = _make_source(tmp_path, "md", "# Title\n\nHello world")
        stub_on_path("pandoc", script)
        with pytest.raises(ExpectedFileException) as excinfo:
            FilePipeline(default_context={}).execute(src, skip_cache=True)
        assert str(excinfo.value) == f"pandoc failed to convert the document: {cause}"

    def test_untitled_document_title_is_stored_file_stem(self, tmp_path):
        src = _make_source(tmp_path, "md", "Hello world")
        [result] = FilePipeline(default_context={}).execute(src, skip_cache=True)
        index = _zip_members(result.path)["index.html"].decode("utf-8")
        assert BeautifulSoup(index, "lxml").title.string == read_file_hash(src)

    def test_undecodable_stderr_on_success_converts(self, stub_on_path, tmp_path):
        src = _make_source(tmp_path, "md", "# Title\n\nHello world")
        stub_on_path(
            "pandoc",
            "echo '<html><head><title>T</title></head><body><p>Hi</p></body></html>' > index.html\n"
            "printf '[WARNING] caf\\351\\n' >&2",
        )
        [result] = FilePipeline(default_context={}).execute(src, skip_cache=True)
        assert result.preset == format_presets.KPUB_ZIP

    def test_real_pandoc_failure_is_one_path_free_line(self, tmp_path):
        src = _make_source(tmp_path, "md", "---\ntitle: [unclosed\n---\n\nHello")
        with pytest.raises(ExpectedFileException) as excinfo:
            FilePipeline(default_context={}).execute(src, skip_cache=True)
        message = str(excinfo.value)
        assert message.startswith("pandoc failed to convert the document: ")
        assert "\n" not in message
        # pandoc < 3.9 omits the path here
        assert read_file_hash(src) not in message


@contextmanager
def _run_external_refs(
    files,
    url_to_content,
    *,
    suffix=".zip",
    mappers=DEFAULT_MAPPERS,
    content_types=None,
    pipeline=None,
):
    """Build an archive from ``files``, run the processor, yield ``(dir, fetched)``.

    Extracts into a fresh temp dir (as ``handle_file`` does) and runs
    ``ArchiveProcessor`` over it with a real ``FilePipeline`` — only the download
    session is faked — so the test exercises the true download/convert paths.
    ``fetched`` is the list of URLs the pipeline requested.
    """
    pipeline = pipeline or FilePipeline()
    convert_stage = next(c for c in pipeline._children if c.STAGE == "CONVERT")
    with tempfile.TemporaryDirectory() as tmpdir:
        zip_path = os.path.join(tmpdir, "in" + suffix)
        _create_archive(zip_path, files)
        out_dir = tempfile.mkdtemp()
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(out_dir)
        try:
            with fake_download_session(url_to_content, content_types) as fetched:
                archive_assets.ArchiveProcessor(
                    out_dir, pipeline, convert_stage=convert_stage, mappers=mappers
                ).process()
            yield out_dir, fetched
        finally:
            shutil.rmtree(out_dir, ignore_errors=True)


class TestArchiveProcessor:
    """Archive-level external-resource downloading and reference rewriting."""

    def test_html(self):
        files = {
            "index.html": (
                "<html><head><title>Keep Me</title></head><body>"
                '<img src="https://ex.com/a.png">'
                '<script src="app.js"></script>'
                "</body></html>"
            ),
            "app.js": "console.log('hi');",
        }
        with _run_external_refs(files, {"https://ex.com/a.png": _PNG_1x1}) as (
            out_dir,
            _fetched,
        ):
            # The external asset was downloaded next to its referencing file.
            assets = [n for n in os.listdir(out_dir) if n.endswith(".png")]
            assert len(assets) == 1
            with open(os.path.join(out_dir, assets[0]), "rb") as f:
                assert f.read() == _PNG_1x1

            # The reference was rewritten to the local copy (its basename)...
            index = open(os.path.join(out_dir, "index.html")).read()
            assert "https://ex.com" not in index
            assert 'src="{}"'.format(assets[0]) in index

            # ...and the untouched structure survives surgical rewriting.
            soup = BeautifulSoup(index, "lxml")
            assert soup.find("title").string == "Keep Me"
            assert soup.find("script")["src"] == "app.js"

    @pytest.mark.parametrize("subtitle_languages", [["en"], ["de"]])
    def test_youtube_ref_resolves_to_video_with_caption_languages(
        self, subtitle_languages
    ):
        downloads = []

        def dl(self, name, info, subtitle=False, test=False):
            downloads.append(subtitle)
            shutil.copyfile(sample_path("low_res_sample.mp4"), name)
            return True, True

        url = "https://www.youtube.com/watch?v=abcdefghijk"
        files = {"index.html": f'<html><body><video src="{url}"></video></body></html>'}
        pipeline = FilePipeline(
            default_context={"subtitle_languages": subtitle_languages}
        )
        with (
            fake_extractors({YoutubeIE: _video_info(url, "en")}),
            patch.object(yt_dlp.YoutubeDL, "dl", dl),
            patch.object(config, "UPDATE", True),
            _run_external_refs(files, {}, pipeline=pipeline) as (out_dir, _fetched),
        ):
            index = open(os.path.join(out_dir, "index.html")).read()
            (video,) = [n for n in os.listdir(out_dir) if n.endswith(".mp4")]
        assert f'src="{video}"' in index
        assert downloads == [False]

    def test_failed_ref_left_unrewritten(self):
        bad_url = "https://ex.com/dropped.png"
        bad_content = [
            b"partial",
            requests.exceptions.ChunkedEncodingError(
                "Connection broken: IncompleteRead"
            ),
        ]
        files = {
            "index.html": (
                f'<html><body><img src="{bad_url}">'
                '<img src="https://ex.com/good.png"></body></html>'
            ),
        }
        url_to_content = {bad_url: bad_content, "https://ex.com/good.png": _PNG_1x1}
        with _run_external_refs(files, url_to_content) as (out_dir, _fetched):
            index = open(os.path.join(out_dir, "index.html")).read()
            assert bad_url in index
            assert "https://ex.com/good.png" not in index
            assert len([n for n in os.listdir(out_dir) if n.endswith(".png")]) == 1

    @pytest.mark.parametrize(
        "content_type, body",
        [
            (
                "image/x-xpixmap",
                b'/* XPM */\nstatic char *x[] = {\n"2 2 2 1",\n"a c #FF0000",\n',
            ),
            ("image/sgi", b"\x01\xda\x00\x09" + b"\x00" * 508),
            ("image/x-portable-pixmap", b"P6\n2"),
        ],
        ids=["xpm", "sgi", "ppm"],
    )
    def test_malformed_image_ref_left_unrewritten(self, content_type, body):
        bad_url = f"http://fake/img.php?type={content_type}"
        files = {
            "index.html": (
                f'<html><body><img src="{bad_url}">'
                '<img src="https://ex.com/good.png"></body></html>'
            ),
        }
        url_to_content = {bad_url: body, "https://ex.com/good.png": _PNG_1x1}
        with _run_external_refs(
            files, url_to_content, content_types={bad_url: content_type}
        ) as (out_dir, _fetched):
            index = open(os.path.join(out_dir, "index.html")).read()
        assert f'src="{bad_url}"' in index
        assert "https://ex.com/good.png" not in index

    def test_undeterminable_ref_left_unrewritten(self, caplog):
        blob = "https://ex.com/blob?id=1"
        files = {
            "index.html": (
                f'<html><body><img src="{blob}">'
                '<img src="https://ex.com/good.png"></body></html>'
            ),
        }
        url_to_content = {blob: b"???", "https://ex.com/good.png": _PNG_1x1}
        with caplog.at_level(logging.WARNING, logger=config.LOGGER.name):
            with _run_external_refs(files, url_to_content) as (out_dir, _fetched):
                index = open(os.path.join(out_dir, "index.html")).read()
        assert blob in index
        assert "https://ex.com/good.png" not in index
        assert any(
            re.search(r"blob\?id=1 \(.+\)", r.getMessage())
            for r in caplog.records
            if r.levelno == logging.WARNING
        )

    def test_extensionless_stylesheet_resolved(self):
        css_url = "https://fonts.googleapis.com/css?family=Roboto"
        font_url = "https://fonts.gstatic.com/s/roboto.woff2"
        files = {
            "index.html": f'<html><head><link rel="stylesheet" href="{css_url}"></head></html>',
        }
        url_to_content = {
            css_url: f"@font-face{{src:url({font_url})}}".encode(),
            font_url: b"wOF2",
        }
        with _run_external_refs(
            files,
            url_to_content,
            content_types={css_url: "text/css; charset=utf-8"},
        ) as (out_dir, fetched):
            index = open(os.path.join(out_dir, "index.html")).read()
            css_files = [n for n in os.listdir(out_dir) if n.endswith(".css")]
        assert len(css_files) == 1
        assert f'href="{css_files[0]}"' in index
        assert font_url in fetched

    @pytest.mark.parametrize(
        "member,original,url",
        [
            (
                "index.html",
                "<html><head><meta charset='windows-1252'></head><body>"
                "<p>Educación “x”</p><img src='https://ex.com/cp.png'></body></html>".encode(
                    "cp1252"
                )
                # A byte cp1252 leaves undefined.
                + b"\x81",
                "https://ex.com/cp.png",
            ),
            (
                "index.html",
                "<html><head><meta charset='shift_jis'></head><body>"
                "<p>日本語のページ</p><img src='https://ex.com/sj.png'></body></html>".encode(
                    "shift_jis"
                ),
                "https://ex.com/sj.png",
            ),
            (
                "style.css",
                "/* Café */ body{background:url(https://ex.com/css.png)}".encode(
                    "cp1252"
                ),
                "https://ex.com/css.png",
            ),
            (
                "index.html",
                (
                    "<html><head><!-- " + "x" * 5000 + " --></head><body>"
                    "<p>Educación</p><img src='https://ex.com/late.png'></body></html>"
                ).encode("cp1252"),
                "https://ex.com/late.png",
            ),
        ],
        ids=["cp1252-html", "shift_jis-html", "cp1252-css", "non-ascii-past-sample"],
    )
    def test_non_utf8_refs_rewritten_in_place(self, member, original, url):
        with _run_external_refs({member: original}, {url: _PNG_1x1}) as (
            out_dir,
            _fetched,
        ):
            pngs = [n for n in os.listdir(out_dir) if n.endswith(".png")]
            with open(os.path.join(out_dir, member), "rb") as f:
                rewritten = f.read()
        assert len(pngs) == 1
        assert rewritten == original.replace(url.encode(), pngs[0].encode())

    def test_encoding_python_lacks_falls_back_to_latin1(self):
        url = "https://ex.com/tw.png"
        original = f"<p>caf\xe9</p><img src='{url}'>".encode("latin-1")
        detected = {"encoding": "EUC-TW", "confidence": 0.99, "language": ""}
        with patch("chardet.detect", return_value=detected):
            with _run_external_refs({"index.html": original}, {url: _PNG_1x1}) as (
                out_dir,
                _fetched,
            ):
                pngs = [n for n in os.listdir(out_dir) if n.endswith(".png")]
                with open(os.path.join(out_dir, "index.html"), "rb") as f:
                    rewritten = f.read()
        assert len(pngs) == 1
        assert rewritten == original.replace(url.encode(), pngs[0].encode())

    @pytest.mark.parametrize(
        "url",
        [
            "https://ex.com/app.js",
            "https://ex.com/site.css",
            "https://ex.com/font.woff2",
            "https://ex.com/logo.svg",
            "https://ex.com/data.json",
            "https://ex.com/photo.png",
            "https://ex.com/clip.mp3",
        ],
        ids=["js", "css", "woff2", "svg", "json", "png", "mp3"],
    )
    @pytest.mark.parametrize(
        "split", [False, True], ids=["one-chunk", "leading-newline-chunk"]
    )
    def test_asset_answered_with_html_left_unrewritten(self, url, split):
        page = (
            f'<html><head><script src="{url}"></script>'
            f'<link rel="stylesheet" href="{url}"></head>'
            f'<body><img src="{url}"></body></html>'
        )
        not_found = "<html><body>Not Found</body></html>"

        def render_page(url, output_dir, **kwargs):
            with open(os.path.join(output_dir, "index.html"), "w") as f:
                f.write(not_found)

        with (
            patch.object(transfer, "render_page", render_page),
            _run_external_refs(
                {"index.html": page},
                {url: [b"\n", not_found.encode()] if split else not_found.encode()},
                content_types={url: "text/html; charset=utf-8"},
            ) as (out_dir, _fetched),
        ):
            assert sorted(os.listdir(out_dir)) == ["index.html"]
            with open(os.path.join(out_dir, "index.html")) as f:
                assert f.read() == page

    @pytest.mark.parametrize(
        "url,body,ext",
        [
            ("https://site.example/img.php?id=3", _PNG_1x1, ".png"),
            ("https://site.example/chart.php?id=3", _XML_SVG, ".svg"),
            ("https://site.example/chart.php?id=3", b"<!-- chart -->\n" + _SVG, ".svg"),
        ],
        ids=["png", "xml-svg", "comment-svg"],
    )
    def test_file_ref_answered_as_html_is_stored_by_type(self, url, body, ext):
        page = f'<html><body><img src="{url}"></body></html>'
        with (
            patch.object(config, "UPDATE", True),
            patch.object(
                transfer, "render_page", side_effect=AssertionError("rendered")
            ),
            _run_external_refs(
                {"index.html": page}, {url: body}, content_types={url: "text/html"}
            ) as (out_dir, _fetched),
        ):
            [asset] = [n for n in os.listdir(out_dir) if n != "index.html"]
            assert asset.endswith(ext)
            with open(os.path.join(out_dir, "index.html")) as f:
                assert f'src="{asset}"' in f.read()

    def test_html_ref_answered_as_html_is_rendered(self):
        url = "https://site.example/img.php?id=3"
        page = f'<html><body><img src="{url}"></body></html>'
        with (
            patch.object(config, "UPDATE", True),
            patch.object(
                transfer, "render_page", side_effect=fake_render_page()
            ) as render,
            _run_external_refs(
                {"index.html": page},
                {url: b"<!doctype html><html></html>"},
                content_types={url: "text/html"},
            ),
        ):
            assert render.call_count == 1

    @pytest.mark.parametrize(
        "url, content_type",
        [
            ("https://ex.com/captions.vtt", "text/vtt"),
            ("https://ex.com/captions?id=5", "text/vtt"),
            ("https://ex.com/subs.php?id=1", "text/vtt"),
            ("https://ex.com/subs.php?id=2", "application/ttml+xml"),
        ],
        ids=["vtt", "extensionless", "php", "php-ttml"],
    )
    def test_subtitle_ref_left_unrewritten(self, url, content_type):
        page = (
            f'<html><body><video src="https://ex.com/good.png"><track src="{url}"></video>'
            "</body></html>"
        )
        url_to_content = {
            url: b"WEBVTT\n\n00:00.000 --> 00:01.000\nHi\n",
            "https://ex.com/good.png": _PNG_1x1,
        }
        with _run_external_refs(
            {"index.html": page}, url_to_content, content_types={url: content_type}
        ) as (out_dir, _fetched):
            index = open(os.path.join(out_dir, "index.html")).read()
        assert f'src="{url}"' in index
        assert "https://ex.com/good.png" not in index

    def test_subtitle_ref_cached_by_subtitle_file_left_unrewritten(self, tmp_path):
        url = "https://ex.com/captions.vtt"
        vtt = b"WEBVTT\n\n00:00.000 --> 00:01.000\nHi\n"
        page = f'<html><body><video><track src="{url}"></video></body></html>'
        cache = FileCache(str(tmp_path / "cache"), forever=True)
        with patch.object(caching, "FILECACHE", cache):
            with fake_download_session({url: vtt}, {url: "text/vtt"}):
                assert SubtitleFile(url, language="en").process_file()
            with _run_external_refs({"index.html": page}, {}) as (out_dir, fetched):
                index = open(os.path.join(out_dir, "index.html")).read()
        assert fetched == []
        assert f'src="{url}"' in index

    def test_subtitle_ref_downloaded_by_download_file_left_unrewritten(self, tmp_path):
        url = "https://ex.com/captions.php"
        vtt = b"WEBVTT\n\n00:00.000 --> 00:01.000\nHi\n"
        page = f'<html><body><video><track src="{url}"></video></body></html>'
        cache = FileCache(str(tmp_path / "cache"), forever=True)
        with patch.object(caching, "FILECACHE", cache):
            with fake_download_session({url: vtt}, {url: "text/vtt"}):
                assert DownloadFile(url).process_file().endswith(".php")
            with _run_external_refs(
                {"index.html": page}, {url: vtt}, content_types={url: "text/vtt"}
            ) as (out_dir, _fetched):
                index = open(os.path.join(out_dir, "index.html")).read()
        assert f'src="{url}"' in index

    def test_css_recursion(self):
        url_to_content = {
            "https://ex.com/fonts.css": b"@font-face{src:url(https://ex.com/f.woff2)}",
            "https://ex.com/f.woff2": b"WOFF2BYTES",
        }
        files = {
            "index.html": '<html><head><link rel="stylesheet" href="style.css"></head><body>x</body></html>',
            "style.css": "@import 'https://ex.com/fonts.css';",
        }
        with _run_external_refs(files, url_to_content) as (out_dir, _fetched):
            names = os.listdir(out_dir)
            # Both the imported CSS and the font it references were fetched.
            assert any(n.endswith(".css") and n != "style.css" for n in names)
            assert any(n.endswith(".woff2") for n in names)

            # The woff2 reference inside the downloaded CSS was rewritten.
            css_name = next(n for n in names if n.endswith(".css") and n != "style.css")
            downloaded_css = open(os.path.join(out_dir, css_name)).read()
            assert "https://ex.com/f.woff2" not in downloaded_css

    def test_h5p_json(self):
        files = {
            "h5p.json": '{"title": "x"}',
            "content/content.json": '{"video":{"files":[{"path":"https://h5p.org/iv.png","mime":"image/png"}]}}',
        }
        with _run_external_refs(
            files,
            {"https://h5p.org/iv.png": _PNG_1x1},
            suffix=".h5p",
            mappers=(H5PContentMapper(),),
        ) as (out_dir, _fetched):
            content = json.load(open(os.path.join(out_dir, "content", "content.json")))
            new_path = content["video"]["files"][0]["path"]
            assert new_path != "https://h5p.org/iv.png"
            # The asset lives inside content/ and the rewritten path is
            # content-relative (no ../), the only form H5P.getPath resolves.
            assert not new_path.startswith("../")
            resolved = os.path.normpath(os.path.join(out_dir, "content", new_path))
            assert os.path.exists(resolved)

    def test_data_uri_exploded(self):
        """A ``data:`` URI is localized: decoded to a real file, ref rewritten.

        Runs the real ``FilePipeline`` — ``Base64FileHandler`` decodes the URI,
        so no network is needed.
        """
        data_uri = "data:image/png;base64," + base64.b64encode(_PNG_1x1).decode()
        files = {
            "index.html": '<html><body><img src="{}"></body></html>'.format(data_uri),
        }
        with _run_external_refs(files, {}) as (out_dir, _fetched):
            pngs = [n for n in os.listdir(out_dir) if n.endswith(".png")]
            assert len(pngs) == 1
            index = open(os.path.join(out_dir, "index.html")).read()
            assert "data:image/png" not in index
            assert 'src="{}"'.format(pngs[0]) in index

    def test_leaves_internal_refs(self):
        files = {
            "index.html": '<html><body><img src="images/local.png"></body></html>',
            "images/local.png": b"LOCAL",
        }
        with _run_external_refs(files, {}) as (out_dir, fetched):
            # No download was attempted for the relative reference.
            assert fetched == []
            index = open(os.path.join(out_dir, "index.html")).read()
            assert 'src="images/local.png"' in index


def _zipcontent_target(zip_name, member, ref):
    """``(zip, member)`` Kolibri's zipcontent serves for ``ref`` in ``member`` of ``zip_name``, else None."""
    parts = urlsplit(urljoin(f"/zipcontent/{zip_name}/{member}", ref)).path.split(
        "/", 3
    )
    if len(parts) < 4 or parts[1] != "zipcontent":
        return None
    return parts[2], unquote(parts[3])


def _as_bytes(files):
    return {
        name: content.encode("utf-8") if isinstance(content, str) else content
        for name, content in files.items()
    }


def _write_tree(directory, files):
    for member, content in _as_bytes(files).items():
        path = os.path.join(directory, member)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(content)


def _read_tree(directory):
    """``{member: bytes}`` for every file under ``directory``."""
    tree = {}
    for name in directory_member_names(directory):
        with open(os.path.join(directory, name), "rb") as fh:
            tree[name] = fh.read()
    return tree


def _refs(directory, member):
    """The references ``member`` of ``directory`` makes, in order."""
    with open(os.path.join(directory, member), encoding="utf-8") as fh:
        content = fh.read()
    return mapper_for(member).extract(content)


def _tempdir_is_case_insensitive():
    with tempfile.TemporaryDirectory() as tmp:
        probe = os.path.join(tmp, "probe")
        open(probe, "wb").close()
        return os.path.exists(os.path.join(tmp, "PROBE"))


# These fixtures hold paths differing only in case, which collide on macOS and Windows.
_needs_case_sensitive_fs = pytest.mark.skipif(
    _tempdir_is_case_insensitive(),
    reason="temp dir is case-insensitive",
)


@contextmanager
def _shared_extraction(files, leaves, outside=None):
    """Extract what ``leaves`` (key -> members, entry first) of a package of ``files`` share into ``dep.zip``.

    Yields ``(leaf_dirs, dep, rewritten)``: each leaf dir holds the members the
    leaf keeps, and ``dep`` is the dependency dir as ``{member: bytes}``.
    ``outside`` files are written beside the package.
    """
    with tempfile.TemporaryDirectory() as tmp:
        _write_tree(tmp, outside or {})
        package = IMSCPPackage(os.path.join(tmp, "package"))
        _write_tree(package.directory, files)
        closures = {key: package.closure(members) for key, members in leaves.items()}
        extractor = SharedAssetExtractor(
            package, {key: (closures[key], leaves[key][0]) for key in leaves}
        )
        dep_dir = os.path.join(tmp, "dep")
        os.makedirs(dep_dir)
        selected = extractor.select(dep_dir)
        leaf_dirs = {key: os.path.join(tmp, "leaves", key) for key in leaves}
        rewritten = set()
        for key, closure in closures.items():
            paths = {m: m for m in closure if m not in extractor.shared(key)}
            package.copy(paths, leaf_dirs[key])
            if selected and extractor.rewrite(key, leaf_dirs[key], paths, "dep.zip"):
                rewritten.add(key)
        yield leaf_dirs, _read_tree(dep_dir), rewritten


class TestSharedAssetExtractor:
    def test_css_referencing_unshared_image_stays(self):
        files = {}
        for key, bg in (("a", b"A"), ("b", b"B")):
            files[f"{key}/index.html"] = (
                '<link rel="stylesheet" href="site.css"><script src="../lib/x.js"></script>'
            )
            files[f"{key}/site.css"] = "body{background:url(bg.png)}"
            files[f"{key}/bg.png"] = bg
        files["lib/x.js"] = "X"
        leaves = {"a": ["a/index.html"], "b": ["b/index.html"]}
        with _shared_extraction(files, leaves) as (leaf_dirs, dep, _rewritten):
            assert list(dep) == ["lib/x.js"]
            for key, directory in leaf_dirs.items():
                tree = _read_tree(directory)
                for member in (f"{key}/site.css", f"{key}/bg.png"):
                    assert tree[member] == _as_bytes(files)[member]

    def test_css_stays_when_copies_reference_different_bytes(self):
        specs = {"a": ("x", b"A"), "b": ("y", b"B"), "c": ("x", b"A"), "d": ("y", b"B")}
        files = {}
        for key, (folder, bg) in specs.items():
            files[f"{key}/index.html"] = (
                f'<link rel="stylesheet" href="{folder}/site.css">'
            )
            files[f"{key}/{folder}/site.css"] = "body{background:url(bg.png)}"
            files[f"{key}/{folder}/bg.png"] = bg
        leaves = {key: [f"{key}/index.html"] for key in specs}
        with _shared_extraction(files, leaves) as (leaf_dirs, dep, _rewritten):
            assert sorted(dep) == ["a/x/bg.png", "b/y/bg.png"]
            for key, (folder, bg) in specs.items():
                css = f"{key}/{folder}/site.css"
                assert os.path.exists(os.path.join(leaf_dirs[key], css))
                (ref,) = _refs(leaf_dirs[key], css)
                zip_name, member = _zipcontent_target("leaf.zip", css, ref)
                assert zip_name == "dep.zip"
                assert dep[member] == bg

    def test_moved_css_points_at_canonical_copy(self):
        page = '<link rel="stylesheet" href="../s/site.css"><img src="../p/bg.png">'
        files = {
            "a/index.html": page,
            "b/index.html": page,
            "s/site.css": "body{background:url(../q/bg.png)}",
            "p/bg.png": _PNG_1x1,
            "q/bg.png": _PNG_1x1,
        }
        leaves = {"a": ["a/index.html"], "b": ["b/index.html"]}
        with _shared_extraction(files, leaves) as (_dirs, dep, _rewritten):
            assert sorted(dep) == ["p/bg.png", "s/site.css"]
            (ref,) = CSSMapper().extract(dep["s/site.css"].decode("utf-8"))
            assert posixpath.normpath(posixpath.join("s", ref)) == "p/bg.png"

    def test_rewritten_ref_keeps_encoding_query_and_fragment(self):
        page = '<img src="../img/my%20pic.png?v=2#top">'
        files = {"a/index.html": page, "b/index.html": page, "img/my pic.png": _PNG_1x1}
        leaves = {"a": ["a/index.html"], "b": ["b/index.html"]}
        with _shared_extraction(files, leaves) as (leaf_dirs, _dep, _rw):
            (ref,) = _refs(leaf_dirs["a"], "a/index.html")
            parts = urlsplit(ref)
            assert (parts.query, parts.fragment) == ("v=2", "top")
            assert _zipcontent_target("leaf.zip", "a/index.html", ref) == (
                "dep.zip",
                "img/my pic.png",
            )

    def test_reference_escaping_the_package_is_ignored(self):
        files = {
            "a/index.html": '<link rel="stylesheet" href="../site.css">',
            "b/index.html": '<link rel="stylesheet" href="../site.css">',
            "site.css": "body{background:url(../evil.png)}",
        }
        leaves = {"a": ["a/index.html"], "b": ["b/index.html"]}
        with _shared_extraction(files, leaves, {"evil.png": b"EVIL"}) as (
            leaf_dirs,
            dep,
            _rewritten,
        ):
            assert dep == {}
            evil = os.path.join(
                os.path.dirname(os.path.dirname(leaf_dirs["a"])), "evil.png"
            )
            with open(evil, "rb") as fh:
                assert fh.read() == b"EVIL"
            for key, directory in leaf_dirs.items():
                members = [f"{key}/index.html", "site.css"]
                assert _read_tree(directory) == {
                    m: _as_bytes(files)[m] for m in members
                }

    @_needs_case_sensitive_fs
    def test_paths_differing_in_case_stay_apart(self):
        files = {"img/h.png": b"X", "IMG/h.png": b"Y"}
        for key, folder in (("a", "img"), ("b", "IMG"), ("c", "img"), ("d", "IMG")):
            files[f"{key}/index.html"] = f'<img src="../{folder}/h.png">'
        leaves = {key: [f"{key}/index.html"] for key in "abcd"}
        with _shared_extraction(files, leaves) as (leaf_dirs, dep, rewritten):
            assert dep == {"img/h.png": b"X"}
            for key in ("b", "d"):
                assert _read_tree(leaf_dirs[key])["IMG/h.png"] == b"Y"
            assert rewritten == {"a", "c"}

    @_needs_case_sensitive_fs
    def test_file_and_directory_at_one_path_stay_apart(self):
        files = {"lib": b"X", "LIB/h.png": b"Y"}
        for key, ref in (
            ("a", "lib"),
            ("b", "LIB/h.png"),
            ("c", "lib"),
            ("d", "LIB/h.png"),
        ):
            files[f"{key}/index.html"] = f'<img src="../{ref}">'
        leaves = {key: [f"{key}/index.html"] for key in "abcd"}
        with _shared_extraction(files, leaves) as (leaf_dirs, dep, rewritten):
            assert dep == {"lib": b"X"}
            for key in ("b", "d"):
                assert _read_tree(leaf_dirs[key])["LIB/h.png"] == b"Y"
            assert rewritten == {"a", "c"}

    def test_html_pages_never_move(self):
        frameset = '<frameset><frame src="../nav.html"></frameset>'
        files = {
            "a/index.html": frameset,
            "b/index.html": frameset,
            "nav.html": '<a href="p.html">P</a>',
            "p.html": "<p>P</p>",
        }
        leaves = {key: [f"{key}/index.html", "nav.html", "p.html"] for key in "ab"}
        with _shared_extraction(files, leaves) as (leaf_dirs, dep, _rw):
            assert dep == {}
            for directory in leaf_dirs.values():
                assert {"nav.html", "p.html"} <= set(_read_tree(directory))

    def test_cp1252_page_rewritten_in_its_encoding(self):
        page_b = "<p>Café “x”</p><img src='../img/logo.png'>".encode("cp1252")
        files = {
            "a/index.html": '<img src="../img/logo.png">',
            "b/index.html": page_b,
            "img/logo.png": b"LOGO",
        }
        leaves = {"a": ["a/index.html"], "b": ["b/index.html"]}
        with _shared_extraction(files, leaves) as (leaf_dirs, dep, rewritten):
            assert dep == {"img/logo.png": b"LOGO"}
            assert rewritten == {"a", "b"}
            (ref,) = _refs(leaf_dirs["a"], "a/index.html")
            assert _read_tree(leaf_dirs["b"])["b/index.html"] == page_b.replace(
                b"../img/logo.png", ref.encode()
            )


class TestH5PContentMapper:
    """H5P ``content.json`` ``path`` extraction/rewriting.

    All H5P knowledge lives with the H5P handler, so its mapper is tested here
    rather than against the generic reference library. Every string value stored
    under a ``"path"`` key anywhere in the parsed JSON is a resource reference;
    non-``path`` strings are left alone even when they equal a mapped value.
    """

    CONTENT_JSON = (
        '{"video":{"files":['
        '{"path":"https://h5p.org/iv.mp4","mime":"video/mp4"},'
        '{"path":"images/local.png"}'
        "]}}"
    )

    def test_handles_only_content_json(self):
        mapper = H5PContentMapper()
        assert mapper.handles("content/content.json")
        assert not mapper.handles("h5p.json")
        assert not mapper.handles("content/other.json")

    def test_extract(self):
        mapper = H5PContentMapper()
        assert mapper.extract(self.CONTENT_JSON) == [
            "https://h5p.org/iv.mp4",
            "images/local.png",
        ]
        # Sanity check the fixture parses.
        assert json.loads(self.CONTENT_JSON)

    def test_rewrite(self):
        mapper = H5PContentMapper()
        rewritten = mapper.rewrite(
            self.CONTENT_JSON, {"https://h5p.org/iv.mp4": "_static/iv.mp4"}
        )
        files = json.loads(rewritten)["video"]["files"]
        assert files[0]["path"] == "_static/iv.mp4"
        # The local path was not mapped, so it is left unchanged.
        assert files[1]["path"] == "images/local.png"

    def test_rewrite_only_touches_path_keys(self):
        mapper = H5PContentMapper()
        # A non-"path" string that happens to equal a mapped value stays intact.
        content = '{"path":"a.mp4","label":"a.mp4"}'
        data = json.loads(mapper.rewrite(content, {"a.mp4": "_static/a.mp4"}))
        assert data["path"] == "_static/a.mp4"
        assert data["label"] == "a.mp4"


class TestHandlerExternalRefIntegration:
    """Task 6: conversion handlers opt into external-ref downloading before zipping."""

    def _process(self, file_cls, files, suffix):
        temp_archive = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
        temp_archive.close()
        try:
            _create_archive(temp_archive.name, files)
            return file_cls(temp_archive.name).process_file()
        finally:
            os.unlink(temp_archive.name)

    def test_html5_handler_downloads_external_refs(self):
        html = {"index.html": "<html><body><p>hi</p></body></html>"}
        with patch("ricecooker.utils.archive_assets.ArchiveProcessor") as spy:
            self._process(HTMLZipFile, html, ".zip")
        assert spy.call_count == 1
        _, kwargs = spy.call_args
        # The HTML5 handler passes the generic web mappers (HTML + CSS) and no
        # H5P mapper.
        assert kwargs["mappers"] == HTML5ConversionHandler.REFERENCE_MAPPERS
        assert not any(isinstance(m, H5PContentMapper) for m in kwargs["mappers"])

    def test_h5p_handler_scans_content_json(self):
        files = {
            "h5p.json": '{"title": "x"}',
            "content/content.json": '{"a": 1}',
        }
        with patch("ricecooker.utils.archive_assets.ArchiveProcessor") as spy:
            self._process(H5PFile, files, ".h5p")
        assert spy.call_count == 1
        _, kwargs = spy.call_args
        # The H5P handler adds an H5PContentMapper on top of the web defaults.
        assert kwargs["mappers"] == H5PConversionHandler.REFERENCE_MAPPERS
        assert any(isinstance(m, H5PContentMapper) for m in kwargs["mappers"])

    def test_epub_handler_scans_external_refs(self):
        # Every archive format now scans HTML/CSS for external refs, EPUB
        # included; the processor fires with the generic web mappers.
        files = {
            "mimetype": "application/epub+zip",
            "META-INF/container.xml": (
                '<?xml version="1.0"?>'
                '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="content.opf" '
                'media-type="application/oebps-package+xml"/></rootfiles></container>'
            ),
            "content.opf": (
                '<?xml version="1.0"?>'
                '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<dc:title>x</dc:title></metadata>"
                '<manifest><item id="c" href="c.html" media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="c"/></spine></package>'
            ),
            "c.html": "<html><body><p>hi</p></body></html>",
        }
        with patch("ricecooker.utils.archive_assets.ArchiveProcessor") as spy:
            self._process(EPubFile, files, ".epub")
        assert spy.call_count == 1
        _, kwargs = spy.call_args
        assert kwargs["mappers"] == EPUBConversionHandler.REFERENCE_MAPPERS

    def test_all_archive_handlers_declare_web_mappers(self):
        # Every archive format scans HTML/CSS; only H5P adds a format-specific
        # mapper on top.
        for handler_cls in (
            HTML5ConversionHandler,
            EPUBConversionHandler,
            KPUBConversionHandler,
            BloomConversionHandler,
        ):
            names = {type(m).__name__ for m in handler_cls.REFERENCE_MAPPERS}
            assert {"HTMLMapper", "CSSMapper"} <= names
            assert "H5PContentMapper" not in names
        assert any(
            isinstance(m, H5PContentMapper)
            for m in H5PConversionHandler.REFERENCE_MAPPERS
        )

    def test_html5_end_to_end_downloads_and_rewrites(self):
        files = {
            "index.html": '<html><body><img src="https://ex.com/a.png"></body></html>',
        }
        # Drive the whole HTMLZipFile.process_file path; only the download session
        # is faked, so the handler downloads and rewrites through its real pipeline.
        with fake_download_session({"https://ex.com/a.png": _PNG_1x1}):
            filename = self._process(HTMLZipFile, files, ".zip")

        # The produced archive contains the downloaded asset (next to index.html)
        # and a rewritten reference.
        with zipfile.ZipFile(config.get_storage_path(filename)) as zf:
            names = zf.namelist()
            assert any(n.endswith(".png") for n in names)
            index = zf.read("index.html").decode("utf-8")
            assert "https://ex.com" not in index

    @my_vcr.use_cassette
    def test_dead_external_ref_left_as_is(self):
        files = {
            "index.html": (
                '<html><body><p>x</p><script src="https://dead.example/app.js"></script>'
                '<script src="https://dead.example/lib"></script></body></html>'
            ),
        }
        with patch(
            "ricecooker.utils.pipeline.transfer.render_page",
            side_effect=fake_render_page(),
        ):
            filename = self._process(HTMLZipFile, files, ".zip")
        with zipfile.ZipFile(config.get_storage_path(filename)) as zf:
            index = zf.read("index.html").decode("utf-8")
        assert 'src="https://dead.example/app.js"' in index
        assert 'src="https://dead.example/lib"' in index

    def test_update_refetches_external_refs(self):
        url = "https://ex.com/refetched.png"
        files = {"index.html": f'<html><body><img src="{url}"></body></html>'}
        changed = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYPgPAAEDAQAIicLsAAAAAElFTkSuQmCC"
        )
        with fake_download_session({url: _PNG_1x1}):
            self._process(HTMLZipFile, files, ".zip")
        with (
            fake_download_session({url: changed}),
            patch.object(config, "UPDATE", True),
        ):
            filename = self._process(HTMLZipFile, files, ".zip")
        with zipfile.ZipFile(config.get_storage_path(filename)) as zf:
            pngs = [zf.read(n) for n in zf.namelist() if n.endswith(".png")]
        assert pngs == [changed]

    def test_update_does_not_reconvert_unchanged_external_refs(self):
        url = "https://ex.com/unchanged.png"
        files = {"index.html": f'<html><body><img src="{url}"></body></html>'}
        with fake_download_session({url: _PNG_1x1}):
            self._process(HTMLZipFile, files, ".zip")
        with (
            fake_download_session({url: _PNG_1x1}) as calls,
            patch.object(config, "UPDATE", True),
            patch.object(
                ImageConversionHandler,
                "handle_file",
                autospec=True,
                side_effect=ImageConversionHandler.handle_file,
            ) as convert,
        ):
            self._process(HTMLZipFile, files, ".zip")
        assert calls == [url]
        assert convert.call_count == 0


class TestKPUBPromotion:
    """A static-article HTML5 zip is promoted to a KPUB; interactive stays HTML5."""

    def _run(self, files, context=None):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "test.zip")
            _create_archive(path, files)
            return FilePipeline(default_context={}).execute(
                path, context=context, skip_cache=True
            )

    @pytest.mark.parametrize(
        "via_file,node_class",
        [
            (True, HTML5AppNode),
            (False, HTML5AppNode),
            (False, CustomNavigationNode),
        ],
    )
    def test_legacy_html5_apis_keep_static_zip_html5(self, via_file, node_class):
        node = _process_node(
            {"index.html": "<html><body><p>An article</p></body></html>"},
            via_file=via_file,
            node_class=node_class,
        )
        assert node.kind == node_class.kind
        assert [f.get_preset() for f in node.files] == [format_presets.HTML5_ZIP]

    def test_static_article_promoted_to_kpub(self):
        result = self._run(
            {
                "index.html": "<html><body><p>An article</p><img src='a.png'></body></html>"
            }
        )
        assert result[0].preset == format_presets.KPUB_ZIP
        assert result[0].filename.endswith(".kpub")
        assert result[0].content_node_metadata["kind"] == content_kinds.DOCUMENT

    def test_interactive_zip_stays_html5(self):
        result = self._run(
            {
                "index.html": "<html><body><p>App</p><script src='app.js'></script></body></html>",
                "app.js": "console.log('interactive');",
            }
        )
        assert result[0].preset == format_presets.HTML5_ZIP
        assert result[0].content_node_metadata["kind"] == content_kinds.HTML5

    @pytest.mark.parametrize(
        "files",
        [
            {
                "index.html": "<html><body><p>App</p><script>go();</script></body></html>"
            },
            # A content function sharing an LMS API name is not plumbing.
            {
                "index.html": "<html><body><button onclick='Initialize()'>Go</button>"
                "<script>function Initialize(){alert(1);}</script></body></html>"
            },
            # Neither is content code alongside an LMS call.
            {
                "index.html": "<html><body><p id='x'>SCO</p><script>LMSInitialize('');"
                "document.getElementById('x').innerHTML='Hi';</script></body></html>"
            },
            # Any page's script counts, not just the entry's.
            {
                "index.html": "<html><body><a href='p2.html'>Next</a></body></html>",
                "p2.html": "<html><body><script>go();</script></body></html>",
            },
        ],
    )
    def test_content_scripts_stay_html5(self, files):
        result = self._run(files)
        assert result[0].preset == format_presets.HTML5_ZIP

    def test_non_utf8_page_stays_html5_unaltered(self):
        index = (
            "<html><head><meta charset='iso-8859-1'></head>"
            "<body><p>Educación</p></body></html>"
        ).encode("latin-1")
        result = self._run({"index.html": index})
        assert result[0].preset == format_presets.HTML5_ZIP
        with zipfile.ZipFile(result[0].path) as zf:
            assert zf.read("index.html") == index

    def test_inline_lms_plumbing_stripped_and_promoted(self):
        result = self._run(
            {
                "index.html": "<html><body><p>Static SCO</p>"
                "<script>LMSInitialize('');</script></body></html>"
            }
        )
        assert result[0].preset == format_presets.KPUB_ZIP

    def test_scorm_boilerplate_stripped_and_promoted(self):
        # A static SCO whose only script is a SCORM wrapper: the plumbing carries
        # no content, so it is stripped and the page becomes a KPUB.
        result = self._run(
            {
                "index.html": (
                    "<html><body><p>Static SCO</p>"
                    "<script src='SCORM_API_wrapper.js'></script></body></html>"
                ),
                "SCORM_API_wrapper.js": "function LMSInitialize(){}",
            }
        )
        assert result[0].preset == format_presets.KPUB_ZIP
        with zipfile.ZipFile(result[0].path) as zf:
            assert zf.namelist() == ["index.html"]

    def test_css_member_stripped_and_promoted(self):
        # Unnecessary styling is not a reason to ship a whole HTML5 zip.
        result = self._run(
            {
                "index.html": (
                    "<html><head><link rel='stylesheet' href='style.css'></head>"
                    "<body><p>Styled</p></body></html>"
                ),
                "style.css": "p{color:red}",
            }
        )
        assert result[0].preset == format_presets.KPUB_ZIP
        with zipfile.ZipFile(result[0].path) as zf:
            assert zf.namelist() == ["index.html"]
            assert "style.css" not in zf.read("index.html").decode("utf-8")

    def test_downloaded_external_css_stripped_on_promotion(self):
        # Promotion is judged after reference resolution, so a stylesheet that was
        # downloaded into the archive is stripped rather than sealed into a .kpub.
        with fake_download_session({"https://ex.com/s.css": b"p{color:red}"}):
            result = self._run(
                {
                    "index.html": (
                        "<html><head>"
                        "<link rel='stylesheet' href='https://ex.com/s.css'>"
                        "</head><body><p>Prose</p></body></html>"
                    )
                }
            )
        assert result[0].preset == format_presets.KPUB_ZIP
        with zipfile.ZipFile(result[0].path) as zf:
            assert not any(n.endswith(".css") for n in zf.namelist())

    def test_non_index_entry_promoted_with_entry_hint(self):
        # A KPUB may name its entry point, so a static article at another path is
        # promoted and the entry recorded for the renderer.
        result = self._run({"article.html": "<html><body><p>Prose</p></body></html>"})
        assert result[0].preset == format_presets.KPUB_ZIP
        assert result[0].content_node_metadata["extra_fields"] == {
            "options": {"entry": "article.html"}
        }


_IMSCP_FIXTURE_DIR = os.path.join(
    os.path.dirname(__file__), "..", "testcontent", "imscp"
)


def _tree_dict_leaves(node):
    """Yield the content-leaf dicts (kind + files) of a decomposed tree dict."""
    children = node.get("children")
    if children is not None:
        for child in children:
            yield from _tree_dict_leaves(child)
    elif node.get("kind"):
        yield node


def _build_single_resource_imscp(
    path,
    href,
    index_html,
    extra_files=None,
    item_xml="",
    root="",
):
    """Write a minimal one-resource IMSCP package.

    ``item_xml`` is spliced inside the ``<item>`` (per-item LOM, a masteryscore).
    ``root`` wraps the whole package in a folder.
    """
    files = {unquote(href): index_html}
    file_entries = '<file href="{}"/>'.format(href)
    for name, content in (extra_files or {}).items():
        files[name] = content
        file_entries += '<file href="{}"/>'.format(name)
    files["imsmanifest.xml"] = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<manifest xmlns="http://www.imsproject.org/xsd/imscp_rootv1p1p2" '
        'xmlns:adlcp="http://www.adlnet.org/xsd/adlcp_rootv1p2" identifier="MAN">'
        '<organizations default="ORG">'
        '<organization identifier="ORG"><title>Org</title>'
        '<item identifier="ITEM" identifierref="RES"><title>Leaf</title>'
        "{}</item>"
        "</organization></organizations>"
        '<resources><resource identifier="RES" type="webcontent" href="{}">'
        "{}</resource></resources>"
        "</manifest>"
    ).format(item_xml, href, file_entries)
    _create_archive(path, {root + name: content for name, content in files.items()})


_QTI3 = "http://www.imsglobal.org/xsd/imsqtiasi_v3p0"


def _qti_item(identifier, body="", head=""):
    return (
        f'<qti-assessment-item xmlns="{_QTI3}" identifier="{identifier}" title="{identifier}" '
        'adaptive="false" time-dependent="false">'
        '<qti-response-declaration identifier="RESPONSE" cardinality="single" base-type="identifier">'
        "<qti-correct-response><qti-value>A</qti-value></qti-correct-response>"
        f"</qti-response-declaration>{head}<qti-item-body>{body}"
        '<qti-choice-interaction response-identifier="RESPONSE" max-choices="1">'
        '<qti-simple-choice identifier="A">A</qti-simple-choice></qti-choice-interaction>'
        '</qti-item-body><qti-response-processing template="https://purl.imsglobal.org/spec/qti/v3p0/rptemplates/match_correct"/>'
        "</qti-assessment-item>"
    )


def _qti_refs(*hrefs, tag="qti-assessment-item-ref"):
    return "".join(
        f'<{tag} identifier="ref{i}" href="{href}"/>' for i, href in enumerate(hrefs)
    )


def _qti_test(identifier, refs_xml):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<qti-assessment-test xmlns="{_QTI3}" identifier="{identifier}" title="{identifier}">'
        '<qti-test-part identifier="P" navigation-mode="linear" submission-mode="individual">'
        f'<qti-assessment-section identifier="S" title="S" visible="true">{refs_xml}'
        "</qti-assessment-section></qti-test-part></qti-assessment-test>"
    )


def _qti2_item(identifier, body="", head="", version="v2p1"):
    """The QTI 2.x twin of ``_qti_item``."""
    namespace = f"http://www.imsglobal.org/xsd/imsqti_{version}"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<assessmentItem xmlns="{namespace}" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        f'xsi:schemaLocation="{namespace} http://www.imsglobal.org/xsd/qti/qti{version}/imsqti_{version}.xsd" '
        f'identifier="{identifier}" title="{identifier}" adaptive="false" timeDependent="false">'
        '<responseDeclaration identifier="RESPONSE" cardinality="single" baseType="identifier">'
        "<correctResponse><value>A</value></correctResponse>"
        f"</responseDeclaration>{head}<itemBody>{body}"
        '<choiceInteraction responseIdentifier="RESPONSE" maxChoices="1">'
        '<simpleChoice identifier="A">A</simpleChoice></choiceInteraction>'
        f'</itemBody><responseProcessing template="http://www.imsglobal.org/question/qti_{version}/rptemplates/match_correct"/>'
        "</assessmentItem>"
    )


# HTML <label> shares its name with qti-label; MathML must keep its own names.
_QTI2_BODY = (
    '<p><label>L</label><math xmlns="http://www.w3.org/1998/Math/MathML"><mi>x</mi></math>'
    '<img src="../images/pic.png" alt=""/></p>'
)


@contextmanager
def _qti_package(resources, files):
    """Zip ``files`` under a QTI manifest of ``(identifier, type, href)`` resources."""
    manifest = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<manifest xmlns="http://www.imsglobal.org/xsd/qti/qtiv3p0/imscp_v1p1" '
        'identifier="MAN"><organizations/><resources>{}</resources></manifest>'
    ).format(
        "".join(
            f'<resource identifier="{identifier}" type="{type_}" href="{href}">'
            f'<file href="{href}"/></resource>'
            for identifier, type_, href in resources
        )
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "package.zip")
        _create_archive(path, {"imsmanifest.xml": manifest, **files})
        yield path


_ARTICLE_HTML = "<html><body><h1>Title</h1><p>Prose.</p></body></html>"

_PADDING = "<!-- " + "x" * 5000 + " -->"

# Per-item LOM covering every mapped section: general, educational, rights and
# lifeCycle contributors.
_LOM_ITEM_XML = (
    "<metadata><lom>"
    "<general><keyword><langstring>databases</langstring></keyword>"
    "<description><langstring>A short article.</langstring></description>"
    "</general>"
    "<educational><learningResourceType><value>"
    "<langstring>narrative text</langstring></value></learningResourceType>"
    "</educational>"
    "<rights><description><langstring>"
    "Creative Commons Attribution-ShareAlike 4.0"
    "</langstring></description></rights>"
    "<lifeCycle><contribute><role><value><langstring>author</langstring>"
    "</value></role><entity>FN:Ada Lovelace</entity></contribute>"
    "{}</lifeCycle>"
    "</lom></metadata>"
)
_CONTENT_PROVIDER_XML = (
    "<contribute><role><value><langstring>content provider</langstring>"
    "</value></role><entity>ORG:Analytical Press</entity></contribute>"
)


def _build_imscp(path, resources, files):
    """Write a package of ``files`` with one item per ``(identifier, href, extra hrefs)`` resource."""
    items = "".join(
        '<item identifier="ITEM_{0}" identifierref="{0}"><title>{0}</title></item>'.format(
            identifier
        )
        for identifier, _href, _extra in resources
    )
    declared = "".join(
        '<resource identifier="{}" type="webcontent" href="{}">{}</resource>'.format(
            identifier,
            href,
            "".join('<file href="{}"/>'.format(h) for h in [href, *extra]),
        )
        for identifier, href, extra in resources
    )
    manifest = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<manifest xmlns="http://www.imsproject.org/xsd/imscp_rootv1p1p2" identifier="MAN">'
        '<organizations default="ORG"><organization identifier="ORG"><title>Org</title>'
        "{}</organization></organizations><resources>{}</resources></manifest>"
    ).format(items, declared)
    _create_archive(path, {**files, "imsmanifest.xml": manifest})


def _zip_refs(path):
    """``(member, ref)`` for every local reference a mapped member of the zip at ``path`` makes."""
    with zipfile.ZipFile(path) as zf:
        for member in zf.namelist():
            mapper = mapper_for(member)
            if mapper is None:
                continue
            for ref in mapper.extract(zf.read(member).decode("utf-8")):
                if is_external_url(ref) or is_data_uri(ref) or not urlsplit(ref).path:
                    continue
                yield member, ref


def _unresolved_references(zips):
    """``(zip, member, ref)`` for each ref in ``zips`` ({filename: path}) zipcontent can't serve from them."""
    namelists = {}
    for name, path in zips.items():
        with zipfile.ZipFile(path) as zf:
            namelists[name] = set(zf.namelist())
    unresolved = []
    for name, path in zips.items():
        for member, ref in _zip_refs(path):
            target = _zipcontent_target(name, member, ref)
            if target is None or target[1] not in namelists.get(target[0], ()):
                unresolved.append((name, member, ref))
    return unresolved


def _reachable(zips, zip_name, member):
    """``(zip, member)`` pairs zipcontent serves by following refs from ``member`` of ``zip_name``."""
    refs = {name: defaultdict(list) for name in zips}
    for name, path in zips.items():
        for source, ref in _zip_refs(path):
            refs[name][source].append(ref)
    seen = set()
    pending = [(zip_name, member)]
    while pending:
        name, source = pending.pop()
        for ref in refs.get(name, {}).get(source, ()):
            target = _zipcontent_target(name, source, ref)
            if target is not None and target not in seen:
                seen.add(target)
                pending.append(target)
    return seen


def _page(body, head=""):
    return f"<html><head>{head}</head><body>{body}</body></html>"


_SCO1 = ("SCO1", "sco1/index.html", ["sco1/private.png", "sco1/unused.txt"])
_SCO2 = ("SCO2", "sco2/pages/page.html", ["sco2/unused.txt"])
_SCO3 = ("SCO3", "sco3/index.html", ["sco3/app.js"])
_STATIC = ("STATIC", "static/article.html", [])
_SHARED_RESOURCES = [_SCO1, _SCO2, _STATIC]
_SHARED_FILES = {
    "sco1/index.html": _page(
        '<p>One.</p><img src="private.png">',
        '<link rel="stylesheet" href="../css/site.css"><script src="../lib/jquery.js"></script>',
    ),
    "sco1/private.png": b"PRIVATE",
    "sco1/unused.txt": "unused",
    "sco2/pages/page.html": _page(
        "<p>Two.</p>",
        '<link rel="stylesheet" href="../../css/site.css"><script src="../../lib2/jquery.js"></script>',
    ),
    "sco2/unused.txt": "unused",
    "sco3/index.html": _page("<p>Three.</p>", '<script src="app.js"></script>'),
    "sco3/app.js": "/* app */",
    "static/article.html": _page(
        '<h1>Static</h1><p>Prose.</p><img src="../img/bg.png">'
    ),
    "css/site.css": "body{background:url(../img/bg.png)}",
    "img/bg.png": _PNG_1x1,
    "lib/jquery.js": "/* jquery */",
    "lib2/jquery.js": "/* jquery */",
}


def _decompose_package(resources, files, pipeline=None, downloads=None, context=None):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "package.zip")
        _build_imscp(path, resources, files)
        # skip_cache doesn't reach the per-leaf runs, so give them a fresh cache.
        cache = FileCache(os.path.join(tmp, "cache"), forever=True)
        with (
            fake_download_session(downloads or {}),
            patch.object(caching, "FILECACHE", cache),
        ):
            result = (pipeline or FilePipeline()).execute(
                path, context=context, skip_cache=True
            )
    return result[0].content_node_metadata


def _leaves_by_title(tree):
    return {leaf["title"]: leaf for leaf in _tree_dict_leaves(tree)}


def _filenames(leaf):
    return {f["filename"] for f in leaf["files"]}


def _primary_file(leaf):
    """The file dict of the zip ``leaf`` is sealed into."""
    (primary,) = [
        f for f in leaf["files"] if f["preset"] != format_presets.HTML5_DEPENDENCY_ZIP
    ]
    return primary


def _primary_members(leaf):
    return _zip_members(_primary_file(leaf)["path"])


def _tree_files(tree):
    return [f for leaf in _tree_dict_leaves(tree) for f in leaf["files"]]


def _tree_zips(tree):
    """``{filename: storage path}`` of every file ``tree``'s leaves carry."""
    return {f["filename"]: f["path"] for f in _tree_files(tree)}


def _dependency_filenames(tree):
    return {
        f["filename"]
        for f in _tree_files(tree)
        if f["preset"] == format_presets.HTML5_DEPENDENCY_ZIP
    }


def _dependency_filename(tree):
    """The one dependency zip ``tree``'s leaves share."""
    filenames = _dependency_filenames(tree)
    assert len(filenames) == 1, filenames
    return filenames.pop()


def _zip_members(path):
    with zipfile.ZipFile(path) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


_VIDEO_FILES = {
    "v1/index.html": _page(
        '<p>v1</p><video src="../media/clip.mp4"></video><video src="own.mp4"></video>',
        '<script src="../lib/jquery.js"></script>',
    ),
    "v2/index.html": _page(
        '<p>v2</p><video src="../media/clip.mp4"></video>',
        '<script src="../lib/jquery.js"></script>',
    ),
    "v1/own.mp4": b"OWN",
    "media/clip.mp4": b"CLIP",
    "lib/jquery.js": "/* jquery */",
}
_VIDEO_RESOURCES = [
    ("V1", "v1/index.html", ["v1/own.mp4"]),
    ("V2", "v2/index.html", []),
]


def _expanded_node(chef_license, copyright_holder=True, item_xml=None):
    """Expand a one-article LOM package through ContentNode, which becomes the article."""
    if item_xml is None:
        item_xml = _LOM_ITEM_XML.format(
            _CONTENT_PROVIDER_XML if copyright_holder else ""
        )
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "meta.zip")
        _build_single_resource_imscp(
            path, "article.html", _ARTICLE_HTML, item_xml=item_xml
        )
        return _processed_package_node(path, chef_license)


def _processed_package_node(path, chef_license):
    node = ContentNode(
        source_id="pkg",
        title="Pkg",
        license=chef_license,
        uri=path,
        pipeline=FilePipeline(),
    )
    node.process_files()
    return node


class TestIMSCPDecomposition:
    """The IMSCP handler decomposes a package into a native node subtree."""

    def _run(self, zip_name):
        path = os.path.join(_IMSCP_FIXTURE_DIR, zip_name)
        # Any external reference inside a resource fails gracefully (left
        # unrewritten) instead of hitting the network, keeping the test hermetic.
        with fake_download_session({}):
            result = FilePipeline().execute(path, skip_cache=True)
        return result[0].content_node_metadata

    def _decompose(self, *args, **kwargs):
        """Decompose a synthetic one-resource package and return its tree."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "package.zip")
            _build_single_resource_imscp(path, *args, **kwargs)
            return (
                FilePipeline().execute(path, skip_cache=True)[0].content_node_metadata
            )

    def _decompose_items(self, items_xml, resources):
        """Decompose a package of ``items_xml`` over ``{identifier: href}`` article
        resources (``.xml`` hrefs are QTI) and return its tree."""
        files = {
            "imsmanifest.xml": (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<manifest xmlns="http://www.imsproject.org/xsd/imscp_rootv1p1p2" '
                'identifier="MAN"><organizations default="ORG">'
                '<organization identifier="ORG">{}</organization></organizations>'
                "<resources>{}</resources></manifest>"
            ).format(
                items_xml,
                "".join(
                    '<resource identifier="{}" type="{}" href="{}">'
                    '<file href="{}"/></resource>'.format(
                        identifier,
                        "imsqti_xmlv1p2" if href.endswith(".xml") else "webcontent",
                        href,
                        href,
                    )
                    for identifier, href in resources.items()
                ),
            )
        }
        files.update({href: _ARTICLE_HTML for href in resources.values()})
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "package.zip")
            _create_archive(path, files)
            return (
                FilePipeline().execute(path, skip_cache=True)[0].content_node_metadata
            )

    def test_hot_potatoes_package_rejected(self):
        # test_quiz is a Hot Potatoes JQuiz SCO: its only leaf is rejected, so the
        # package fails rather than becoming an empty topic.
        with pytest.raises(InvalidFileException, match="every resource was rejected"):
            self._run("test_quiz.zip")

    @pytest.mark.parametrize(
        "index_html,item_xml",
        [
            # A mastery score on the item means the resource is graded.
            (_ARTICLE_HTML, "<adlcp:masteryscore>80</adlcp:masteryscore>"),
            # So does writing a score, even though doing so goes through the LMS
            # API calls that are otherwise discounted as plumbing.
            (
                "<html><body><p>Task</p>"
                '<script>LMSSetValue("cmi.core.score.raw", 80);</script></body></html>',
                "",
            ),
        ],
    )
    def test_assessment_resource_rejected(self, index_html, item_xml):
        with pytest.raises(InvalidFileException, match="every resource was rejected"):
            self._decompose("page.html", index_html, item_xml=item_xml)

    def test_rejected_package_node_carries_pipeline_error(self):
        with pytest.raises(
            InvalidNodeException, match="every resource was rejected"
        ) as excinfo:
            _expanded_node(
                get_license(licenses.PUBLIC_DOMAIN),
                item_xml="<adlcp:masteryscore>80</adlcp:masteryscore>",
            )
        assert os.path.abspath(config.STORAGE_DIRECTORY) not in str(excinfo.value)

    @pytest.mark.parametrize(
        "manifest",
        [
            "<manifest",
            '<?xml version="1.0" encoding="bogus"?><manifest/>',
            '<?xml version="1.0" encoding="undefined"?><manifest/>',
        ],
        ids=["malformed", "unknown-encoding", "unusable-codec"],
    )
    def test_unparseable_manifest_error_omits_storage_path(self, tmp_path, manifest):
        path = str(tmp_path / "package.zip")
        _create_archive(path, {"imsmanifest.xml": manifest})
        with pytest.raises(
            InvalidNodeException, match="could not be parsed"
        ) as excinfo:
            _processed_package_node(path, get_license(licenses.PUBLIC_DOMAIN))
        assert "\n" not in str(excinfo.value)
        assert os.path.abspath(config.STORAGE_DIRECTORY) not in str(excinfo.value)

    def test_gitta_has_multiple_html5_leaves(self):
        tree = self._run("gitta_ims.zip")
        leaves = list(_tree_dict_leaves(tree))
        assert len(leaves) > 1
        assert all(leaf["kind"] == content_kinds.HTML5 for leaf in leaves)
        assert all(leaf["title"].strip() for leaf in leaves)
        # Topic items carry pages of their own (the unit introductions).
        assert "Definition of Terms" in {leaf["title"] for leaf in leaves}

        # gitta's resources declare no <file> members at all and their entry
        # points sit deep in the package, so a leaf sealed from the manifest
        # alone would be an unstyled orphan page. The assets each entry
        # references are staged with it, and every leaf shares the templates.
        dependency = _dependency_filename(tree)
        assert all(dependency in _filenames(leaf) for leaf in leaves)
        zips = _tree_zips(tree)
        assert _unresolved_references(zips) == []

        entry = (
            leaves[0].get("extra_fields", {}).get("options", {}).get("entry")
            or "index.html"
        )
        assert entry in _primary_members(leaves[0])
        leaf_zip = _primary_file(leaves[0])["filename"]
        reached = {member for _zip, member in _reachable(zips, leaf_zip, entry)}
        assert any(m.endswith(".css") for m in reached)
        assert any(m.endswith((".gif", ".png", ".jpg")) for m in reached)

    def test_wrapped_media_becomes_a_media_node(self, video_file):
        with open(video_file.path, "rb") as fh:
            mp4 = fh.read()
        tree = self._decompose(
            "page.html",
            "<html><body><video src='clip.mp4'></video></body></html>",
            {"clip.mp4": mp4},
        )
        leaves = list(_tree_dict_leaves(tree))
        assert len(leaves) == 1
        assert leaves[0]["kind"] == content_kinds.VIDEO
        assert any(f["filename"].endswith(".mp4") for f in leaves[0]["files"])

    @pytest.mark.parametrize(
        "index_html",
        [
            "<html><body><h1>Title</h1><p>Prose here.</p>"
            "<img src='pic.png'></body></html>",
            # Kolibri has no image content kind, so a page wrapping a single
            # picture stays the article it already is rather than collapsing to a
            # media node that could not exist.
            "<html><body><img src='pic.png'></body></html>",
        ],
    )
    def test_static_article_becomes_kpub(self, index_html):
        tree = self._decompose("article.html", index_html, {"pic.png": _PNG_1x1})
        leaves = list(_tree_dict_leaves(tree))
        assert len(leaves) == 1
        assert leaves[0]["kind"] == content_kinds.DOCUMENT
        assert any(f["preset"] == format_presets.KPUB_ZIP for f in leaves[0]["files"])

    def test_lom_metadata_lands_on_the_expanded_node(self):
        # Through the real consumer: LOM general/educational/rights/lifeCycle
        # metadata maps onto the decomposed leaf's own content-node fields, and its
        # license (with the copyright holder LOM names) overrides the chef's.
        leaf = _expanded_node(get_license("CC BY", copyright_holder="Pkg holder"))
        # A lone resource needs no folder: the declared node becomes it.
        assert leaf.kind == content_kinds.DOCUMENT
        assert leaf.children == []
        assert leaf.source_id == "pkg"
        assert leaf.license.license_id == licenses.CC_BY_SA
        assert leaf.license.copyright_holder == "Analytical Press"
        assert leaf.learning_activities == [learning_activities.READ]
        assert leaf.resource_types == [resource_type.TEXTBOOK]
        assert leaf.tags == ["databases"]
        assert leaf.author == "Ada Lovelace"
        assert leaf.description == "A short article."

    def test_inferred_license_needing_a_holder_is_ignored(self):
        # The LOM names CC BY-SA but nobody to attribute it to. Applying it would
        # fail node validation and abort the whole channel, so the chef's license
        # is kept instead.
        leaf = _expanded_node(
            get_license(licenses.PUBLIC_DOMAIN), copyright_holder=False
        )
        assert leaf.kind == content_kinds.DOCUMENT
        assert leaf.license.license_id == licenses.PUBLIC_DOMAIN

    def test_manifest_href_traversal_is_rejected(self):
        # A manifest whose href points outside the extracted package (a hostile
        # ../ traversal) must not read that file into the decomposed output: the
        # resource is dropped, leaving nothing to decompose.
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "evil.zip")
            manifest = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<manifest xmlns="http://www.imsproject.org/xsd/imscp_rootv1p1p2" '
                'identifier="MAN">'
                '<organizations default="ORG">'
                '<organization identifier="ORG"><title>Org</title>'
                '<item identifier="ITEM" identifierref="RES"><title>Leaf</title></item>'
                "</organization></organizations>"
                '<resources><resource identifier="RES" type="webcontent" '
                'href="../../../../../../../../etc/passwd"></resource></resources>'
                "</manifest>"
            )
            _create_archive(path, {"imsmanifest.xml": manifest})
            with pytest.raises(
                InvalidFileException, match="every resource was rejected"
            ):
                FilePipeline().execute(path, skip_cache=True)

    @pytest.mark.parametrize("href", ["sco/intro.html", "sco/intro.htm"])
    def test_nested_index_is_the_entry(self, href):
        tree = self._decompose(
            href,
            _ARTICLE_HTML,
            {"sco/p2.html": _ARTICLE_HTML, "shared/pic.png": _PNG_1x1},
        )
        (leaf,) = _tree_dict_leaves(tree)
        assert leaf["extra_fields"]["options"]["entry"] == href

    @pytest.mark.parametrize("href", ["index.html", "sco/index.html"])
    def test_index_entry_uploads_no_options(self, href):
        (leaf,) = _tree_dict_leaves(self._decompose(href, _ARTICLE_HTML))
        assert "extra_fields" not in leaf

    @pytest.mark.parametrize(
        "html",
        [
            "<html><head></head><body></body></html>",
            "<html><frameset><frame src='index.html'></frameset></html>",
        ],
    )
    def test_bodiless_href_beside_index_is_dropped(self, html):
        files = {
            "sco/launch.html": html,
            "sco/index.html": _page("<p>Body.</p>"),
            "other/page.html": _page("<p>Other.</p>"),
        }
        tree = _decompose_package(
            [
                ("SCO", "sco/launch.html", ["sco/index.html"]),
                ("OTHER", "other/page.html", []),
            ],
            files,
        )
        assert list(_leaves_by_title(tree)) == ["OTHER"]

    def test_uri_encoded_href_resolves(self):
        tree = self._decompose("my%20page.html", _ARTICLE_HTML)
        assert len(list(_tree_dict_leaves(tree))) == 1

    def test_package_in_wrapping_folder_decomposes(self):
        tree = self._decompose("page.html", _ARTICLE_HTML, root="course/")
        assert len(list(_tree_dict_leaves(tree))) == 1

    def test_multilingual_title_is_one_string(self):
        tree = self._decompose_items(
            "<item identifier='A' identifierref='R1'><metadata><lom><general><title>"
            "<langstring xml:lang='en'>English</langstring>"
            "<langstring xml:lang='fr'>Français</langstring>"
            "</title></general></lom></metadata></item>",
            {"R1": "a.html"},
        )
        (leaf,) = tree["children"]
        assert leaf["title"] == "English"

    @pytest.mark.parametrize(
        "codec,titles,lead,gap",
        [
            ("cp1252", ("Educación física", "Maria’s class"), "", ""),
            ("cp1252", ("Educación física", "Maria’s class"), _PADDING, ""),
            ("cp1252", ("Educación física", "Maria’s class"), "", _PADDING),
            ("cp1251", ("Урок", "Привет мир"), "", ""),
        ],
        ids=["early", "late", "late-cp1252-only-byte", "cyrillic"],
    )
    def test_manifest_misdeclared_as_utf8_keeps_titles(self, codec, titles, lead, gap):
        manifest = (
            '<?xml version="1.0" encoding="UTF-8"?>{}'
            '<manifest xmlns="http://www.imsproject.org/xsd/imscp_rootv1p1p2" '
            'identifier="MAN"><organizations default="ORG">'
            '<organization identifier="ORG">'
            "<item identifier='A' identifierref='R1'><title>{}</title></item>{}"
            "<item identifier='B' identifierref='R2'><title>{}</title></item>"
            "</organization></organizations><resources>"
            '<resource identifier="R1" type="webcontent" href="a.html">'
            '<file href="a.html"/></resource>'
            '<resource identifier="R2" type="webcontent" href="b.html">'
            '<file href="b.html"/></resource></resources></manifest>'
        ).format(lead, titles[0], gap, titles[1])
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "package.zip")
            _create_archive(
                path,
                {
                    "imsmanifest.xml": manifest.encode(codec),
                    "a.html": _ARTICLE_HTML,
                    "b.html": _ARTICLE_HTML,
                },
            )
            tree = (
                FilePipeline().execute(path, skip_cache=True)[0].content_node_metadata
            )
        assert [leaf["title"] for leaf in tree["children"]] == list(titles)

    def test_nested_resources_collapse_into_one_folder(self):
        # Single-child wrappers (organization, A, B) and a folder left with one
        # resource after a rejection (C) are all collapsed away; a folder left
        # with none (D) is dropped.
        tree = self._decompose_items(
            "<item identifier='A'><title>A</title>"
            "<item identifier='B'><title>B</title>"
            "<item identifier='P1' identifierref='R1'><title>P1</title></item>"
            "<item identifier='C'><title>C</title>"
            "<item identifier='P2' identifierref='R2'><title>P2</title></item>"
            "<item identifier='Q' identifierref='QTI'><title>Q</title></item>"
            "</item>"
            "<item identifier='D'><title>D</title>"
            "<item identifier='Q2' identifierref='QTI'><title>Q2</title></item>"
            "</item></item></item>",
            {"R1": "p1.html", "R2": "p2.html", "QTI": "q.xml"},
        )
        assert [child["title"] for child in tree["children"]] == ["P1", "P2"]
        assert all(
            child["kind"] == content_kinds.DOCUMENT for child in tree["children"]
        )

    def test_ims_md_metadata_lands_on_the_expanded_node(self):
        # IMS MD 1.2 (SCORM 1.2) lowercases element names, capitalises
        # vocabulary terms, and wraps contributors' vCards in <centity>.
        leaf = _expanded_node(
            get_license("CC BY", copyright_holder="Pkg holder"),
            item_xml="<metadata><lom>"
            "<educational><learningresourcetype><value>"
            "<langstring>Narrative Text</langstring></value></learningresourcetype>"
            "</educational>"
            "<lifecycle><contribute><role><value><langstring>Author</langstring>"
            "</value></role><centity><vcard>BEGIN:VCARD VERSION:3.0 "
            "FN:Ada Lovelace N:Lovelace;Ada END:VCARD</vcard></centity>"
            "</contribute></lifecycle>"
            "</lom></metadata>",
        )
        assert leaf.learning_activities == [learning_activities.READ]
        assert leaf.author == "Ada Lovelace"

    def test_rights_description_keeps_the_inherited_holder(self):
        leaf = _expanded_node(
            get_license("CC BY", copyright_holder="Pkg holder"),
            item_xml="<metadata><lom><rights><description>"
            "<langstring>Some rights text</langstring>"
            "</description></rights></lom></metadata>",
        )
        assert leaf.license.copyright_holder == "Pkg holder"

    def test_packages_sharing_identifiers_expand_distinctly(self):
        manifest = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<manifest xmlns="http://www.imsproject.org/xsd/imscp_rootv1p1p2" '
            'identifier="MAN"><organizations default="ORG">'
            '<organization identifier="ORG"><title>Org</title>'
            "<item identifier='ITEMA' identifierref='RA'><title>A</title></item>"
            "<item identifier='ITEMB' identifierref='RB'><title>B</title></item>"
            "</organization></organizations><resources>"
            '<resource identifier="RA" type="webcontent" href="a.html">'
            '<file href="a.html"/></resource>'
            '<resource identifier="RB" type="webcontent" href="b.html">'
            '<file href="b.html"/></resource>'
            "</resources></manifest>"
        )
        channel = ChannelNode("channel", "example.org", "Channel")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "package.zip")
            _create_archive(
                path,
                {
                    "imsmanifest.xml": manifest,
                    "a.html": _ARTICLE_HTML,
                    "b.html": _ARTICLE_HTML,
                },
            )
            for source_id in ("math-course", "history-course"):
                node = ContentNode(
                    source_id=source_id,
                    title=source_id,
                    license=get_license("CC BY", copyright_holder="Holder"),
                    uri=path,
                    pipeline=FilePipeline(),
                )
                channel.add_child(node)
                node.process_files()
        # The chef's title wins over the organization's.
        assert [node.title for node in channel.children] == [
            "math-course",
            "history-course",
        ]
        leaves = [leaf for node in channel.children for leaf in node.children]
        assert len(leaves) == 4
        assert len({leaf.get_content_id() for leaf in leaves}) == 4

    def test_legacy_html5_apis_keep_the_package_whole(self):
        path = os.path.join(_IMSCP_FIXTURE_DIR, "eventos.zip")
        node = HTML5AppNode(
            source_id="eventos",
            title="Eventos",
            license=get_license("CC BY", copyright_holder="ESSI"),
            files=[HTMLZipFile(path)],
        )
        with fake_download_session({}):
            node.process_files()
        assert node.kind == content_kinds.HTML5
        assert node.children == []
        with zipfile.ZipFile(config.get_storage_path(node.files[0].filename)) as zf:
            # Processed as an HTML5 zip rather than uploaded raw.
            assert "imsmanifest.xml" in zf.namelist()
        node.validate()

    def test_end_to_end_node_expansion(self):
        # A ContentNode whose uri is an IMSCP package expands into a TOPIC subtree
        # of processed leaves, whose files are queued for upload.
        path = os.path.join(_IMSCP_FIXTURE_DIR, "eventos.zip")
        node = ContentNode(
            source_id="eventos",
            title="Eventos",
            license=get_license("CC BY", copyright_holder="ESSI"),
            uri=path,
            pipeline=FilePipeline(),
        )
        channel = ChannelNode("eventos-channel", "example.org", "Channel")
        channel.add_child(node)
        with fake_download_session({}):
            files_to_upload = ChannelManager(channel).process_tree()
        assert node.kind == content_kinds.TOPIC
        assert node.files == []
        # The single organization and its root item are collapsed into the node.
        assert (
            node.children[0].title == "Evento's Solutions, servicios integrales (ESSI)"
        )
        topics = [node]
        for topic in topics:
            topics += [c for c in topic.children if c.kind == content_kinds.TOPIC]
        assert all(len(topic.children) != 1 for topic in topics)

        leaves = node.get_non_topic_descendants()
        assert leaves
        assert all(leaf.kind == content_kinds.HTML5 for leaf in leaves)
        # eXe's residual jQuery/effects and .js/.css members keep pages off KPUB,
        # and those shared assets ship once, in a dependency zip every leaf carries.
        presets = {format_presets.HTML5_ZIP, format_presets.HTML5_DEPENDENCY_ZIP}
        assert all({f.get_preset() for f in leaf.files} == presets for leaf in leaves)
        files = [f for leaf in leaves for f in leaf.files]
        # Each leaf is backed by its own sealed zip, not the shared package.
        filenames = {preset: [] for preset in presets}
        for f in files:
            filenames[f.get_preset()].append(f.get_filename())
        leaf_filenames = filenames[format_presets.HTML5_ZIP]
        assert len(leaf_filenames) == len(set(leaf_filenames))
        assert len(set(filenames[format_presets.HTML5_DEPENDENCY_ZIP])) == 1
        assert {f.get_filename() for f in files} <= set(files_to_upload)

    def test_shared_assets_move_to_one_dependency_zip(self):
        tree = _decompose_package(_SHARED_RESOURCES, _SHARED_FILES)
        leaves = _leaves_by_title(tree)
        dependency = _dependency_filename(tree)
        assert dependency in _filenames(leaves["SCO1"])
        assert dependency in _filenames(leaves["SCO2"])
        assert dependency not in _filenames(leaves["STATIC"])
        assert sorted(_zip_members(_tree_zips(tree)[dependency])) == [
            "css/site.css",
            "img/bg.png",
            "lib/jquery.js",
        ]
        sco1 = _primary_members(leaves["SCO1"])
        assert "unused.txt" in sco1 and "private.png" in sco1
        assert "unused.txt" in _primary_members(leaves["SCO2"])

    def test_every_reference_resolves_through_zipcontent(self):
        tree = _decompose_package(_SHARED_RESOURCES, _SHARED_FILES)
        zips = _tree_zips(tree)
        assert _unresolved_references(zips) == []
        dependency = _dependency_filename(tree)
        leaves = _leaves_by_title(tree)
        for title in ("SCO1", "SCO2"):
            leaf_zip = _primary_file(leaves[title])
            assert any(
                _zipcontent_target(leaf_zip["filename"], member, ref)[0] == dependency
                for member, ref in _zip_refs(leaf_zip["path"])
            )

    def test_kpub_leaf_keeps_its_assets(self):
        tree = _decompose_package(_SHARED_RESOURCES, _SHARED_FILES)
        kpub = _primary_file(_leaves_by_title(tree)["STATIC"])
        assert "img/bg.png" in _zip_members(kpub["path"])
        alone = _decompose_package([_STATIC], _SHARED_FILES)
        alone_kpub = _primary_file(_leaves_by_title(alone)["STATIC"])
        assert alone_kpub["filename"] == kpub["filename"]

    @pytest.mark.parametrize("resources", [[_SCO1], [_SCO1, _SCO3]])
    def test_no_dependency_zip_without_sharing(self, resources):
        tree = _decompose_package(resources, _SHARED_FILES)
        assert _dependency_filenames(tree) == set()
        sco1 = _primary_members(_leaves_by_title(tree)["SCO1"])
        assert {"lib/jquery.js", "css/site.css", "img/bg.png"} <= set(sco1)

    def test_shared_media_staged_once(self):
        with tempfile.TemporaryDirectory() as root:
            copies = []

            def counting_zip(path, *args, **kwargs):
                tree = _read_tree(root)
                copies.append(sum(content == b"CLIP" for content in tree.values()))
                return create_predictable_zip(path, *args, **kwargs)

            with (
                patch.object(tempfile, "tempdir", root),
                patch(
                    "ricecooker.utils.pipeline.convert.create_predictable_zip",
                    side_effect=counting_zip,
                ),
            ):
                tree = _decompose_package(_VIDEO_RESOURCES, _VIDEO_FILES)
        assert _dependency_filename(tree)
        # The extracted package's copy, plus the dependency dir's until it seals.
        assert max(copies) == 2

    def test_package_compression_settings_reach_every_leaf(self):
        def stub(input_path, output_path, **kwargs):
            with open(input_path, "rb") as src, open(output_path, "wb") as dst:
                dst.write(src.read() + b"|crf=%d" % kwargs["crf"])

        context = {"video_settings": {"crf": 32}}
        with patch(
            "ricecooker.utils.pipeline.convert.compress_video", side_effect=stub
        ):
            tree = _decompose_package(_VIDEO_RESOURCES, _VIDEO_FILES, context=context)
        dependency = _zip_members(_tree_zips(tree)[_dependency_filename(tree)])
        assert dependency["media/clip.mp4"] == b"CLIP|crf=32"
        v1 = _primary_members(_leaves_by_title(tree)["V1"])
        assert v1["own.mp4"] == b"OWN|crf=32"

    def test_wrapped_media_gets_package_compression_settings(self, video_file):
        with open(video_file.path, "rb") as fh:
            mp4 = fh.read()
        files = {
            "m/page.html": _page("<video src='clip.mp4'></video>"),
            "m/clip.mp4": mp4,
        }
        context = {"video_settings": {"crf": 40}}
        tree = _decompose_package(
            [("MEDIA", "m/page.html", ["m/clip.mp4"])], files, context=context
        )
        (leaf,) = _tree_dict_leaves(tree)
        (expected,) = [
            f.filename
            for f in FilePipeline().execute(
                video_file.path, context=context, skip_cache=True
            )
        ]
        assert _filenames(leaf) == {expected}

    def test_opted_out_package_leaves_media_uncompressed(self):
        path = sample_path("high_res_sample.mp4")
        with open(path, "rb") as fh:
            mp4 = fh.read()
        files = {
            "m/page.html": _page("<video src='clip.mp4'></video>"),
            "m/clip.mp4": mp4,
        }
        tree = _decompose_package(
            [("MEDIA", "m/page.html", ["m/clip.mp4"])],
            files,
            pipeline=FilePipeline(default_context=CHEF_DEFAULTS),
            context={"compress": False},
        )
        (leaf,) = _tree_dict_leaves(tree)
        (expected,) = [
            f.filename for f in FilePipeline().execute(path, skip_cache=True)
        ]
        assert _filenames(leaf) == {expected}

    def test_downloaded_cdn_asset_is_shared(self):
        url = "https://cdn.example.org/lib.js"
        files = {
            f"{folder}/index.html": _page(
                f"<p>{folder}</p>", f'<script src="{url}"></script>'
            )
            for folder in ("cdn1", "cdn2")
        }
        resources = [("CDN1", "cdn1/index.html", []), ("CDN2", "cdn2/index.html", [])]
        tree = _decompose_package(resources, files, downloads={url: b"lib"})
        dependency = _dependency_filename(tree)
        zips = _tree_zips(tree)
        assert list(_zip_members(zips[dependency]).values()) == [b"lib"]
        for leaf in _tree_dict_leaves(tree):
            assert b"lib" not in _primary_members(leaf).values()
        assert _unresolved_references(zips) == []

    def test_shared_media_compression_failure_keeps_other_leaves(self):
        pipeline = FilePipeline(default_context={"video_settings": {"crf": 32}})
        files = {**_VIDEO_FILES, **_SHARED_FILES}
        # ffmpeg can't compress the fixture's placeholder bytes.
        tree = _decompose_package([*_VIDEO_RESOURCES, _SCO3], files, pipeline)
        assert list(_leaves_by_title(tree)) == ["SCO3"]
        assert _dependency_filenames(tree) == set()


_QTI_TEST = "imsqti_test_xmlv3p0"
_QTI_ITEM = "imsqti_item_xmlv3p0"
_QTI_QUIZ_FIELDS = {
    "mastery_model": exercises.DO_ALL,
    "randomize": False,
    "options": {"modality": modalities.QUIZ},
}


_SVG_1x1 = '<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>'


def _quiz_content_node(path, **kwargs):
    return ContentNode(
        source_id="pkg",
        title="Pkg",
        license=get_license("CC BY", copyright_holder="Holder"),
        uri=path,
        pipeline=FilePipeline(),
        **kwargs,
    )


def _quiz_node(resources, files, **node_kwargs):
    """Process a QTI package declared as a ContentNode; return it and the files to upload."""
    with _qti_package(resources, files) as path:
        node = _quiz_content_node(path, **node_kwargs)
        channel = ChannelNode("qti-channel", "example.org", "Channel")
        channel.add_child(node)
        files_to_upload = ChannelManager(channel).process_tree()
    return node, files_to_upload


def _question_filenames(node):
    return [f.get_filename() for q in node.questions for f in q.files]


def _one_test_package(test="t", image=("pic.png", _PNG_1x1)):
    """A test of item ``a``, showing ``image``, then item ``b``."""
    image_name, image_data = image
    return (
        [(test.upper(), _QTI_TEST, f"{test}.xml")],
        {
            f"{test}.xml": _qti_test(
                test, _qti_refs(f"items/{test}-a.xml", f"items/{test}-b.xml")
            ),
            f"items/{test}-a.xml": _qti_item(
                f"{test}-a", f'<p><img src="../images/{image_name}" alt=""/></p>'
            ),
            f"items/{test}-b.xml": _qti_item(f"{test}-b"),
            f"images/{image_name}": image_data,
        },
    )


def _qti2_test_package(version):
    """A QTI 2.x test of item ``a``, showing an image, then item ``b`` via a section ref."""
    namespace = f"http://www.imsglobal.org/xsd/imsqti_{version}"
    return (
        [("T", f"imsqti_test_xml{version}", "t.xml")],
        {
            "t.xml": (
                f'<assessmentTest xmlns="{namespace}" identifier="t" title="t">'
                '<testPart identifier="P" navigationMode="linear" submissionMode="individual">'
                '<assessmentSection identifier="S" title="S" visible="true">'
                '<assessmentItemRef identifier="A" href="items/a.xml"/>'
                '<assessmentSectionRef identifier="R" href="sections/s.xml"/>'
                "</assessmentSection></testPart></assessmentTest>"
            ),
            "sections/s.xml": (
                f'<assessmentSection xmlns="{namespace}" identifier="S2" title="S2" visible="true">'
                '<assessmentItemRef identifier="B" href="../items/b.xml"/></assessmentSection>'
            ),
            "items/a.xml": _qti2_item(
                "a",
                _QTI2_BODY,
                head='<stylesheet href="../css/s.css" type="text/css"/>',
                version=version,
            ),
            "items/b.xml": _qti2_item("b", version=version),
            "images/pic.png": _PNG_1x1,
        },
    )


# Hand-written items, one per interaction type and item construct, as the IMS examples
# are GPL-2.0. The 2.2 files add 2.2 markup. Each file's identifier is its name.
_QTI2_FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "..", "testcontent", "qti2")
_QTI2_CONVERTED = [
    "associate",
    "choice",
    "custom",
    "drawing",
    "end_attempt",
    "extended_text",
    "feedback",
    "gap_match",
    "graphic_associate",
    "graphic_gap_match",
    "graphic_order",
    "hotspot",
    "hottext",
    "inline_choice",
    "match",
    "math",
    "modal_feedback",
    "order",
    "position_object",
    "processing",
    "rubric",
    "select_point",
    "slider",
    "template",
    "text_entry",
    "upload",
]
_QTI2_REJECTED = [
    # The source is invalid: id must be unique.
    ("duplicate_id", "'note' is not a valid value"),
    ("media", "references non-image media"),
]


def _qti2_fixture(name, version):
    with open(
        os.path.join(_QTI2_FIXTURE_DIR, version, f"{name}.xml"), encoding="utf-8"
    ) as f:
        return f.read()


def _qti2_fixture_package(name, version):
    """Fixture ``name`` as a ``version`` item beside the 3.0 item ``ok``."""
    return (
        [
            ("OK", _QTI_ITEM, "ok.xml"),
            ("ITEM", f"imsqti_item_xml{version}", "item.xml"),
        ],
        {
            "ok.xml": _qti_item("ok"),
            "item.xml": _qti2_fixture(name, version),
            "images/pic.png": _PNG_1x1,
            "media/clip.mp3": b"ID3",
        },
    )


class TestQTIIngestion:
    def _ingest(self, resources, files):
        with _qti_package(resources, files) as path:
            return (
                FilePipeline().execute(path, skip_cache=True)[0].content_node_metadata
            )

    def test_single_test_package_becomes_a_practice_quiz(self):
        node, files_to_upload = _quiz_node(*_one_test_package())
        assert node.kind == content_kinds.EXERCISE
        assert node.children == []
        assert node.extra_fields == {**_QTI_QUIZ_FIELDS, "m": 2, "n": 2}
        with_image, without_image = node.to_dict()["questions"]
        assert [with_image["type"], without_image["type"]] == [exercises.QTI] * 2
        (filename,) = _question_filenames(node)
        assert filename in files_to_upload
        assert [f["filename"] for f in with_image["files"]] == [filename]
        assert f'<img src="{filename}" alt=""/>' in with_image["raw_data"]
        assert without_image["raw_data"] == _qti_item("t-b")

    @pytest.mark.parametrize("test_count", [1, 2])
    def test_chef_exercise_settings_override_every_exercise(self, test_count):
        packages = [
            _one_test_package("t1"),
            _one_test_package("t2", image=("pic.svg", _SVG_1x1)),
        ][:test_count]
        resources, files = [], {}
        for package_resources, package_files in packages:
            resources += package_resources
            files.update(package_files)
        node, files_to_upload = _quiz_node(
            resources,
            files,
            extra_fields={
                "mastery_model": exercises.M_OF_N,
                "m": 1,
                "n": 2,
                "options": {"modality": None, "entry": "start"},
            },
        )
        quizzes = node.children or [node]
        assert len(quizzes) == test_count
        for quiz in quizzes:
            assert quiz.kind == content_kinds.EXERCISE
            assert quiz.extra_fields["mastery_model"] == exercises.M_OF_N
            assert (quiz.extra_fields["m"], quiz.extra_fields["n"]) == (1, 2)
            assert quiz.extra_fields["options"] == {"entry": "start"}
            (filename,) = _question_filenames(quiz)
            assert filename in files_to_upload

    def test_unknown_mastery_model_is_invalid(self):
        with _qti_package(*_one_test_package()) as path:
            node = _quiz_content_node(path, extra_fields={"mastery_model": "bogus"})
            with pytest.raises(
                InvalidNodeException, match="Unrecognized mastery model"
            ):
                node.process_files()

    @contextmanager
    def _invalid_two_test_package(self):
        resources, files = _one_test_package("t1")
        more_resources, more_files = _one_test_package("t2")
        with _qti_package(resources + more_resources, {**files, **more_files}) as path:
            node = _quiz_content_node(path, extra_fields={"mastery_model": "bogus"})
            channel = ChannelNode(
                "qti-channel", "example.org", "Channel", language="en"
            )
            channel.add_child(node)
            yield node, ChannelManager(channel)

    def test_invalid_exercise_in_a_package_names_the_failing_exercise_in_strict_mode(
        self,
    ):
        with (
            patch("ricecooker.config.STRICT", True),
            self._invalid_two_test_package() as (node, manager),
        ):
            with pytest.raises(InvalidNodeException) as excinfo:
                manager.process_tree()
        assert str(excinfo.value).endswith(
            f"{node.children[0]}: Unrecognized mastery model bogus"
        )

    def test_invalid_exercise_in_a_package_drops_the_package(self, caplog):
        posted = []

        def fake_post(url, **kwargs):
            if url == config.add_nodes_url():
                children = json.loads(kwargs["data"])["content_data"]
                posted.extend(child["source_id"] for child in children)
                body = {"root_ids": {c["node_id"]: c["node_id"] for c in children}}
            else:
                body = {
                    "root": "root",
                    "channel_id": "chan-id",
                    "new_channel": "chan-id",
                }
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(body).encode("utf-8")
            return response

        with (
            patch("ricecooker.config.STRICT", False),
            self._invalid_two_test_package() as (node, manager),
        ):
            manager.validate()
            manager.process_tree()
            caplog.clear()
            with (
                patch("ricecooker.config.SESSION.post", side_effect=fake_post),
                caplog.at_level("WARNING", logger=config.LOGGER.name),
            ):
                manager.upload_tree()
        assert posted == []
        summary = [
            r.getMessage() for r in caplog.records if node.title in r.getMessage()
        ]
        assert summary == [
            f"\t{node}: {node.children[0]}: Unrecognized mastery model bogus"
        ]

    @staticmethod
    def _ids(leaf):
        return [q["id"] for q in leaf["questions"]]

    def test_each_test_becomes_an_exercise_in_test_order(self):
        tree = self._ingest(
            [
                ("T1", _QTI_TEST, "tests/t.xml"),
                ("T2", _QTI_TEST, "t2.xml"),
                ("A", _QTI_ITEM, "items/a.xml"),
                ("B", _QTI_ITEM, "items/b.xml"),
            ],
            {
                "tests/t.xml": _qti_test(
                    "t", _qti_refs("../items/b.xml", "../items/a.xml")
                ),
                "t2.xml": _qti_test("t2", _qti_refs("items/a.xml")),
                "items/a.xml": _qti_item("a"),
                "items/b.xml": _qti_item("b"),
            },
        )
        leaves = tree["children"]
        assert [leaf["title"] for leaf in leaves] == ["t", "t2"]
        assert all(leaf["kind"] == content_kinds.EXERCISE for leaf in leaves)
        assert [self._ids(leaf) for leaf in leaves] == [["b", "a"], ["a"]]
        assert all(leaf["extra_fields"] == _QTI_QUIZ_FIELDS for leaf in leaves)

    def test_loose_items_become_one_exercise(self):
        tree = self._ingest(
            [("A", _QTI_ITEM, "a.xml"), ("B", _QTI_ITEM, "b.xml")],
            {"a.xml": _qti_item("a"), "b.xml": _qti_item("b")},
        )
        (leaf,) = tree["children"]
        assert self._ids(leaf) == ["a", "b"]

    def test_item_byte_order_mark_is_dropped(self):
        tree = self._ingest(
            [("A", _QTI_ITEM, "a.xml")],
            {
                "a.xml": b'\xef\xbb\xbf<?xml version="1.0" encoding="UTF-8"?>'
                + _qti_item("a").encode("utf-8")
            },
        )
        (leaf,) = tree["children"]
        (question,) = leaf["questions"]
        assert question["raw_data"] == _qti_item("a")

    def test_section_refs_are_followed_once(self):
        section = (
            f'<qti-assessment-section xmlns="{_QTI3}" identifier="s" title="s" visible="true">'
            f"{_qti_refs('../items/b.xml')}"
            f"{_qti_refs('s.xml', tag='qti-assessment-section-ref')}"
            "</qti-assessment-section>"
        )
        tree = self._ingest(
            [("T", _QTI_TEST, "t.xml")],
            {
                "t.xml": _qti_test(
                    "t",
                    _qti_refs("items/a.xml")
                    + _qti_refs("sections/s.xml", tag="qti-assessment-section-ref"),
                ),
                "sections/s.xml": section,
                "items/a.xml": _qti_item("a"),
                "items/b.xml": _qti_item("b"),
            },
        )
        (leaf,) = tree["children"]
        assert self._ids(leaf) == ["a", "b"]

    def test_unsupported_qti_items_are_rejected_by_name(self, caplog):
        tree = self._ingest(
            [
                ("A", _QTI_ITEM, "a.xml"),
                ("OLD", "imsqti_item_xmlv2p0", "items/old.xml"),
            ],
            {
                "a.xml": _qti_item("a"),
                "items/old.xml": _qti2_item("old", version="v2p0"),
            },
        )
        (leaf,) = tree["children"]
        assert self._ids(leaf) == ["a"]
        assert any(
            "items/old.xml" in r.getMessage()
            and "QTI 2.1, 2.2 or 3.0" in r.getMessage()
            for r in caplog.records
        )

    def test_qti2_non_item_root_is_rejected_by_name(self, caplog):
        tree = self._ingest(
            [
                ("A", _QTI_ITEM, "a.xml"),
                ("X", "imsqti_item_xmlv2p1", "x.xml"),
            ],
            {
                "a.xml": _qti_item("a"),
                "x.xml": '<wbr xmlns="http://www.imsglobal.org/xsd/imsqti_v2p1"/>',
            },
        )
        (leaf,) = tree["children"]
        assert self._ids(leaf) == ["a"]
        assert any("x.xml" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("resource_type", ["imsqti_item_xmlv2p0", "imsqti_xmlv1p2"])
    def test_unsupported_qti_only_package_is_rejected(self, resource_type):
        with pytest.raises(InvalidFileException, match="every resource was rejected"):
            self._ingest(
                [("OLD", resource_type, "items/old.xml")],
                {"items/old.xml": _qti2_item("old", version="v2p0")},
            )

    @pytest.mark.parametrize("version", ["v2p1", "v2p2"])
    def test_qti2_package_is_converted_to_qti3(self, version):
        node, files_to_upload = _quiz_node(*_qti2_test_package(version))
        with_image, plain = node.to_dict()["questions"]
        assert [with_image["type"], plain["type"]] == [exercises.QTI] * 2
        (filename,) = _question_filenames(node)
        assert filename in files_to_upload
        assert with_image["raw_data"] == _qti_item(
            "a", _QTI2_BODY.replace("../images/pic.png", filename)
        )
        assert plain["raw_data"] == _qti_item("b")

    @pytest.mark.parametrize(
        "name, version",
        [(name, v) for name in _QTI2_CONVERTED for v in ("v2p1", "v2p2")]
        + [("html5", "v2p2")],
    )
    def test_qti2_constructs_are_converted(self, name, version):
        (leaf,) = self._ingest(*_qti2_fixture_package(name, version))["children"]
        assert self._ids(leaf) == ["ok", name]
        # The schema's attribute wildcards accept misnamed attributes, so check names directly.
        vocabulary = item_vocabulary()
        item = etree.fromstring(leaf["questions"][1]["raw_data"])
        for elem in item.iter(f"{{{_QTI3}}}*"):
            tag = etree.QName(elem).localname
            assert tag in vocabulary
            assert {
                a for a in elem.attrib if not a.startswith(("{", "data-"))
            } <= vocabulary[tag], tag

    def _question(self, name, version):
        (leaf,) = self._ingest(*_qti2_fixture_package(name, version))["children"]
        return leaf["questions"][1]

    def _converted(self, name, version):
        return self._question(name, version)["raw_data"]

    @pytest.mark.parametrize(
        "name, text",
        [("associate", "Pair the syn\u200bonyms."), ("text_entry", "Ro\u200bman")],
    )
    def test_qti2_word_breaks_become_zero_width_spaces(self, name, text):
        raw_data = self._converted(name, "v2p2")
        assert "wbr" not in raw_data
        assert text in raw_data

    def test_qti2_data_and_aria_attributes_are_kept(self):
        raw_data = self._converted("html5", "v2p2")
        assert '<figure data-fooBar="kept">' in raw_data
        assert 'max-choices="1" aria-label="Answers"' in raw_data

    def test_qti2p2_html5_mathml_and_ssml_are_kept(self):
        question = self._question("html5", "v2p2")
        (image,) = question["files"]
        raw_data = question["raw_data"]
        assert f'<img src="{image["filename"]}" alt="A pixel"/>' in raw_data
        assert (
            "<figcaption>One <ruby>漢<rp>(</rp><rt>kan</rt><rp>)</rp></ruby> pixel.</figcaption>"
            in raw_data
        )
        assert (
            '<p>Solve <m:math><m:mi>x</m:mi></m:math> with <ssml:sub alias="doctor">Dr.</ssml:sub> Who.</p>'
            in raw_data
        )

    @pytest.mark.parametrize("version", ["v2p1", "v2p2"])
    def test_qti2_match_group_is_renamed(self, version):
        raw_data = self._converted("match", version)
        assert (
            '<qti-simple-associable-choice identifier="A" match-max="1" match-group="X Y">'
            in raw_data
        )

    @pytest.mark.parametrize("version", ["v2p1", "v2p2"])
    def test_qti2_rubric_blocks_keep_their_purpose(self, version):
        item = etree.fromstring(self._converted("rubric", version))
        assert [
            (block.get("view"), block.get("use"))
            for block in item.iter(f"{{{_QTI3}}}qti-rubric-block")
        ] == [
            ("candidate", "instructions"),
            ("scorer tutor", "scoring"),
            ("scorer", "scoring"),
            ("tutor", "instructions"),
            ("author proctor testConstructor", "instructions"),
            ("candidate", "navigation"),
        ]

    @pytest.mark.parametrize("version", ["v2p0", "v2p1", "v2p2"])
    def test_qti2_template_uris_are_mapped(self, version):
        template = (
            f"http://www.imsglobal.org/question/qti_{version}/rptemplates/match_correct"
        )
        converted = QTI2Converter().convert(
            etree.fromstring(
                '<responseProcessing xmlns="http://www.imsglobal.org/xsd/imsqti_v2p1" '
                f'template="{template}" templateLocation="{template}.xml"/>'
            )
        )
        assert dict(converted.attrib) == {
            "template": "https://purl.imsglobal.org/spec/qti/v3p0/rptemplates/match_correct",
            "template-location": "https://purl.imsglobal.org/spec/qti/v3p0/rptemplates/match_correct.xml",
        }

    def test_qti2_test_names_are_mapped(self):
        converted = QTI2Converter().convert(
            etree.fromstring(
                '<assessmentTest xmlns="http://www.imsglobal.org/xsd/imsqti_v2p2" identifier="t" title="t" toolName="x">'
                '<testPart identifier="P" navigationMode="linear" submissionMode="individual">'
                '<itemSessionControl maxAttempts="1" showFeedback="true"/><timeLimits maxTime="60"/>'
                '<assessmentSection identifier="S" title="S" visible="true" keepTogether="false">'
                '<selection select="1" withReplacement="false"/>'
                '<assessmentItemRef identifier="A" href="a.xml" data-fooBar="kept"/>'
                "</assessmentSection></testPart>"
                '<testFeedback access="atEnd" outcomeIdentifier="F" showHide="show" identifier="X">Done.</testFeedback>'
                "</assessmentTest>"
            )
        )
        assert etree.tostring(converted, encoding="unicode") == (
            f'<qti-assessment-test xmlns="{_QTI3}" identifier="t" title="t" tool-name="x">'
            '<qti-test-part identifier="P" navigation-mode="linear" submission-mode="individual">'
            '<qti-item-session-control max-attempts="1" show-feedback="true"/><qti-time-limits max-time="60"/>'
            '<qti-assessment-section identifier="S" title="S" visible="true" keep-together="false">'
            '<qti-selection select="1" with-replacement="false"/>'
            '<qti-assessment-item-ref identifier="A" href="a.xml" data-fooBar="kept"/>'
            "</qti-assessment-section></qti-test-part>"
            '<qti-test-feedback access="atEnd" outcome-identifier="F" show-hide="show" identifier="X">'
            "<qti-content-body>Done.</qti-content-body></qti-test-feedback>"
            "</qti-assessment-test>"
        )

    @pytest.mark.parametrize(
        "make_item, root",
        [(_qti_item, "qti-assessment-item"), (_qti2_item, "assessmentItem")],
    )
    def test_items_with_entity_references_are_rejected_by_name(
        self, caplog, make_item, root
    ):
        item = make_item("ent", "<p>&ent;</p>").replace(
            f"<{root} ", f"<!DOCTYPE {root} [<!ENTITY ent 'hello'>]><{root} ", 1
        )
        (leaf,) = self._ingest(
            [("OK", _QTI_ITEM, "ok.xml"), ("ENT", _QTI_ITEM, "ent.xml")],
            {"ok.xml": _qti_item("ok"), "ent.xml": item},
        )["children"]
        assert self._ids(leaf) == ["ok"]
        assert any(
            "ent (ent.xml)" in r.getMessage() and "QTI 3.0 schema" in r.getMessage()
            for r in caplog.records
        )

    @pytest.mark.parametrize("version", ["v2p1", "v2p2"])
    @pytest.mark.parametrize("name, reason", _QTI2_REJECTED)
    def test_qti2_constructs_are_rejected(self, caplog, name, reason, version):
        (leaf,) = self._ingest(*_qti2_fixture_package(name, version))["children"]
        assert self._ids(leaf) == ["ok"]
        assert any(
            f"{name} (item.xml)" in r.getMessage() and reason in r.getMessage()
            for r in caplog.records
        )

    def test_qti2_feedback_and_rubric_content_is_wrapped(self):
        raw_data = self._converted("modal_feedback", "v2p1")
        assert (
            '<qti-modal-feedback outcome-identifier="FEEDBACK" identifier="A" show-hide="show">'
            "<qti-content-body>Correct.</qti-content-body></qti-modal-feedback>"
        ) in raw_data
        assert (
            "<qti-content-body>\n        <p>It is an <em>oblate spheroid</em>.</p>\n    </qti-content-body>"
            in raw_data
        )
        assert (
            '<qti-rubric-block view="scorer tutor" use="scoring"><qti-content-body>'
            "Award one mark for any mention of rain.</qti-content-body></qti-rubric-block>"
        ) in self._converted("rubric", "v2p1")

    @pytest.mark.parametrize(
        "resource_type, warned",
        [
            ("imsqti_responseprocessing_xmlv2p1", True),
            ("imsqti_apipitem_xmlv2p1", True),
            ("imsqti_xmlv1p2", True),
            ("imsqti_responseprocessing_xmlv3p0", False),
        ],
    )
    def test_skipped_resources_are_warned_about_unless_qti3(
        self, caplog, resource_type, warned
    ):
        self._ingest(
            [("A", _QTI_ITEM, "a.xml"), ("AUX", resource_type, "aux.xml")],
            {"a.xml": _qti_item("a"), "aux.xml": "<x/>"},
        )
        assert any("AUX" in r.getMessage() for r in caplog.records) == warned

    def test_repeated_item_ids_are_kept_once(self):
        tree = self._ingest(
            [("T", _QTI_TEST, "t.xml")],
            {
                "t.xml": _qti_test(
                    "t",
                    _qti_refs(
                        "items/a.xml", "items/a.xml", "items/copy.xml", "items/b.xml"
                    ),
                ),
                "items/a.xml": _qti_item("a"),
                "items/copy.xml": _qti_item("a"),
                "items/b.xml": _qti_item("b"),
            },
        )
        (leaf,) = tree["children"]
        assert self._ids(leaf) == ["a", "b"]

    def test_item_images_are_stored_and_rewritten(self):
        items = {
            "items/a.xml": _qti_item(
                "a",
                '<p><img src="../images/pic.png" srcset="../images/pic.png 2x" alt=""/></p>',
            ),
            "items/b.xml": _qti_item(
                "b", '<p><object data="../images/pic.png" type="image/png"/></p>'
            ),
        }
        tree = self._ingest(
            [("A", _QTI_ITEM, "items/a.xml"), ("B", _QTI_ITEM, "items/b.xml")],
            {**items, "images/pic.png": _PNG_1x1},
        )
        (leaf,) = tree["children"]
        filenames = set()
        for question, original in zip(leaf["questions"], items.values()):
            assert [f["preset"] for f in question["files"]] == [
                format_presets.EXERCISE_IMAGE
            ]
            filename = question["files"][0]["filename"]
            assert re.match(r"^[0-9a-f]{32}\.png$", filename)
            assert os.path.isfile(config.get_storage_path(filename))
            assert question["raw_data"] == original.replace(
                "../images/pic.png", filename
            )
            filenames.add(filename)
        assert len(filenames) == 1

    @pytest.mark.parametrize(
        "body",
        [
            '<audio src="../media/a.mp3"/>',
            '<p><img src="../images/missing.png" alt=""/></p>',
            '<p><img src="../../../../etc/x.png" alt=""/></p>',
        ],
    )
    def test_items_with_unusable_media_are_rejected(self, caplog, body):
        tree = self._ingest(
            [("OK", _QTI_ITEM, "items/ok.xml"), ("BAD", _QTI_ITEM, "items/bad.xml")],
            {
                "items/ok.xml": _qti_item("ok"),
                "items/bad.xml": _qti_item("bad", body),
                "media/a.mp3": b"ID3",
            },
        )
        (leaf,) = tree["children"]
        assert self._ids(leaf) == ["ok"]
        assert any("items/bad.xml" in r.getMessage() for r in caplog.records)

    def test_item_stylesheets_are_stripped(self):
        stylesheets = (
            '<qti-stylesheet href="../css/style.css" type="text/css"/>'
            '<qti-stylesheet href="https://example.org/s.css" type="text/css"></qti-stylesheet>'
        )
        tree = self._ingest(
            [("A", _QTI_ITEM, "items/a.xml")],
            {"items/a.xml": _qti_item("a", head=stylesheets), "css/style.css": "p {}"},
        )
        (leaf,) = tree["children"]
        (question,) = leaf["questions"]
        assert question["raw_data"] == _qti_item("a")
        assert question["files"] == []

    def test_schema_invalid_items_are_rejected(self, caplog):
        tree = self._ingest(
            [("OK", _QTI_ITEM, "ok.xml"), ("BAD", _QTI_ITEM, "bad.xml")],
            {
                "ok.xml": _qti_item("ok"),
                # qti-rubric-block requires a use attribute.
                "bad.xml": _qti_item(
                    "bad",
                    '<qti-rubric-block view="candidate"><p>r</p></qti-rubric-block>',
                ),
            },
        )
        (leaf,) = tree["children"]
        assert self._ids(leaf) == ["ok"]
        assert any(
            "bad.xml" in r.getMessage() and "'use' is required" in r.getMessage()
            for r in caplog.records
        )

    def test_foreign_namespace_markup_is_stripped(self):
        calculator = (
            "<qti-calculator><qti-calculator-type>basic</qti-calculator-type>"
            "<qti-description>Basic</qti-description></qti-calculator>"
        )
        foreign = (
            '<dep:dep-calculator xmlns:dep="http://example.org/dep" dep:mode="basic"/>'
        )
        item = _qti_item(
            "a",
            head=f"<qti-companion-materials-info>{foreign}{calculator}</qti-companion-materials-info>",
        ).replace(
            "<qti-item-body>",
            '<qti-item-body xmlns:x="http://example.org/x" x:flag="1">',
        )
        tree = self._ingest([("A", _QTI_ITEM, "a.xml")], {"a.xml": item})
        (leaf,) = tree["children"]
        (question,) = leaf["questions"]
        assert question["raw_data"] == _qti_item(
            "a",
            head=f"<qti-companion-materials-info>{calculator}</qti-companion-materials-info>",
        )

    def test_links_and_inline_data_are_left_alone(self):
        item = _qti_item(
            "a",
            '<p><a href="https://example.org/x">x</a><a href="mailto:a@b.c">m</a>'
            '<a href="#top">t</a><img src="data:image/png;base64,iVBORw0KGgo=" alt=""/></p>',
        )
        tree = self._ingest([("A", _QTI_ITEM, "a.xml")], {"a.xml": item})
        (leaf,) = tree["children"]
        (question,) = leaf["questions"]
        assert question["raw_data"] == item
        assert question["files"] == []


def _thumbnail(source):
    return _compress(ImageConversionHandler(), source, **THUMBNAIL_RESIZE)


SRGB_ICC = ImageCmsProfile(SRGB_PROFILE).tobytes()


def _solid_image(path, size=(800, 450), mode="RGB", color="red", **save_kwargs):
    Image.new(mode, size, color).save(path, **save_kwargs)
    return str(path)


@pytest.mark.parametrize(
    "source_size, fitted_size",
    [
        ((800, 302), (400, 151)),
        ((176, 900), (44, 225)),
        ((100, 51), (100, 51)),
    ],
    ids=["landscape", "portrait", "smaller"],
)
def test_thumbnail_is_letterboxed_to_400x225_png(tmp_path, source_size, fitted_size):
    source = _solid_image(tmp_path / "thumb.png", source_size)
    output = _thumbnail(source)
    assert_letterboxed_png(output)
    with Image.open(output) as im:
        width, height = fitted_size
        left, top = (400 - width) // 2, (225 - height) // 2
        assert im.getchannel("A").getbbox() == (left, top, left + width, top + height)
        assert im.getpixel((left + width // 2, top + height // 2)) == (255, 0, 0, 255)


@pytest.mark.parametrize(
    "mode, color, save_kwargs",
    [
        pytest.param("RGBA", (255, 0, 0, 0), {}, id="rgba"),
        pytest.param("P", 0, {"transparency": 0}, id="palette-trns"),
        pytest.param(
            "RGB",
            (255, 255, 255),
            {
                "transparency": (255, 255, 255),
                "icc_profile": SRGB_ICC,
            },
            id="rgb-trns-icc",
        ),
    ],
)
def test_thumbnail_keeps_source_transparency(tmp_path, mode, color, save_kwargs):
    source = _solid_image(tmp_path / "thumb.png", mode=mode, color=color, **save_kwargs)
    output = _thumbnail(source)
    with Image.open(output) as im:
        assert im.getpixel((200, 112))[3] == 0


@pytest.mark.parametrize(
    "mode,filename", [("I;16", "thumb.png"), ("I;16B", "thumb.tif")]
)
def test_thumbnail_keeps_16_bit_grayscale_levels(tmp_path, mode, filename):
    source = _solid_image(tmp_path / filename, mode=mode, color=30000)
    output = _thumbnail(source)
    with Image.open(output) as im:
        assert im.getpixel((200, 112)) == (117, 117, 117, 255)


def _rotated_primaries_profile():
    profile = bytearray(SRGB_ICC)
    (tag_count,) = struct.unpack_from(">I", profile, 128)
    xyz = {}
    for i in range(tag_count):
        signature, offset, _ = struct.unpack_from(">4sII", profile, 132 + 12 * i)
        xyz[signature] = offset
    tags = [b"rXYZ", b"gXYZ", b"bXYZ"]
    values = [bytes(profile[xyz[tag] + 8 : xyz[tag] + 20]) for tag in tags]
    for tag, value in zip(tags, values[1:] + values[:1]):
        profile[xyz[tag] + 8 : xyz[tag] + 20] = value
    return bytes(profile)


@pytest.mark.parametrize("mode", ["RGB", "RGBA", "P"])
def test_thumbnail_is_converted_to_srgb(tmp_path, mode):
    source = _solid_image(
        tmp_path / "thumb.png", mode=mode, icc_profile=_rotated_primaries_profile()
    )
    output = _thumbnail(source)
    with Image.open(output) as im:
        assert im.getpixel((200, 112)) == (0, 255, 0, 255)


@pytest.mark.parametrize(
    "icc_profile",
    [SRGB_ICC, b"garbage" * 30],
    ids=["mode-mismatch", "corrupt"],
)
def test_thumbnail_with_unusable_profile_is_kept(tmp_path, icc_profile):
    source = _solid_image(
        tmp_path / "thumb.png", mode="L", color=128, icc_profile=icc_profile
    )
    output = _thumbnail(source)
    with Image.open(output) as im:
        assert im.getpixel((200, 112)) == (128, 128, 128, 255)


def test_thumbnail_applies_exif_orientation(tmp_path):
    exif = Image.Exif()
    exif[ExifTags.Base.Orientation] = 6  # rotate 90 CW
    source = _solid_image(tmp_path / "thumb.jpg", (800, 302), exif=exif)
    output = _thumbnail(source)
    with Image.open(output) as im:
        left, top, right, bottom = im.getchannel("A").getbbox()
    assert bottom - top == 225
    assert right - left < 100


def test_resize_has_its_own_cache_entry(tmp_path):
    filename = copy_file_to_storage(_solid_image(tmp_path / "image.png", (800, 302)))
    source = config.get_storage_path(filename)
    handler = ImageConversionHandler()
    [plain] = handler.execute(source, skip_cache=True)
    [thumbnail] = handler.execute(source, context=THUMBNAIL_RESIZE)
    assert plain.path == source
    assert_letterboxed_png(thumbnail.path)


@pytest.mark.parametrize(
    "resize, expected_size",
    [
        pytest.param(
            {"width": 200, "height": 200, "maintain_aspect_ratio": False},
            (200, 200),
            id="stretch",
        ),
        pytest.param({"width": 200}, (200, 75), id="width-only"),
        pytest.param({"height": 150}, (400, 150), id="height-only"),
    ],
)
def test_resize_without_letterbox_fills_canvas(tmp_path, resize, expected_size):
    source = str(tmp_path / "image.png")
    image = Image.new("RGB", (800, 300), "red")
    image.paste("blue", (0, 0, 100, 300))
    image.save(source)
    output = _compress(ImageConversionHandler(), source, **resize)
    with Image.open(output) as im:
        assert (im.format, im.mode, im.size) == ("PNG", "RGBA", expected_size)
        assert im.getchannel("A").getextrema() == (255, 255)
        assert im.getpixel((5, im.height // 2)) == (0, 0, 255, 255)
