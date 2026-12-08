import mimetypes
import os
from copy import deepcopy
from typing import Dict
from typing import Optional

from le_utils.constants import format_presets

from ricecooker import config
from ricecooker.utils.pipeline.context import _recursive_update
from ricecooker.utils.pipeline.context import FileMetadata

from .convert import ConversionStageHandler
from .exceptions import ExpectedFileException
from .exceptions import InvalidFileException
from .extract_metadata import ExtractMetadataStageHandler
from .file_handler import CompositeHandler
from .transfer import DownloadStageHandler

# Do this to prevent import of broken Windows filetype registry that makes guesstype not work.
# https://www.thecodingforums.com/threads/mimetypes-guess_type-broken-in-windows-on-py2-7-and-python-3-x.952693/
mimetypes.init([os.path.abspath(os.path.join(os.path.dirname(__file__), "mime.types"))])


class FilePipeline(CompositeHandler):
    """
    A class to manage a sequence of handlers and execute them in order.
    Each handler should be a subclass of Handler.
    The pipeline object will store global context that will be passed to each handler,
    but will be overridden by the context generated during the course of a file's processing.

    This pipeline can be customized by passing `children` as an argument to the constructor.

    For example to add a custom stage to the pipeline, you can do:
    ```python
    from ricecooker.utils.pipeline import FilePipeline
    from ricecooker.utils.pipeline.custom_stage import CustomStageHandler
    pipeline = FilePipeline(children=[CustomStageHandler()])
    ```

    To just modify one of the existing stages, you can do:
    ```python
    from ricecooker.utils.pipeline import FilePipeline
    from ricecooker.utils.pipeline.convert import ConversionStageHandler
    from ricecooker.utils.pipeline.extract_metadata import ExtractMetadataStageHandler
    from ricecooker.utils.pipeline.transfer import DownloadStageHandler
    from ricecooker.utils.pipeline.transfer import DiskResourceHandler

    download_stage = DownloadStageHandler(children=[DiskResourceHandler()])
    pipeline = FilePipeline(children=[download_stage, ConversionStageHandler(), ExtractMetadataStageHandler()])
    ```
    This will replace the default `DownloadStageHandler` with a new one that has a `DiskResourceHandler` as its only child.

    Instead of a combined `default_context`, a stage's handler can be configured directly with init-time context:
    ```python
    from ricecooker.utils.pipeline import FilePipeline
    from ricecooker.utils.pipeline.convert import ConversionStageHandler, VideoCompressionHandler
    from ricecooker.utils.pipeline.extract_metadata import ExtractMetadataStageHandler
    from ricecooker.utils.pipeline.transfer import DownloadStageHandler

    convert = ConversionStageHandler(children=[VideoCompressionHandler(video_settings={"crf": 28})])
    pipeline = FilePipeline(children=[DownloadStageHandler(), convert, ExtractMetadataStageHandler()])
    ```
    Context passed to `execute()` (and the pipeline's `default_context`) overrides a handler's init context.
    """

    DEFAULT_CHILDREN = [
        DownloadStageHandler,
        ConversionStageHandler,
        ExtractMetadataStageHandler,
    ]

    def __init__(self, children=None, default_context=None):
        super().__init__(children=children)
        self.default_context = default_context or {}

    def _merge_context(self, context):
        context = _recursive_update(deepcopy(self.default_context), context or {})
        if not (
            self.default_context.get("compress", True) and context.get("compress", True)
        ):
            context.update(video_settings={}, audio_settings={})
        else:
            context["explicit_settings"] = [
                key
                for key in ("video_settings", "audio_settings")
                if context.get(key, {}) != self.default_context.get(key, {})
            ]
        return context

    @staticmethod
    def _stage_should_handle(handler, path, context):
        if isinstance(handler, DownloadStageHandler):
            return handler.should_handle(path, context=context)
        return handler.should_handle(path)

    def should_handle(self, path: str, context: Optional[Dict] = None) -> bool:
        context = self._merge_context(context)
        return any(
            self._stage_should_handle(handler, path, context)
            for handler in self._children
        )

    def execute(
        self,
        path: str,
        context: Optional[Dict] = None,
        skip_cache: Optional[bool] = False,
        skip_download_cache: Optional[bool] = False,
    ) -> list[FileMetadata]:
        """
        Execute the pipeline for a given file path.
        """
        context = self._merge_context(context)
        file_metadata_list = [FileMetadata(path=path)]
        for handler in self._children:
            updated_file_metadata_list = []
            for file_metadata in file_metadata_list:
                if file_metadata.error is not None:
                    updated_file_metadata_list.append(file_metadata)
                    continue
                scoped_context = deepcopy(context)
                scoped_context.update(file_metadata.to_dict())
                if self._stage_should_handle(
                    handler, file_metadata.path, scoped_context
                ):
                    # Execute the handler and get the new list of metadata
                    try:
                        new_metadata_list = handler.execute(
                            file_metadata.path,
                            context=scoped_context,
                            skip_cache=skip_cache
                            or (
                                skip_download_cache
                                and isinstance(handler, DownloadStageHandler)
                            ),
                        )
                    except (ExpectedFileException, InvalidFileException) as e:
                        if not (
                            file_metadata.preset == format_presets.VIDEO_SUBTITLE
                            and len(file_metadata_list) > 1
                        ):
                            raise
                        error = f"Skipping {file_metadata.language} subtitles for {path}: {e}"
                        config.LOGGER.warning(f"\t{error}")
                        new_metadata_list = [FileMetadata(error=error)]
                    for new_metadata in new_metadata_list:
                        # For each new metadata in the returned list
                        # make a unique copy of the existing metadata and
                        # merge the new metadata into the existing metadata
                        updated_file_metadata_list.append(
                            file_metadata.merge(new_metadata)
                        )
                else:
                    # Otherwise, it's a noop
                    updated_file_metadata_list.append(file_metadata)
            file_metadata_list = updated_file_metadata_list
        return file_metadata_list
