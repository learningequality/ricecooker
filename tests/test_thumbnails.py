import io
import json
import logging
import os
import zipfile
from collections import Counter
from urllib.parse import parse_qsl
from urllib.parse import urlparse

import PIL
import pytest
import requests
from conftest import assert_letterboxed_png
from fake_session import fake_download_session
from le_utils.constants import content_kinds
from le_utils.constants import format_presets
from le_utils.constants import licenses
from pypdf import PdfWriter
from pypdf.generic import IndirectObject
from pypdf.generic import NameObject
from test_tree import thumbnail_path  # noqa F401
from test_tree import thumbnail_path_jpg  # noqa F401
from test_videos import _clear_ricecookerfilecache
from test_videos import low_res_video  # noqa F401
from urllib3.exceptions import MaxRetryError
from vcr_config import my_vcr

from ricecooker import config
from ricecooker.classes.files import DownloadFile
from ricecooker.classes.files import ExtractedEPubThumbnailFile
from ricecooker.classes.files import ExtractedHTMLZipThumbnailFile
from ricecooker.classes.files import ExtractedKPUBThumbnailFile
from ricecooker.classes.files import ExtractedPdfThumbnailFile
from ricecooker.classes.files import ExtractedVideoThumbnailFile
from ricecooker.classes.files import ThumbnailFile
from ricecooker.classes.files import TiledThumbnailFile
from ricecooker.classes.files import VideoFile
from ricecooker.classes.nodes import DocumentNode
from ricecooker.classes.nodes import HTML5AppNode
from ricecooker.classes.nodes import StudioContentNode
from ricecooker.classes.nodes import TopicNode
from ricecooker.classes.nodes import VideoNode
from ricecooker.managers.tree import ChannelManager
from ricecooker.utils import images
from ricecooker.utils import videos
from ricecooker.utils.pipeline import FilePipeline
from ricecooker.utils.processing_run import processing_run

SHOW_THUMBS = False  # set to True to show outputs when running tests locally


THUMBNAIL_URL = "https://raw.githubusercontent.com/learningequality/ricecooker/master/tests/testcontent/samples/thumbnail.png"


@pytest.fixture(autouse=True)
def no_chromium(monkeypatch):
    monkeypatch.setattr(images, "find_chromium_binary", lambda: None)


