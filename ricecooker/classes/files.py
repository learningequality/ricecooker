import os
import tempfile
from functools import partial
from itertools import islice
from urllib.parse import urlparse

from le_utils.constants import exercises
from le_utils.constants import file_formats
from le_utils.constants import format_presets
from le_utils.constants import languages
from requests import HTTPError

from ricecooker.utils.caching import FILECACHE
from ricecooker.utils.caching import get_cache_filename
from ricecooker.utils.encodings import exts_from_mimetype
from ricecooker.utils.failures import failure_reason
from ricecooker.utils.images import ChromiumUnavailableError
from ricecooker.utils.images import create_image_from_epub
from ricecooker.utils.images import create_image_from_pdf_page
from ricecooker.utils.images import create_image_from_zip
from ricecooker.utils.images import create_image_from_zip_screenshot
from ricecooker.utils.images import create_tiled_image
from ricecooker.utils.images import THUMBNAIL_RESIZE
from ricecooker.utils.images import ThumbnailGenerationError
from ricecooker.utils.paths import resolve_path_ext
from ricecooker.utils.pipeline import FilePipeline
from ricecooker.utils.pipeline.convert import AudioCompressionHandler
from ricecooker.utils.pipeline.convert import ImageConversionHandler
from ricecooker.utils.pipeline.convert import SubtitleConversionHandler
from ricecooker.utils.pipeline.convert import VideoCompressionHandler
from ricecooker.utils.pipeline.exceptions import ExpectedFileException
from ricecooker.utils.pipeline.exceptions import InvalidFileException
from ricecooker.utils.pipeline.transfer import CatchAllWebResourceDownloadHandler
from ricecooker.utils.pipeline.transfer import CONVERT_EXTENSIONS
from ricecooker.utils.pipeline.transfer import path_ext_or_none
from ricecooker.utils.pipeline.transfer import WebResourceHandler
from ricecooker.utils.processing_run import run_once
from ricecooker.utils.storage import copy_file_to_storage
from ricecooker.utils.studio import StudioThumbnailLookup
from ricecooker.utils.videos import extract_thumbnail_from_video
from ricecooker.utils.youtube import get_language_with_alpha2_fallback

from .. import config
from ..exceptions import UnknownFileTypeError

fallback_pipeline = FilePipeline()

# Lookup table for convertible file formats for a given preset
# used for converting avi/flv/etc. videos and srt subtitles
CONVERTIBLE_FORMATS = {p.id: p.convertible_formats for p in format_presets.PRESETLIST}

KNOWN_EXTENSIONS = {ext for ext, _ in file_formats.choices} | CONVERT_EXTENSIONS

HTML_EXTENSIONS = {
    ext for t in WebResourceHandler.HTML_CONTENT_TYPES for ext in exts_from_mimetype(t)
}


def split_known_extension(filename):
    stem, ext = os.path.splitext(filename)
    if ext[1:].lower() not in KNOWN_EXTENSIONS:
        return filename, ""
    return stem, ext


class ThumbnailPresetMixin(object):
    def get_preset(self):
        thumbnail_preset = self.node.get_thumbnail_preset()
        if thumbnail_preset is None:
            UnknownFileTypeError("Thumbnails are not supported for node kind.")
        return thumbnail_preset


