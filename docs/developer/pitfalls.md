Development pitfalls
====================
Traps in ricecooker's tests and docs that fail silently or with a misleading error, and what to do instead.


`conftest` shadowing
--------------------
One pytest command naming a `tests/utils` path plus any file that does `from conftest import …` fails collection with `ImportError: cannot import name … from 'conftest' (tests/utils/conftest.py)`, in either order. The full suite and `-k` filters collect fine.

Instead:
- Run `tests/utils` paths in their own pytest command.
- Put new shared helpers in a module whose import name no other test directory reuses, such as `fake_session` (`tests/fake_session.py`) or `pipeline.helpers` (`tests/pipeline/helpers.py`), not in a `conftest.py` imported by name.


Relative storage path
---------------------
pytest-env sets `RICECOOKER_STORAGE=./.pytest_storage`, so `config.STORAGE_DIRECTORY` is relative while `config.get_storage_path()` returns absolute paths: `config.STORAGE_DIRECTORY not in error` always passes.

Instead: compare `os.path.abspath(config.STORAGE_DIRECTORY)`, as `test_corrupt_media_error_is_one_line_without_storage_path` ([`tests/test_files.py`](https://github.com/learningequality/ricecooker/blob/main/tests/test_files.py)) does.


Session-long file cache
-----------------------
`ricecooker.utils.caching.FILECACHE` (`./.pytest_filecache`) lives for the whole test session, keyed by the URL or path a stage is given; a stored file's path is a content-hash filename. A caller's `skip_cache` does not reach nested pipeline runs:
- `IMSCPConversionHandler._leaf_from_pipeline`
- `ArchiveProcessor._run_pipeline` (`ricecooker/utils/archive_assets.py`)
- the QTI image run in `ricecooker/utils/qti/exercises.py`

So tests sharing a URL or identical bytes see each other's results.

Instead:
- Use URLs unique across the test suite.
- When a test must see its own run, patch `caching.FILECACHE` with a `FileCache` under a temporary directory, as `_decompose_package` (`tests/pipeline/test_convert.py`) and `test_duration_skipped_without_media_tool_is_redetected_with_it` (`tests/pipeline/test_extract_metadata.py`) do.
- `ricecooker.classes.files` binds its own `FILECACHE`; patch that too for exercise graphie files.


No pipeline, strict by default
------------------------------
Until a chef runs, `config.FILE_PIPELINE` is `None`: `ContentNode(uri=…)` raises `AttributeError: 'NoneType' object has no attribute 'should_handle'` from `validate()`, while `DownloadFile.process_file` silently uses the module-level `fallback_pipeline`.

`config.STRICT` defaults to true, so `ChannelManager` raises on the first invalid node.

Instead:
- `monkeypatch.setattr(config, "FILE_PIPELINE", FilePipeline())`, as the `fresh_pipeline` fixture (`tests/test_files.py`) does; a single node can take `ContentNode(pipeline=…)` instead.
- `monkeypatch.setattr(config, "STRICT", False)` when the run must continue past a failed node, as `tests/test_videos.py` and `tests/test_chef_integration.py` do.
- `ricecooker.utils.html` binds its own `STRICT`; patch that too for its `download_file`.


`CustomNavigationNode` is a TOPIC-kind `ContentNode`
----------------------------------------------------
Any `kind == content_kinds.TOPIC` check on a node catches it: in `ContentNode`, `TreeNode.process_metadata_subtree`, and `Node`'s tree walks `get_topic_count` and `get_non_topic_descendants`.

Instead: tell a node expanded into a folder apart with `type(self).kind is None and self.kind == content_kinds.TOPIC`, as `ContentNode._validate` does.


Docs: pipe tables and same-directory links
------------------------------------------
`.md` pages go through recommonmark, which renders a pipe table as paragraph text.

From a page in a subdirectory, `[text](page.md)` resolves in the HTML site but is dead in the PDF and the downloadable HTML that Read the Docs also builds.

Instead:
- Use bullet lists, or an `.rst` page for a real table.
- Climb to `docs/` with one `../` per directory level, then give the path from there: `docs/tutorial/explanations.md` links `../concepts/introduction.md`, and `a/b/x.md` would link `../../a/b/y.md`, not `../b/y.md`.