class TestThumbnailSetting(object):
    def setup_method(self, test_method):
        """
        Called before each test method executes.
        """
        _clear_ricecookerfilecache()
        config.FAILED_FILES = []

    def get_video_node(self, path, thumbnail=None):
        video_file = VideoFile(path, language="en")
        video_node = VideoNode(
            "vid-src-id", "Video", licenses.PUBLIC_DOMAIN, thumbnail=thumbnail
        )
        video_node.add_file(video_file)
        return video_node

    def check_correct_thumbnail(self, node):
        thumbnail_files = [f for f in node.files if isinstance(f, ThumbnailFile)]
        assert len(thumbnail_files) == 1, "multiple thumbnails found"
        assert_letterboxed_png(
            config.get_storage_path(thumbnail_files[0].get_filename())
        )

    def assert_failed_thumbnail(self, node):
        thumbnail_files = [f for f in node.files if isinstance(f, ThumbnailFile)]
        assert len(thumbnail_files) == 1, "multiple thumbnails found"
        thumbnail_file = thumbnail_files[0]
        assert thumbnail_file.filename is None, "filename should be None"
        failed_files = config.FAILED_FILES
        # for ff in failed_files:
        #     print(ff, ff.path, ff.error)
        assert len(failed_files) == 1, "multiple failed files found"
        failed_file = failed_files[0]
        assert failed_file.error, "must have error set"
        assert thumbnail_file == failed_file, (
            "bad thumbnail file not found in config.FAILED_FILES"
        )

    # HAPPY PATHS
    ############################################################################

    def test_set_png_thumbnail_from_local_path(
        self,
        low_res_video,
        thumbnail_path,  # noqa F811
    ):
        video_node = self.get_video_node(  # noqa F811
            path=low_res_video.name, thumbnail=thumbnail_path
        )
        video_node.validate()
        _ = video_node.process_files()
        self.check_correct_thumbnail(video_node)

    def test_set_jpg_thumbnail_from_local_path(
        self,
        low_res_video,
        thumbnail_path_jpg,  # noqa F811
    ):
        video_node = self.get_video_node(
            path=low_res_video.name, thumbnail=thumbnail_path_jpg
        )
        video_node.validate()
        _ = video_node.process_files()
        self.check_correct_thumbnail(video_node)

    @my_vcr.use_cassette
    def test_set_thumbnail_from_url(self, low_res_video):  # noqa F811
        video_node = self.get_video_node(
            path=low_res_video.name, thumbnail=THUMBNAIL_URL
        )
        video_node.validate()
        _ = video_node.process_files()
        self.check_correct_thumbnail(video_node)

    @my_vcr.use_cassette
    def test_set_thumbnail_from_url_with_querystring(self, low_res_video):  # noqa F811
        url = THUMBNAIL_URL + "?querystringkey=querystringvalue"
        video_node = self.get_video_node(path=low_res_video.name, thumbnail=url)
        video_node.validate()
        _ = video_node.process_files()
        self.check_correct_thumbnail(video_node)

    def test_set_thumbnail_from_ThumbnailFile(
        self,
        low_res_video,
        thumbnail_path,  # noqa F811
    ):
        thumbnail_file = ThumbnailFile(thumbnail_path)
        video_node = self.get_video_node(
            path=low_res_video.name, thumbnail=thumbnail_file
        )
        video_node.validate()
        _ = video_node.process_files()
        self.check_correct_thumbnail(video_node)

    def test_add_ThumbnailFile(self, low_res_video, thumbnail_path):  # noqa F811
        video_node = self.get_video_node(path=low_res_video.name, thumbnail=None)
        thumbnail_file = ThumbnailFile(thumbnail_path)
        video_node.add_file(thumbnail_file)
        video_node.validate()
        _ = video_node.process_files()
        self.check_correct_thumbnail(video_node)

    # ERROR PATHS
    ############################################################################

    def test_set_thumbnail_from_non_existent_path(self, low_res_video):  # noqa F811
        non_existent_path = "does/not/exist.png"
        video_node = self.get_video_node(
            path=low_res_video.name, thumbnail=non_existent_path
        )
        video_node.validate()
        _ = video_node.process_files()
        self.assert_failed_thumbnail(video_node)

    def test_set_thumbnail_from_bad_path(
        self,
        low_res_video,
        fake_thumbnail_file,  # noqa F811
    ):
        """
        File path exists, but is not a valid PNG file.
        """
        video_node = self.get_video_node(
            path=low_res_video.name, thumbnail=fake_thumbnail_file
        )
        video_node.validate()
        _ = video_node.process_files()
        self.assert_failed_thumbnail(video_node)