class File(object):
    original_filename = None
    node = None
    error = None
    default_ext = None
    filename = None
    language = None
    assessment_item = None
    is_primary = False
    duration = None
    skip_upload = False
    default_preset = None
    content_node_metadata = None

    def __init__(
        self,
        preset=None,
        language=None,
        default_ext=None,
        source_url=None,
        duration=None,
        original_filename=None,
        filename=None,
        **kwargs,
    ):
        # Extra keys are tolerated so a pipeline file-metadata dict splats in.
        self.preset = preset
        self.set_language(language)
        self.default_ext = default_ext or self.default_ext
        self.source_url = source_url
        self.duration = duration
        self.original_filename = original_filename
        self.filename = filename

    def set_language(self, language):
        """Set self.language to internal lang. repr. code from str or Language object."""
        if isinstance(language, str):
            language_obj = languages.getlang(language)
            if language_obj:
                self.language = language_obj.code
            else:
                raise TypeError("Language code {} not found".format(language))
        if isinstance(language, languages.Language):
            self.language = language.code

    def validate(self):
        pass

    def get_preset(self):
        if self.preset:
            return self.preset
        if self.default_preset:
            return self.default_preset
        raise NotImplementedError(
            f"preset must be set if preset and default_preset isn't specified when creating {self.__class__.__name__} "
            f"object for file {self.filename} ({self.original_filename})"
        )

    def _record_failure(self, err):
        if self.error is None:
            config.FAILED_FILES.append(self)
        self.error = str(err)

    def _clear_failure(self):
        if self.error is not None and self in config.FAILED_FILES:
            config.FAILED_FILES.remove(self)
        self.error = None

    def get_filename(self):
        if self.filename:
            return self.filename
        return run_once(self, self.process_file)

    @property
    def checksum(self):
        return self.get_filename().split(".")[0]

    @property
    def extension(self):
        return self.get_filename().split(".")[1]

    @property
    def size(self):
        return os.path.getsize(config.get_existing_storage_path(self.get_filename()))

    def truncate_fields(self):
        owner = self.node or self.assessment_item
        source_id = owner.source_id if owner else self.__class__.__name__
        if (
            self.original_filename
            and len(self.original_filename) > config.MAX_ORIGINAL_FILENAME_LENGTH
        ):
            config.print_truncate(
                "original_filename", source_id, self.original_filename
            )
            stem, ext = split_known_extension(self.original_filename)
            self.original_filename = (
                stem[: config.MAX_ORIGINAL_FILENAME_LENGTH - len(ext)] + ext
            )

        if self.source_url and len(self.source_url) > config.MAX_SOURCE_URL_LENGTH:
            config.print_truncate("file_source_url", source_id, self.source_url)
            self.source_url = self.source_url[: config.MAX_SOURCE_URL_LENGTH]

    def file_dict(self, filename=None):
        if not filename:
            filename = self.get_filename()
        return {
            "size": self.size,
            "preset": self.get_preset(),
            "filename": filename,
            "original_filename": self.original_filename,
            "language": self.language,
            "source_url": self.source_url,
            "duration": self.duration,
        }

    def to_dict(self):
        filename = self.get_filename()

        # If file was successfully downloaded, return dict
        # Otherwise return None
        if filename:
            if os.path.isfile(config.get_storage_path(filename)):
                return self.file_dict(filename=filename)
            else:
                config.LOGGER.warning(
                    "File not found: {}".format(config.get_storage_path(filename))
                )

        return None

    def process_file(self):
        return self.filename


class DownloadFile(File):
    allowed_formats = None
    pipeline_context = {}

    def __init__(self, path, context=None, **kwargs):
        self.path = path.strip()
        super(DownloadFile, self).__init__(**kwargs)
        if self.default_ext:
            self.default_ext = self.default_ext.lower().lstrip(".")
        self.context = {
            "default_ext": self.default_ext,
            # A File's class fixes its format.
            "preserve_kind": True,
            "render_html": self.allowed_formats is None
            or file_formats.HTML5 in self.allowed_formats,
            **self.pipeline_context,
        }
        self.context.update(context or {})

    def validate(self):
        assert self.path, "{} must have a path".format(self.__class__.__name__)

    def _accepts_default_ext(self, ext):
        if self.allowed_formats is None:
            return (
                ext in KNOWN_EXTENSIONS
                and ext not in SubtitleConversionHandler.EXTENSIONS
            )
        return ext in self.allowed_formats

    def _default_ext_context(self):
        ext = self.context.get("default_ext")
        class_ext = type(self).default_ext
        if not ext or ext == class_ext:
            return {}
        if (
            self.context.get("ext")
            or path_ext_or_none(self.path) in CONVERT_EXTENSIONS
            or (
                ext in HTML_EXTENSIONS and self._accepts_default_ext(file_formats.HTML5)
            )
        ):
            return {"default_ext": class_ext}
        if self._accepts_default_ext(ext):
            return {"reject_non_video_default_ext": self.allowed_formats is None}
        return {"default_ext": class_ext, "rejected_default_ext": ext}

    def _reject_known_incompatible_ext(self):
        if (
            self.allowed_formats is None
            or path_ext_or_none(self.path) not in CONVERT_EXTENSIONS
        ):
            return
        extension = resolve_path_ext(self.path, declared_ext=self.context.get("ext"))
        if extension not in self.allowed_formats:
            raise InvalidFileException(
                f"Incompatible extension {extension} for {self.__class__.__name__}"
            )

    def __str__(self):
        return self.path

    def process_file(self):
        try:
            self.validate()
            self._reject_known_incompatible_ext()
            pipeline = config.FILE_PIPELINE or fallback_pipeline
            metadata = pipeline.execute(
                self.path,
                context={**self.context, **self._default_ext_context()},
                skip_cache=config.UPDATE,
            )[0]
            metadata = metadata.to_dict()
            if not metadata.get("filename"):
                raise InvalidFileException("File could not be processed by pipeline")
            if (
                self.allowed_formats is not None
                and path_ext_or_none(metadata["filename"]) not in self.allowed_formats
            ):
                raise InvalidFileException(
                    f"Processed into {metadata['filename']}, incompatible with {self.__class__.__name__}"
                )
            for key in metadata:
                if key == "path":
                    # Don't overwrite the input path.
                    continue
                setattr(self, key, metadata[key])
            self._clear_failure()
            return super().process_file()
        except (ExpectedFileException, InvalidFileException) as err:
            config.LOGGER.debug("Failed to download {}, error is: {}".format(self, err))
            self._record_failure(err)
            return None


