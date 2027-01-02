import os
import signal
import subprocess
from urllib.parse import unquote

from requests.exceptions import HTTPError
from requests.exceptions import RequestException
from urllib3.exceptions import MaxRetryError


def failure_reason(error, source=""):
    """
    Args:
        source: the path or URL the log site names, kept out of the reason
    Returns: one line, with no command line or tool output
    """
    if isinstance(error, subprocess.TimeoutExpired):
        return f"{_tool(error)} timed out after {error.timeout}s"
    if isinstance(error, subprocess.CalledProcessError):
        return _exit_reason(error)
    if isinstance(error, HTTPError) and error.response is not None:
        response = error.response
        return f"HTTP {response.status_code} {response.reason or ''}".rstrip()
    if isinstance(error, RequestException):
        cause = error.args[0] if error.args else None
        if isinstance(cause, MaxRetryError) and cause.reason:
            error = cause.reason
    elif isinstance(error, OSError) and error.strerror:
        # `filename` is the decoded path that was opened; a file:// URL is
        # percent-encoded.
        name = os.path.basename(str(error.filename or ""))
        source_name = os.path.basename(source)
        if name in ("", source_name, unquote(source_name)):
            return error.strerror
        return f"{name}: {error.strerror}"
    text = str(error)
    if source:
        text = text.replace(source, "the source")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return " ".join(lines) or type(error).__name__


def last_line(text):
    lines = text.strip().splitlines()
    return lines[-1] if lines else "unknown error"


def _tool(error):
    return os.path.basename(error.cmd[0])


def _exit_reason(error):
    if error.returncode >= 0:
        return f"{_tool(error)} exited with status {error.returncode}"
    try:
        signal_name = signal.Signals(-error.returncode).name
    except ValueError:
        signal_name = f"signal {-error.returncode}"
    return f"{_tool(error)} killed by {signal_name}"