class TestThumbnailGeneration(object):
    def setup_method(self, test_method):
        """
        Called before each test method executes.
        """
        _clear_ricecookerfilecache()
        config.FAILED_FILES = []
        config.THUMBNAILS = False

    def check_has_thumbnail(self, node):
        thumbnail_files = [
            f
            for f in node.files
            if isinstance(f, ThumbnailFile) or isinstance(f, TiledThumbnailFile)
        ]
        assert len(thumbnail_files) == 1, "expected single thumbnail"
        thumbnail_file = thumbnail_files[0]
        thumbnail_filename = thumbnail_file.get_filename()
        thumbnail_path = config.get_storage_path(thumbnail_filename)  # noqa F811
        assert os.path.exists(thumbnail_path)
        img = PIL.Image.open(thumbnail_path)
        img.verify()
        if SHOW_THUMBS:
            img = PIL.Image.open(thumbnail_path)
            img.show()

    def assert_failed_thumbnail(self, node):
        thumbnail_files = [f for f in node.files if isinstance(f, ThumbnailFile)]
        assert len(thumbnail_files) == 1, "multiple thumbnails found"
        thumbnail_file = thumbnail_files[0]
        assert thumbnail_file.filename is None, "filename should be None"
        failed_files = config.FAILED_FILES
        # for ff in failed_files:
        #     print(ff, ff.path, ff.error)
        assert len(failed_files) == 1, "multiple failed files found"
        failed_file = failed_files[0]
        assert failed_file.error, "must have error set"
        assert thumbnail_file == failed_file, (
            "bad thumbnail file not found in config.FAILED_FILES"
        )

    # HAPPY PATHS
    ############################################################################

    def test_generate_thumbnail_from_pdf(self, document_file):
        node = DocumentNode(
            "doc-src-id", "Document", licenses.PUBLIC_DOMAIN, thumbnail=None
        )
        node.add_file(document_file)
        config.THUMBNAILS = True
        filenames = node.process_files()
        assert len(filenames) == 2, "expected two filenames"
        self.check_has_thumbnail(node)

    def test_generate_thumbnail_from_epub(self, epub_file):
        node = DocumentNode(
            "doc-src-id", "Document", licenses.PUBLIC_DOMAIN, thumbnail=None
        )
        node.add_file(epub_file)
        config.THUMBNAILS = True
        filenames = node.process_files()
        assert len(filenames) == 2, "expected two filenames"
        self.check_has_thumbnail(node)

    def test_generate_thumbnail_from_html(self, html_file):
        node = HTML5AppNode(
            "html-src-id", "HTML5 App", licenses.PUBLIC_DOMAIN, thumbnail=None
        )
        node.add_file(html_file)
        config.THUMBNAILS = True
        filenames = node.process_files()
        assert len(filenames) == 2, "expected two filenames"
        self.check_has_thumbnail(node)

    def test_generate_thumbnail_from_kpub(self):
        node = DocumentNode(
            "doc-src-id", "Document", licenses.PUBLIC_DOMAIN, thumbnail=None
        )
        kpub_file = DownloadFile("some.kpub", preset=format_presets.KPUB_ZIP)
        kpub_file.filename = "test.kpub"
        node.add_file(kpub_file)
        assert isinstance(node.generate_thumbnail(), ExtractedKPUBThumbnailFile)

    def test_generate_thumbnail_from_video(self, video_file):
        node = VideoNode("vid-src-id", "Video", licenses.PUBLIC_DOMAIN, thumbnail=None)
        node.add_file(video_file)
        config.THUMBNAILS = True
        filenames = node.process_files()
        assert len(filenames) == 2, "expected two filenames"
        self.check_has_thumbnail(node)

    def test_generate_tiled_thumbnail(self, document, html, video, audio):
        topic = TopicNode("test-topic", "Topic")
        topic.add_child(document)
        topic.add_child(html)
        topic.add_child(video)
        topic.add_child(audio)
        config.THUMBNAILS = True
        for child in topic.children:  # must process children before topic node
            child.process_files()
        filenames = topic.process_files()
        assert len(filenames) == 1, "expected one filename"
        self.check_has_thumbnail(topic)

    def test_tiled_thumbnail_is_built_from_unconverted_chef_thumbnail(self, tmp_path):
        source = str(tmp_path / "portrait.png")
        portrait = PIL.Image.new("RGB", (1200, 1800), "red")
        portrait.paste("blue", (0, 900, 1200, 1800))
        portrait.save(source)
        child = TopicNode("child", "child", thumbnail=ThumbnailFile(source))
        tiled = TiledThumbnailFile([child])
        expected = str(tmp_path / "expected.png")
        images.create_tiled_image([source], expected)
        os.remove(source)

        filename = tiled.process_file()

        assert config.FAILED_FILES == []
        with (
            PIL.Image.open(config.get_storage_path(filename)) as actual,
            PIL.Image.open(expected) as want,
        ):
            assert actual.tobytes() == want.tobytes()

    def test_unconverted_path_before_processing_is_source_image(self, tmp_path):
        source = str(tmp_path / "landscape.png")
        PIL.Image.new("RGB", (800, 300), "red").save(source)

        unconverted = ThumbnailFile(source).get_unconverted_path()

        with PIL.Image.open(unconverted) as img:
            assert img.size == (800, 300)

    def test_portrait_pdf_thumbnail_is_not_letterboxed(self, tmp_path):
        pdf_path = str(tmp_path / "portrait.pdf")
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=400)
        writer.write(pdf_path)
        filename = ExtractedPdfThumbnailFile(pdf_path).process_file()
        with PIL.Image.open(config.get_storage_path(filename)) as img:
            assert img.convert("RGBA").getchannel("A").getextrema()[0] == 255

    @pytest.mark.parametrize(
        "metadata, dangling_annots",
        [
            ({"/Title": "Chapter 1\nPages: see index"}, False),
            ({"/GTS_PDFXVersion": "PDF/X-1a\nPages: 0"}, False),
            ({"/Title": "Chapter 1\nPages: x"}, True),
        ],
        ids=["unparseable", "zero-after-page-count", "unparseable-with-warnings"],
    )
    def test_pdf_with_pages_line_in_metadata_gets_thumbnail(
        self, tmp_path, metadata, dangling_annots
    ):
        pdf_path = str(tmp_path / "titled.pdf")
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=400)
        writer.add_blank_page(width=200, height=400)
        if dangling_annots:
            # pdfinfo exits 0 but writes "Syntax Error: Invalid XRef entry 99" to stderr.
            writer.pages[0][NameObject("/Annots")] = IndirectObject(99, 0, writer)
        writer.add_metadata(metadata)
        writer.write(pdf_path)

        filename = ExtractedPdfThumbnailFile(pdf_path).process_file()

        assert filename is not None
        assert config.FAILED_FILES == []

    # ERROR PATHS
    ############################################################################

    def _failure_report(self, channel, caplog):
        caplog.clear()
        ChannelManager(channel).check_for_files_failed()
        return caplog.messages[-1]

    def test_zip_without_images_is_reported_under_node_source(
        self, channel, tmp_path, caplog
    ):
        source = str(tmp_path / "text-only.zip")
        with zipfile.ZipFile(source, "w") as zf:
            zf.writestr("index.html", "<html><body>No images</body></html>")
        node = HTML5AppNode(
            "html-src-id",
            "HTML5 App",
            licenses.PUBLIC_DOMAIN,
            uri=source,
            pipeline=FilePipeline(),
            derive_thumbnail=True,
        )
        node.process_files()

        assert self._failure_report(channel, caplog) == (
            f"\tHtml5 html-src-id: {source} \n"
            "\t   Could not extract a thumbnail: the zip contains no images"
        )

    def test_video_ffmpeg_rejects_is_reported_under_node_source(
        self, channel, video_file, stub_on_path, caplog
    ):
        stored = config.get_storage_path(video_file.get_filename())
        stub_on_path("ffmpeg", f'echo "{stored}: Invalid data found" >&2; exit 1')
        node = VideoNode("vid-src-id", "Video", licenses.PUBLIC_DOMAIN)
        node.derive_thumbnail = True
        node.add_file(video_file)
        node.process_files()

        assert self._failure_report(channel, caplog) == (
            f"\tVideo vid-src-id: {video_file.path} \n"
            "\t   Could not extract a thumbnail: Invalid data found"
        )

    def test_non_existent_pdf_fails(self):
        non_existent_path = "does/not/exist.pdf"
        thumbnail_file = ExtractedPdfThumbnailFile(non_existent_path)
        result = thumbnail_file.process_file()

        assert result is None, "expected None result for non-existent PDF"
        assert len(config.FAILED_FILES) == 1, "expected one failed file"
        assert thumbnail_file.filename is None, "filename should remain None"

    def test_invalid_pdf_fails(self, invalid_document_file):
        thumbnail_file = ExtractedPdfThumbnailFile(invalid_document_file.path)
        result = thumbnail_file.process_file()

        assert result is None, "expected None result for invalid PDF"
        assert len(config.FAILED_FILES) == 1, "expected one failed file"
        assert thumbnail_file.filename is None, "filename should remain None"
        assert "Syntax Error" in thumbnail_file.error
        assert "\n" not in thumbnail_file.error

    def test_non_existent_epub_fails(self):
        non_existent_path = "does/not/exist.epub"
        thumbnail_file = ExtractedEPubThumbnailFile(non_existent_path)
        result = thumbnail_file.process_file()

        assert result is None, "expected None result for non-existent EPUB"
        assert len(config.FAILED_FILES) == 1, "expected one failed file"
        assert thumbnail_file.filename is None, "filename should remain None"

    def test_invalid_epub_fails(self, invalid_epub_file):
        thumbnail_file = ExtractedEPubThumbnailFile(invalid_epub_file.path)
        result = thumbnail_file.process_file()

        assert result is None, "expected None result for invalid EPUB"
        assert len(config.FAILED_FILES) == 1, "expected one failed file"
        assert thumbnail_file.filename is None, "filename should remain None"

    def test_non_existent_htmlzip_fails(self):
        non_existent_path = "does/not/exist.zip"
        thumbnail_file = ExtractedHTMLZipThumbnailFile(non_existent_path)
        result = thumbnail_file.process_file()

        assert result is None, "expected None result for non-existent HTML zip"
        assert len(config.FAILED_FILES) == 1, "expected one failed file"
        assert thumbnail_file.filename is None, "filename should remain None"

    def test_invalid_htmlzip_fails(self, html_invalid_file):
        thumbnail_file = ExtractedHTMLZipThumbnailFile(html_invalid_file.path)
        result = thumbnail_file.process_file()

        assert result is None, "expected None result for invalid HTML zip"
        assert len(config.FAILED_FILES) == 1, "expected one failed file"
        assert thumbnail_file.filename is None, "filename should remain None"

    def test_non_existent_mp4_fails(self):
        non_existent_path = "does/not/exist.mp4"
        thumbnail_file = ExtractedVideoThumbnailFile(non_existent_path)
        result = thumbnail_file.process_file()

        assert result is None, "expected None result for non-existent MP4"
        assert len(config.FAILED_FILES) == 1, "expected one failed file"
        assert thumbnail_file.filename is None, "filename should remain None"

    def test_invalid_mp4_fails(self, invalid_video_file):
        thumbnail_file = ExtractedVideoThumbnailFile(invalid_video_file.path)
        result = thumbnail_file.process_file()

        assert result is None, "expected None result for invalid MP4"
        assert len(config.FAILED_FILES) == 1, "expected one failed file"
        assert thumbnail_file.filename is None, "filename should remain None"

    @pytest.mark.parametrize("tool", ["ffprobe", "ffmpeg"])
    def test_hung_video_tool_fails_thumbnail(
        self, video_file, stub_on_path, monkeypatch, tool
    ):
        stub_on_path(tool)
        monkeypatch.setattr(videos, "PROBE_TIMEOUT", 1)
        thumbnail_file = ExtractedVideoThumbnailFile(video_file.path)
        assert thumbnail_file.process_file() is None
        assert config.FAILED_FILES == [thumbnail_file]
        assert "timed out" in thumbnail_file.error

    def test_missing_video_tool_fails_thumbnail(self, video_file, empty_path):
        thumbnail_file = ExtractedVideoThumbnailFile(video_file.path)
        assert thumbnail_file.process_file() is None
        assert config.FAILED_FILES == [thumbnail_file]