class ImageDownloadFile(DownloadFile):
    allowed_formats = ImageConversionHandler.EXTENSIONS | {file_formats.SVG}


class ThumbnailFile(ThumbnailPresetMixin, ImageDownloadFile):
    allowed_formats = ImageConversionHandler.EXTENSIONS
    default_ext = file_formats.PNG
    pipeline_context = THUMBNAIL_RESIZE
    unconverted_filename = None

    def get_unconverted_path(self):
        filename = self.get_filename()
        return config.get_storage_path(self.unconverted_filename or filename)


def _ffmpeg_context(settings_key, ffmpeg_settings):
    if ffmpeg_settings is False:
        return {"compress": False}
    return {settings_key: ffmpeg_settings or {}}


class AudioFile(DownloadFile):
    default_ext = file_formats.MP3
    allowed_formats = AudioCompressionHandler.EXTENSIONS
    is_primary = True
    default_preset = format_presets.AUDIO

    def __init__(self, path, ffmpeg_settings=None, **kwargs):
        super(AudioFile, self).__init__(
            path, context=_ffmpeg_context("audio_settings", ffmpeg_settings), **kwargs
        )


class DocumentFile(DownloadFile):
    default_ext = file_formats.PDF
    allowed_formats = {file_formats.PDF}
    is_primary = True
    default_preset = format_presets.DOCUMENT


class EPubFile(DownloadFile):
    default_ext = file_formats.EPUB
    allowed_formats = {file_formats.EPUB}
    is_primary = True
    default_preset = format_presets.EPUB


class BloomPubFile(DownloadFile):
    default_ext = file_formats.BLOOMPUB
    allowed_formats = {file_formats.BLOOMPUB, file_formats.BLOOMD}
    is_primary = True
    default_preset = format_presets.BLOOMPUB


class HTMLZipFile(DownloadFile):
    default_ext = file_formats.HTML5
    allowed_formats = {file_formats.HTML5}
    is_primary = True
    default_preset = format_presets.HTML5_ZIP

    def process_file(self):
        options = (self.node and self.node.extra_fields.get("options")) or {}
        if options.get("entry"):
            self.context.update(entry=options["entry"], explicit_entry=True)
        return super().process_file()


class H5PFile(DownloadFile):
    default_ext = file_formats.H5P
    allowed_formats = {file_formats.H5P}
    is_primary = True
    default_preset = format_presets.H5P_ZIP


class VideoFile(DownloadFile):
    default_ext = file_formats.MP4
    allowed_formats = VideoCompressionHandler.EXTENSIONS
    is_primary = True

    def __init__(self, path, ffmpeg_settings=None, **kwargs):
        super(VideoFile, self).__init__(
            path, context=_ffmpeg_context("video_settings", ffmpeg_settings), **kwargs
        )


class WebVideoFile(DownloadFile):
    is_primary = True
    default_ext = file_formats.MP4
    allowed_formats = VideoCompressionHandler.EXTENSIONS

    def __init__(
        self,
        web_url,
        download_settings=None,
        high_resolution=False,
        maxheight=None,
        **kwargs,
    ):
        super(WebVideoFile, self).__init__(web_url, **kwargs)
        if download_settings:
            self.context["yt_dlp_settings"] = download_settings
        if maxheight:
            self.context["max_height"] = maxheight
        self.context["high_resolution"] = high_resolution


