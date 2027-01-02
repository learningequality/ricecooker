# AGENTS.md

Guidance for AI coding agents working in this repository.

## Quick Start

```bash
uv sync --group dev                                                   # install (creates .venv and installs all dev dependencies)
uv run --group test --extra google_drive pytest                       # run all tests
uv run --group test --extra google_drive pytest tests/test_files.py   # run a single test file
uv run --group test --extra google_drive pytest -k 'test_something'   # filter by test name
uvx prek run --all-files                                              # lint (the ONLY way to run linting)
```

**System dependencies:** `ffmpeg`, `poppler-utils`, `pandoc` (document → KPUB conversion), and `tmux` (the remote tests in `tests/utils` skip without it).

## Critical Gotchas

- **Linting:** Always use `uvx prek run --all-files`. Never run ruff, black, flake8, or other tools directly.
- **Line length:** `ruff-format` wraps at 88 characters; lint (E501) allows up to 160.
- **New file types require exactly two changes:** (1) a conversion handler in `convert.py`, (2) a metadata extractor in `extract_metadata.py`. That's it. Do NOT touch `classes/files.py` or `classes/nodes.py` — the existing File/Node subclasses there are legacy backwards-compatibility APIs that are NOT needed for new file types. The pipeline infers kinds and presets automatically.
- **Test placement:** Pipeline tests go in `tests/pipeline/` — add to existing files like `test_convert.py` and `test_extract_metadata.py`. Do not create new test files.
- **Validation logic:** Each handler implements only the validation its spec requires. Do not copy validation from other handlers (e.g., do not add HTML body parsing or empty-body checks unless the spec explicitly requires them).
- **le_utils constants:** Always verify constants exist by running `python3 -c "from le_utils.constants import file_formats, format_presets; print(file_formats.CONSTANT_NAME); print(format_presets.CONSTANT_NAME)"`. Names are often non-obvious (e.g., `file_formats.HTML5_ARTICLE` for kpub, `format_presets.KPUB_ZIP` not `format_presets.KPUB`).
- **Test and docs traps:** read `docs/developer/pitfalls.md` before writing tests or docs pages.

## Pipeline Conventions

- **Bad input fails the file, not the run:** a handler turns every failure its library calls raise on bad input into a file failure: it lists the type in `HANDLED_EXCEPTIONS`, or catches it and raises `InvalidFileException`. That includes timeouts and non-`OSError` types such as `PIL.Image.DecompressionBombError` and yt-dlp's `DownloadError`. `FileHandler.execute` already turns a `subprocess.TimeoutExpired` raised in `handle_file` into one.
- **No `except Exception`:** anything else is a bug and propagates. Under `ricecooker/utils/pipeline/`, never catch `Exception` or `BaseException`, re-raising included, and never list either in `HANDLED_EXCEPTIONS`; ruff's `BLE001` lets through a catch that re-raises, logs via `logger.exception` or `exc_info`, or names `Exception` in a tuple; the rule still bans those. The yt-dlp catch-all in `transfer.py`'s `_video_errors` is the only exception; do not add another.
- **Subprocess timeouts:** every external subprocess call takes a `timeout=`. ffmpeg encodes go through `videos.run_ffmpeg`, whose stall watchdog bounds them.
- **Failure messages:** a file or node failure message is one line: the source (URL or original path) or node, then a reason, with no storage path, command line or raw stderr. Exceptions carry only the reason; the log site adds the source. `failures.failure_reason` gives the reason for a library exception.
- **Shared helpers:** use `config.FILE_PIPELINE` for every file, derive extension sets from the handlers' `EXTENSIONS` and `transfer.CONVERT_EXTENSIONS`, and decode text through `encodings.decode_text`.

## Project Overview

Ricecooker converts educational content into Kolibri content channels and uploads to Kolibri Studio. Chef scripts subclass `SushiChef`, build a node/file tree, and call `main()`.

## Key Architecture

- **`utils/pipeline/`**: File processing pipeline — transfer → convert → extract_metadata. Reference architecture for new code.
- **`classes/nodes.py`**: Node tree (`ChannelNode`, `TopicNode`, `ContentNode` subclasses) — legacy, do not add new subclasses
- **`classes/files.py`**: File classes (`DownloadFile` subclasses) — legacy, do not add new subclasses
- **`chefs.py`**: `SushiChef` base class
- **`le_utils`**: External package providing content model constants (`file_formats`, `format_presets`, `content_kinds`, `licenses`)