SOURCE_CHANNEL = "c" * 32


def _hex_id(prefix, number):
    return f"{prefix}{number:031x}"


class FakeStudio(requests.adapters.BaseAdapter):
    """Answers the contentnode and search endpoints from a list of nodes in tree order."""

    def __init__(self):
        super().__init__()
        self.nodes = []
        self.images = {}
        self.requests = []
        self.failure = None

    def add_node(self, number, color=None, kind=content_kinds.VIDEO):
        node = {
            "node_id": _hex_id("a", number),
            "content_id": _hex_id("b", number),
            "channel_id": SOURCE_CHANNEL,
            "kind": kind,
            "thumbnail_checksum": None,
            "thumbnail_extension": None,
        }
        if color:
            buffer = io.BytesIO()
            PIL.Image.new("RGB", (300, 400), color).save(buffer, "PNG")
            node["thumbnail_checksum"] = _hex_id("d", number)
            node["thumbnail_extension"] = "png"
            url = config.get_storage_url(node["thumbnail_checksum"] + ".png")
            self.images[url] = buffer.getvalue()
        self.nodes.append(node)
        return node

    def send(self, request, **kwargs):
        self.requests.append(request)
        if isinstance(self.failure, Exception):
            raise self.failure
        url = urlparse(request.url)
        params = dict(parse_qsl(url.query))
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = self.failure or 200
        response.reason = "Reason"
        if url.path == "/api/contentnode":
            ids = params["_node_id_channel_id___in"].split(",")
            wanted = set(zip(ids[::2], ids[1::2]))
            body = [n for n in self.nodes if (n["node_id"], n["channel_id"]) in wanted]
        else:
            assert url.path == "/api/search/search"
            body = {
                "results": [
                    {key: n[key] for key in ("node_id", "content_id", "channel_id")}
                    for n in self.nodes
                    if params["keywords"] in (n["content_id"], n.get("title"))
                    and n["channel_id"] == params["channel_id__in"]
                ]
            }
        response._content = json.dumps(body).encode()
        return response

    def close(self):
        pass