class YouTubeVideoFile(WebVideoFile):
    def __init__(self, youtube_id, **kwargs):
        super(YouTubeVideoFile, self).__init__(
            "http://www.youtube.com/watch?v={}".format(youtube_id), **kwargs
        )


class YouTubeSubtitleFile(DownloadFile):
    """
    Helper class for downloading youtube subtitles.
    Args:
       youtube_id (string): YouTube ID of video (required)
       language (string): internal language id format `{primary_code}` or `{primary_code}-{subcode}` (required) \
                          alternatively, you can provide the language code recognized by YouTube.
    Use the helper method `is_youtube_subtitle_file_supported_language` to check
    if `language` is a supported code before creating the `YouTubeSubtitleFile`.
    """

    default_ext = file_formats.VTT
    default_preset = format_presets.VIDEO_SUBTITLE

    def __init__(self, youtube_id, language=None, **kwargs):
        if isinstance(language, languages.Language):
            language = language.code
        self.youtube_language = language
        super().__init__(
            "http://www.youtube.com/watch?v={}".format(youtube_id),
            context={
                "subtitle_languages": [language],
                "download_video": False,
                "default_ext": None,
            },
            language=get_language_with_alpha2_fallback(language).code,
            **kwargs,
        )
        self.youtube_url = self.path
        assert self.language, "Subtitles must have a language"


class SubtitleFile(DownloadFile):
    default_ext = file_formats.VTT
    allowed_formats = SubtitleConversionHandler.EXTENSIONS
    default_preset = format_presets.VIDEO_SUBTITLE

    def __init__(self, path, **kwargs):
        """
        If `subtitlesformat` arg is empty, then type will be detected and converted if supported
        """
        self.subtitlesformat = self.ext = kwargs.pop("subtitlesformat", None)
        super(SubtitleFile, self).__init__(path, **kwargs)
        assert self.language, "Subtitles must have a language"
        self.context = {
            "language": self.language,
            "default_ext": self.default_ext,
            "ext": self.ext,
            # PHP and similar endpoints serve subtitles as text/html.
            "render_html": False,
        }


class Base64ImageFile(ThumbnailPresetMixin, DownloadFile):
    allowed_formats = ImageConversionHandler.EXTENSIONS
    default_ext = file_formats.PNG
    pipeline_context = THUMBNAIL_RESIZE

    def __init__(self, encoding, **kwargs):
        super().__init__(encoding, **kwargs)


class _ExerciseBase64ImageFile(DownloadFile):
    default_ext = file_formats.PNG
    default_preset = format_presets.EXERCISE_IMAGE

    def get_replacement_str(self):
        return self.get_filename() or self.path


class _ExerciseImageFile(ImageDownloadFile):
    default_preset = format_presets.EXERCISE_IMAGE

    def get_replacement_str(self):
        return self.get_filename() or self.path


