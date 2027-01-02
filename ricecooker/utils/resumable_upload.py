"""Client for the GCS resumable upload protocol used by Kolibri Studio.

Uploads a file to an already-initiated resumable upload session in sequential
chunks. Studio bakes integrity metadata (md5, content-type) into the session
at creation time, so chunk PUTs carry no `Content-Type`, `x-goog-hash`, or
auth headers of their own.
"""

import re
import time

from requests.exceptions import HTTPError
from requests.exceptions import RequestException

CHUNK_SIZE = 8 * 1024 * 1024

MAX_RESUME_ATTEMPTS = 5

BACKOFF_SECONDS = 1

# GCS lists these as retryable for resumable uploads.
RETRYABLE_STATUSES = {408, 429, 500, 502, 503, 504}

TIMEOUT = (30, 120)

_RANGE_RE = re.compile(r"bytes=\d+-(\d+)")


def _next_offset(response):
    # GCS omits Range from a 308 when it has persisted no bytes.
    match = _RANGE_RE.match(response.headers.get("Range", ""))
    return int(match.group(1)) + 1 if match else 0


def _put(session, session_uri, data, content_range):
    return session.put(
        session_uri,
        data=data,
        headers={"Content-Range": content_range},
        allow_redirects=False,
        timeout=TIMEOUT,
    )


def _unexpected_status(response, action, session_uri):
    return HTTPError(
        f"Unexpected status {response.status_code} {action} {session_uri}: {response.text}",
        response=response,
    )


def _finalize_empty(session, session_uri):
    response = _put(session, session_uri, b"", "bytes */0")
    if response.status_code not in (200, 201):
        raise _unexpected_status(response, "uploading", session_uri)


def _send(session, session_uri, file_obj, start, total_size, chunk_size, resync):
    if resync:
        return _put(session, session_uri, b"", f"bytes */{total_size}")
    file_obj.seek(start)
    chunk = file_obj.read(chunk_size)
    end = start + len(chunk) - 1
    return _put(session, session_uri, chunk, f"bytes {start}-{end}/{total_size}")


def _retryable_error(response, start, session_uri):
    if response.status_code == 308:
        return HTTPError(
            f"No bytes persisted from offset {start} uploading {session_uri}",
            response=response,
        )
    if response.status_code in RETRYABLE_STATUSES:
        return _unexpected_status(response, "uploading", session_uri)
    raise _unexpected_status(response, "uploading", session_uri)


def resumable_upload(session, session_uri, file_obj, total_size, chunk_size=CHUNK_SIZE):
    """Upload `file_obj` to `session_uri` via sequential chunked PUTs.

    After a transport failure, a retryable status or a 308 that persisted
    nothing, backs off, asks GCS for its persisted offset and resumes from
    there, up to `MAX_RESUME_ATTEMPTS` consecutive failures.

    :param session: object exposing a `requests`-compatible `.put()`.
    :param session_uri: GCS resumable session URI to PUT chunks to.
    :param file_obj: seekable binary stream to read chunks from.
    :param total_size: total size of the file in bytes.
    :param chunk_size: max bytes to send per PUT.
    :raises requests.exceptions.RequestException: on a non-retryable status,
        or after `MAX_RESUME_ATTEMPTS` consecutive failures.
    """
    if total_size == 0:
        _finalize_empty(session, session_uri)
        return

    start = 0
    failures = 0
    resync = False
    while start < total_size:
        try:
            response = _send(
                session, session_uri, file_obj, start, total_size, chunk_size, resync
            )
        except RequestException as e:
            error = e
        else:
            if response.status_code in (200, 201):
                return
            if response.status_code == 308:
                offset = _next_offset(response)
                if offset > start:
                    failures = 0
                if resync or offset > start:
                    start = offset
                    resync = False
                    continue
            error = _retryable_error(response, start, session_uri)

        failures += 1
        if failures > MAX_RESUME_ATTEMPTS:
            raise error
        time.sleep(BACKOFF_SECONDS * 2 ** (failures - 1))
        resync = True