@pytest.fixture
def studio(monkeypatch):
    studio = FakeStudio()
    session = requests.Session()
    session.headers["Authorization"] = "Token t"
    session.mount("https://", studio)
    monkeypatch.setattr(config, "SESSION", session)
    monkeypatch.setattr(config, "DOMAIN", config.DEFAULT_DOMAIN)
    monkeypatch.setattr(config, "FAILED_FILES", [])
    monkeypatch.setattr(config, "THUMBNAILS", False)
    _clear_ricecookerfilecache()
    with fake_download_session(studio.images) as downloads:
        studio.downloads = downloads
        yield studio


def _studio_node(number, **kwargs):
    kwargs.setdefault("source_node_id", _hex_id("a", number))
    return StudioContentNode(SOURCE_CHANNEL, **kwargs)


def _local_node(tmp_path, color):
    path = str(tmp_path / f"{color}.png")
    PIL.Image.new("RGB", (300, 400), color).save(path)
    return DocumentNode(color, color, licenses.CC_BY, thumbnail=ThumbnailFile(path))


def _tile_colors(children):
    """The colors of a topic's derived thumbnail, clockwise from the top left."""
    topic = TopicNode("topic", "Topic", derive_thumbnail=True)
    for child in children:
        topic.add_child(child)
    topic.process_files()
    if not topic.files:
        return None
    assert len(topic.files) == 1
    with PIL.Image.open(config.get_storage_path(topic.files[0].filename)) as image:
        width, height = image.size
        image = image.convert("RGB")
        points = [(1, 1), (width - 2, 1), (width - 2, height - 2), (1, height - 2)]
        return [image.getpixel(point) for point in points]