class _ExerciseGraphieFile(File):
    default_ext = file_formats.GRAPHIE
    default_preset = format_presets.EXERCISE_GRAPHIE

    def __init__(self, path, ka_language, **kwargs):
        super().__init__(**kwargs)
        self.original_filename = path.split("/")[-1].split(".")[0]
        self.path = path
        self.ka_language = ka_language

    def validate(self):
        try:
            parsed_url = urlparse(self.path)
            if not parsed_url.scheme == "http" and not parsed_url.scheme == "https":
                raise ValueError("Invalid URL")
        except ValueError:
            raise ValueError("_ExerciseGraphieFile must have a valid URL")

    def get_replacement_str(self):
        if "http" in self.path:
            return self.path.split("/")[-1].split(".")[0] or self.path
        else:
            return self.path.split(os.path.sep)[-1].split(".")[0] or self.path

    def process_file(self):
        """download: download a web+graphie file
        Args: None
        Returns: None
        """
        try:
            self.filename = self.generate_graphie_file()
            config.LOGGER.info("\t--- Generated graphie {}".format(self.filename))
            self._clear_failure()
            return self.filename
        # Catch errors related to reading file path and handle silently
        except tuple(CatchAllWebResourceDownloadHandler.HANDLED_EXCEPTIONS) as err:
            self._record_failure(failure_reason(err, self.path))

    def generate_graphie_file(self):
        if self.ka_language is None:
            raise ValueError("ka_language must be specified")
        key = "GRAPHIE: {}".format(
            self.path + (self.ka_language if self.ka_language != "en" else "")
        )

        cache_file = get_cache_filename(key)
        if not config.UPDATE and cache_file:
            return cache_file

        tempf = tempfile.NamedTemporaryFile(
            suffix=".{}".format(file_formats.GRAPHIE), delete=False
        )
        # Initialize hash and files
        delimiter = bytes(exercises.GRAPHIE_DELIMITER, "UTF-8")
        config.LOGGER.info("\tDownloading graphie {}".format(self.original_filename))
        # Write to graphie file
        r = config.DOWNLOAD_SESSION.get(self.path + ".svg", stream=True)
        r.raise_for_status()
        for chunk in r.iter_content():
            tempf.write(chunk)
        tempf.write(delimiter)
        # Separate the path into these components, splitting on the final /
        # in the same way that the KA frontend code does for localization here:
        # https://github.com/Khan/perseus/blob/458d3ed600be91dd75a30a80bfac1fbd87c60bcd/packages/perseus/src/util/graphie-utils.ts#L75
        if self.ka_language == "en":
            json_path_base = self.path
        else:
            base_path, _, file_hash = self.path.rpartition("/")
            json_path_base = base_path + "/" + self.ka_language + "/" + file_hash
        should_cache = True
        try:
            r = config.DOWNLOAD_SESSION.get(json_path_base + "-data.json", stream=True)
            r.raise_for_status()
        except HTTPError:
            if self.ka_language == "en":
                raise
            r = config.DOWNLOAD_SESSION.get(self.path + "-data.json", stream=True)
            r.raise_for_status()
            should_cache = False
        for chunk in r.iter_content():
            tempf.write(chunk)
        tempf.close()
        filename = copy_file_to_storage(tempf.name, ext=file_formats.GRAPHIE)
        os.unlink(tempf.name)
        if should_cache:
            FILECACHE.set(key, bytes(filename, "utf-8"))
        return filename


# EXTRACTED THUMBNAILS
################################################################################


class ExtractedThumbnailFile(ThumbnailFile):
    extractor_kwargs = {}  # subclass can specify additional options

    def __init__(self, path, storage_path=None, **kwargs):
        """
        Args:
            path: the original path or URL of the source file
            storage_path: the stored copy to extract from, if not `path`
        """
        super().__init__(path, **kwargs)
        self.storage_path = storage_path or self.path

    def process_file(self):
        """
        Generate the thumbnail from source file in `self.storage_path` by calling the
        ``extractor_fun`` method of the subclass.
        Returns: filename or None
        """
        config.LOGGER.info("\t--- Extracting thumbnail from {}".format(self.path))
        tempf = tempfile.NamedTemporaryFile(
            suffix=".{}".format(file_formats.PNG), delete=False
        )
        tempf.close()
        try:
            self.extractor_fun(self.storage_path, tempf.name, **self.extractor_kwargs)
            filename = copy_file_to_storage(tempf.name, ext=file_formats.PNG)
            os.unlink(tempf.name)
            config.LOGGER.info("\t--- Extracted thumbnail {}".format(filename))
            self.filename = filename
            self._clear_failure()
        except ThumbnailGenerationError as err:
            config.LOGGER.warning(
                "\t    Failed to extract thumbnail from {}: {}".format(self.path, err)
            )
            self.filename = None
            self._record_failure(f"Could not extract a thumbnail: {err}")
        return self.filename

    def extractor_fun(self, fpath_in, thumbpath_out, **kwargs):
        """
        The function in the subclass that performs the thumbnail generation.
        Args:
            fpath_in: the local path of the source file
            thumbpath_out: the destination path to write thumbnail to (temp file)
            **kwargs: any additional class-specific arguments passed in
        """
        raise NotImplementedError("The subclass must implement this method.")


class ExtractedPdfThumbnailFile(ExtractedThumbnailFile):
    extractor_kwargs = {"page_number": 0, "crop": None}

    def extractor_fun(self, fpath_in, thumbpath_out, **kwargs):
        create_image_from_pdf_page(fpath_in, thumbpath_out, **kwargs)