RED, LIME, BLUE, WHITE = (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255)


class TestStudioContentNodeTiles:
    def test_topic_tiles_thumbnails_looked_up_on_studio(self, studio):
        for number, color in enumerate(["red", "lime", "white", "blue"]):
            studio.add_node(number, color)
        nodes = [_studio_node(number) for number in range(4)]

        assert _tile_colors(nodes) == [RED, LIME, BLUE, WHITE]
        assert len(studio.requests) == 1
        assert studio.requests[0].headers["Authorization"] == "Token t"
        assert [node.files for node in nodes] == [[]] * 4

    def test_local_and_studio_thumbnails_keep_tree_order(self, studio, tmp_path):
        studio.add_node(0, "red")
        studio.add_node(1, "white")
        children = [
            _studio_node(0),
            _local_node(tmp_path, "lime"),
            _studio_node(1),
            _local_node(tmp_path, "blue"),
        ]

        assert _tile_colors(children) == [RED, LIME, BLUE, WHITE]

    def test_no_lookup_once_the_tile_is_full(self, studio, tmp_path):
        studio.add_node(0, "red")
        colors = ["red", "lime", "white", "blue"]
        children = [_local_node(tmp_path, color) for color in colors]

        assert _tile_colors([*children, _studio_node(0)]) == [RED, LIME, BLUE, WHITE]
        assert studio.requests == []

    @pytest.mark.parametrize("source_node_id", [None, _hex_id("e", 1)])
    def test_node_is_found_by_content_id(self, studio, source_node_id):
        topic = studio.add_node(0, "lime", kind=content_kinds.TOPIC)
        mention = studio.add_node(1, "blue")
        topic["content_id"] = mention["title"] = _hex_id("b", 2)
        studio.add_node(2, "red")
        node = _studio_node(
            2, source_node_id=source_node_id, source_content_id=_hex_id("b", 2)
        )

        assert _tile_colors([node]) == [RED] * 4

    def test_nodes_without_a_studio_thumbnail_are_skipped(self, studio):
        studio.add_node(0)
        studio.add_node(2, "red")

        assert _tile_colors([_studio_node(n) for n in range(3)]) == [RED] * 4

    def test_source_nodes_can_be_an_iterator(self, studio):
        studio.add_node(0, "red")

        assert len(TiledThumbnailFile(iter([_studio_node(0)])).sources) == 1

    def test_no_tile_when_studio_has_no_thumbnails(self, studio):
        studio.add_node(0)

        assert _tile_colors([_studio_node(0)]) is None

    def test_overridden_thumbnail_is_tiled_without_a_lookup(self, studio, tmp_path):
        studio.add_node(0, "red")
        override = _local_node(tmp_path, "blue").files[0]

        assert _tile_colors([_studio_node(0, thumbnail=override)]) == [BLUE] * 4
        assert studio.requests == []

    def test_lookups_are_batched_within_the_request_line_limit(self, studio):
        studio.add_node(119, "red")

        assert _tile_colors([_studio_node(n) for n in range(120)]) == [RED] * 4
        assert len(studio.requests) == 3
        assert all(
            len(f"GET {r.path_url} HTTP/1.1\r\n") <= 4094 for r in studio.requests
        )

    @pytest.mark.parametrize(
        "failure, reason",
        [
            (500, "HTTP 500 Reason"),
            (
                requests.ConnectionError(
                    MaxRetryError(None, "/x", OSError("Connection refused"))
                ),
                "Connection refused",
            ),
        ],
    )
    def test_failed_lookup_is_warned_about_once_and_left_out(
        self, studio, tmp_path, caplog, failure, reason
    ):
        studio.failure = failure
        children = [
            *[_studio_node(n, source_content_id=_hex_id("b", n)) for n in range(60)],
            _local_node(tmp_path, "blue"),
        ]

        with caplog.at_level(logging.WARNING):
            assert _tile_colors(children) == [BLUE] * 4

        assert len(studio.requests) == 1
        (message,) = [r.getMessage() for r in caplog.records]
        assert message.startswith(str(children[0]))
        assert message.endswith(f"to tile: {reason}")
        assert "\n" not in message

    def test_failed_thumbnail_download_names_its_node(self, studio):
        source = studio.add_node(0, "red")
        studio.images.clear()
        node = _studio_node(0)

        assert _tile_colors([node]) is None
        (failed,) = config.FAILED_FILES
        assert failed.node is node
        assert source["thumbnail_checksum"] in failed.path

    def test_no_lookup_without_a_token(self, studio, tmp_path, caplog):
        studio.add_node(0, "red")
        studio.add_node(1, "lime")
        del config.SESSION.headers["Authorization"]
        children = [_studio_node(0), _studio_node(1), _local_node(tmp_path, "blue")]

        with caplog.at_level(logging.WARNING), processing_run():
            assert _tile_colors(children) == [BLUE] * 4

        assert studio.requests == []
        (message,) = [r.getMessage() for r in caplog.records]
        assert message.startswith("Not logged in to Studio")

    def test_nested_topics_share_lookups_and_downloads(self, studio, monkeypatch):
        monkeypatch.setattr(config, "UPDATE", True)
        source = studio.add_node(0, "red")
        node = _studio_node(
            0, source_node_id=None, source_content_id=source["content_id"]
        )
        inner = TopicNode("inner", "Inner", derive_thumbnail=True)
        outer = TopicNode("outer", "Outer", derive_thumbnail=True)
        inner.add_child(node)
        outer.add_child(inner)

        with processing_run():
            inner.process_files()
            outer.process_files()

        assert [len(topic.files) for topic in (inner, outer)] == [1, 1]
        assert set(Counter(r.url for r in studio.requests).values()) == {1}
        assert set(Counter(studio.downloads).values()) == {1}