class ExtractedEPubThumbnailFile(ExtractedThumbnailFile):
    extractor_kwargs = {"crop": None}

    def extractor_fun(self, fpath_in, thumbpath_out, **kwargs):
        create_image_from_epub(fpath_in, thumbpath_out, **kwargs)


class ExtractedHTMLZipThumbnailFile(ExtractedThumbnailFile):
    extractor_kwargs = {"crop": "smart"}

    def extractor_fun(self, fpath_in, thumbpath_out, **kwargs):
        try:
            create_image_from_zip_screenshot(fpath_in, thumbpath_out, **kwargs)
            return
        except ChromiumUnavailableError:
            pass
        except ThumbnailGenerationError as err:
            config.LOGGER.warning(
                "\t    Screenshot render of {} failed, falling back to biggest-image "
                "heuristic: {}".format(self.path, err)
            )
        create_image_from_zip(fpath_in, thumbpath_out, **kwargs)


class ExtractedKPUBThumbnailFile(ExtractedHTMLZipThumbnailFile):
    pass


class ExtractedVideoThumbnailFile(ExtractedThumbnailFile):
    extractor_kwargs = {"overwrite": True}

    def extractor_fun(self, fpath_in, thumbpath_out, **kwargs):
        extract_thumbnail_from_video(fpath_in, thumbpath_out, **kwargs)


def _studio_thumbnail(filename, node):
    thumbnail = ThumbnailFile(config.get_storage_url(filename))
    thumbnail.node = node
    return thumbnail


def _iter_thumbnails(nodes):
    from .nodes import StudioContentNode

    nodes = list(nodes)
    lookup = StudioThumbnailLookup(
        [node for node in nodes if isinstance(node, StudioContentNode)]
    )
    for node in nodes:
        images = [
            f for f in node.files if isinstance(f, ThumbnailFile) and f.get_filename()
        ]
        if images:
            yield images[0]
        elif isinstance(node, StudioContentNode):
            filename = lookup.get_filename(node)
            if filename:
                thumbnail = run_once(
                    ("studio-thumbnail", filename),
                    partial(_studio_thumbnail, filename, node),
                )
                if thumbnail.get_filename():
                    yield thumbnail


class TiledThumbnailFile(ThumbnailPresetMixin, File):
    allowed_formats = [file_formats.JPG, file_formats.JPEG, file_formats.PNG]
    max_tiles = 4

    def __init__(self, source_nodes, **kwargs):
        self.sources = list(islice(_iter_thumbnails(source_nodes), self.max_tiles))
        super(TiledThumbnailFile, self).__init__(**kwargs)

    def process_file(self):
        self.filename = self.generate_tiled_image()
        config.LOGGER.info("\t--- Tiled image {}".format(self.filename))
        return self.filename

    def generate_tiled_image(self):
        num_pictures = 0
        if len(self.sources) >= self.max_tiles:
            num_pictures = self.max_tiles
        elif len(self.sources) >= 1:
            num_pictures = 1
        else:
            return None
        config.LOGGER.info("\tGenerating tiled thumbnail.")
        images = [f.get_unconverted_path() for f in self.sources[:num_pictures]]
        with tempfile.NamedTemporaryFile(
            suffix=".{}".format(file_formats.PNG)
        ) as tempf:
            tempf.close()
            create_tiled_image(images, tempf.name)
            filename = copy_file_to_storage(tempf.name, ext=file_formats.PNG)
            return filename


class StudioFile(File):
    """
    Reuse a file that we already know to exist on the remote (Studio).
    This allows for channels to be updated without having to redownload all files again.
    """

    skip_upload = True
    size = None

    def __init__(self, checksum, ext, preset, is_primary=False, **kwargs):
        kwargs["preset"] = preset
        super(StudioFile, self).__init__(**kwargs)
        self._validated = False
        self.filename = "{}.{}".format(checksum, ext)
        self.is_primary = is_primary

    def validate(self):
        if not self._validated:
            file_url = config.get_storage_url(self.filename)
            response = config.DOWNLOAD_SESSION.head(file_url)
            try:
                response.raise_for_status()
            except Exception as e:
                raise ValueError(
                    "Could not find remote file {} for reason {}".format(
                        self.filename, e
                    )
                )
            self.size = int(response.headers.get("Content-Length", 0))
            self._validated = True

    def to_dict(self):
        return self.file_dict()

    def __str__(self):
        return self.filename


# add alias for back-compatibility
RemoteFile = StudioFile
