"""
Settings and global config values for ricecooker.
"""

import atexit
import logging.config
import os
import shutil
import socket
import sys
import tempfile

import requests
from requests.adapters import HTTPAdapter
from requests_file import FileAdapter
from urllib3.util.retry import Retry

from .exceptions import FileNotFoundException
from .utils.request_utils import DomainAuthSession
from .utils.request_utils import ReconnectingAdapter

UPDATE = False
VIDEO_HEIGHT = None
THUMBNAILS = False
PUBLISH = False
SUSHI_BAR_CLIENT = None
FILE_PIPELINE = None
STAGE = False

# When this is set to true, any failure will raise an error and stop the chef.
# This will likely be set to true in a future version of ricecooker, once
# we can ensure all ricecooker internal functions handle non-fatal errors
# properly.
STRICT = os.getenv("STRICT", "True") == "True"

# Sometimes chef runs will get stuck indefinitely waiting on data from SSL conn,
# so we add a timeout value as suggested in https://stackoverflow.com/a/30771995
socket.setdefaulttimeout(20)


# Logging is configured globally by calling setup_logging() in the chef's `main`
# Use this as `from ricecooker.config import LOGGER` in your suchichef.py code,
# or use the stanard `logging.getLogger(__name__)` to get a namespaced logger.
LOGGER = logging.getLogger()


# Keep error log when setup_logging is called
_ERROR_LOG = None
_MAIN_LOG = None


def setup_logging(level=logging.INFO, main_log=None, error_log=None, add_loggers=None):
    """
    Set up logging, useful to call from your sushi chef main script

    :param level: Minimum default level for all loggers and handlers
    :param main_log: Main log (typically added in chefs.SushiChef)
    :param error_log: Name of file to log (append) errors in
    :param add_loggers: An iterable of other loggers to configure (['scrapy'])
    """
    global _ERROR_LOG, _MAIN_LOG

    # On Windows the default stdout/stderr codec is the locale codepage
    # (cp1252), which raises UnicodeEncodeError on non-ASCII log messages
    # such as Arabic node titles. Force UTF-8 where the stream supports it.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except (ValueError, OSError):
                pass

    if not error_log:
        error_log = _ERROR_LOG
    else:
        _ERROR_LOG = error_log

    if not main_log:
        main_log = _MAIN_LOG
    else:
        _MAIN_LOG = main_log

    # logging dictconfig for handlers
    handlers = {
        "console": {
            "level": level,
            "class": "logging.StreamHandler",
            "formatter": "colored",
        }
    }
    logger_handlers = ["console"]
    if main_log:
        logger_handlers.append("file")
        handlers["file"] = {
            "level": level,
            "class": "logging.FileHandler",
            "filename": main_log,
            "formatter": "simple_date",
            "encoding": "utf-8",
        }
    if error_log:
        logger_handlers.append("error")
        handlers["error"] = {
            "level": logging.WARNING,
            "class": "logging.FileHandler",
            "filename": error_log,
            "formatter": "simple_date",
            "encoding": "utf-8",
        }

    # The default configuration of a logger (used in below config)
    default_logger_config = {
        "handlers": logger_handlers,
        "propagate": False,
        "level": level,
    }

    config = {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "colored": {
                "()": "colorlog.ColoredFormatter",
                "format": "%(log_color)s%(levelname)-8s%(reset)s %(blue)s%(message)s",
            },
            "simple_date": {
                "format": "%(levelname)-8s %(asctime)s %(name)s - %(message)s",
                "datefmt": "%Y-%m-%d %H:%M:%S",
            },
        },
        "handlers": handlers,
        "loggers": {
            "": {"handlers": logger_handlers, "level": level},
            "ricecooker": default_logger_config,
        },
    }

    for logger in add_loggers or ():
        config["loggers"][logger] = default_logger_config

    logging.config.dictConfig(config)

    # Silence noisy libraries loggers
    logging.getLogger("requests").setLevel(logging.WARNING)
    logging.getLogger("cachecontrol.controller").setLevel(logging.WARNING)
    logging.getLogger("requests.packages").setLevel(logging.WARNING)
    logging.getLogger("urllib3.util.retry").setLevel(logging.WARNING)
    logging.getLogger("urllib3.connection").setLevel(logging.CRITICAL)
    logging.getLogger("urllib3.connectionpool").setLevel(logging.WARNING)
    logging.getLogger("PIL.PngImagePlugin").setLevel(logging.WARNING)


# Setup default logging. This is required so we have a basic logging setup until
# prope user-confgured logging is configured in `SushiChef.config_logger`.
setup_logging()


# Domain for uploading to production Studio server
DEFAULT_DOMAIN = "https://api.studio.learningequality.org"
DOMAIN_ENV = os.getenv("STUDIO_URL", None)
if DOMAIN_ENV is None:  # check old ENV varable for backward compatibility
    DOMAIN_ENV = os.getenv("CONTENTWORKSHOP_URL", None)
DOMAIN = DOMAIN_ENV if DOMAIN_ENV else DEFAULT_DOMAIN
if DOMAIN.endswith("/"):
    DOMAIN = DOMAIN.rstrip("/")

try:
    TASK_THREADS = int(os.environ.get("TASK_THREADS"))
except (ValueError, TypeError):
    TASK_THREADS = 5

CURRENT_CWD = os.getcwd()

# URL for authenticating user on Kolibri Studio
AUTHENTICATION_URL = "{domain}/api/internal/authenticate_user_internal"

# URL for checking compatible version on Kolibri Studio
VERSION_CHECK_URL = "{domain}/api/internal/check_version"

# URL for getting an upload URL from the server
GET_UPLOAD_URL = "{domain}/api/file/upload_url"

# URL for getting a file from the server
FILE_STORAGE_URL = "{domain}/content/storage/{f}/{s}/{filename}"

# URL for creating channel on server
CREATE_CHANNEL_URL = "{domain}/api/internal/create_channel"

# URL for adding nodes to channel
ADD_NODES_URL = "{domain}/api/internal/add_nodes"

CONTENT_NODES_URL = "{domain}/api/contentnode"

SEARCH_NODES_URL = "{domain}/api/search/search"

# URL for making final changes to channel
FINISH_CHANNEL_URL = "{domain}/api/internal/finish_channel"

# URL to return after channel is created
OPEN_CHANNEL_URL = "{domain}/channels/{channel_id}/{access}"

# URL for publishing channel
PUBLISH_CHANNEL_URL = "{domain}/api/internal/publish_channel"

# Folder to store downloaded files
STORAGE_DIRECTORY = os.getenv(
    "RICECOOKER_STORAGE", os.path.join(CURRENT_CWD, "storage")
)

# Session for communicating to Kolibri Studio
SESSION = requests.Session()
# Studio's front end silently drops connections idle for about 5-10 minutes (#883).
SESSION.mount("http://", ReconnectingAdapter())
SESSION.mount("https://", ReconnectingAdapter())

UPLOAD_SESSION = requests.Session()

# Cache for filenames
FILECACHE_DIRECTORY = os.getenv(
    "RICECOOKER_FILECACHE", os.path.join(CURRENT_CWD, ".ricecookerfilecache")
)

FAILED_FILES = []

DOWNLOAD_SESSION = DomainAuthSession()
DOWNLOAD_SESSION.mount("file://", FileAdapter())

# Environment variable indicating we should use a proxy for yt_dlp downloads
USEPROXY = False
USEPROXY = (
    True
    if os.getenv("USEPROXY") is not None or os.getenv("PROXY_LIST") is not None
    else False
)

GOOGLE_SERVICE_ACCOUNT_CREDENTIALS_PATH = os.getenv(
    "GOOGLE_SERVICE_ACCOUNT_CREDENTIALS_PATH", None
)

if GOOGLE_SERVICE_ACCOUNT_CREDENTIALS_PATH:
    TASK_THREADS = 1  # If using service account, only one thread is allowed - random errors happen otherwise.

# CSV headers
CSV_HEADERS = [
    "Source ID",
    "Topic Structure",
    "Old Title",
    "New Title",
    "Old Description",
    "New Description",
    "Old Tags",
    "New Tags",
    "Last Modified",
]

# Automatic temporary direcotry cleanup
chef_temp_dir = os.path.join(CURRENT_CWD, ".ricecooker-temp")


@atexit.register
def delete_temp_dir():
    if os.path.exists(chef_temp_dir):
        LOGGER.debug("Deleting chef temp files at {}".format(chef_temp_dir))
        shutil.rmtree(chef_temp_dir)


# While in most cases a chef run will clean up after itself, make sure that if it didn't,
# temp files from the old run are deleted so that they do not accumulate.
delete_temp_dir()

# If tempdir is set already, that means the user has explicitly chosen a location for temp storage
if not tempfile.tempdir:
    os.makedirs(chef_temp_dir)
    LOGGER.debug("Setting chef temp dir to {}".format(chef_temp_dir))
    # Store all chef temp files in one dir to avoid issues with temp or even primary storage filling up
    # because of failure by the chef to clean up temp files manually.
    tempfile.tempdir = chef_temp_dir


try:
    import sentry_sdk

    sentry_dsn = os.environ.get("SENTRY_DSN")
    if sentry_dsn:
        sentry_sdk.init()
except ImportError:
    pass

# Slack webhook URL for channel upload notifications
SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL", None)
if SLACK_WEBHOOK_URL and not SLACK_WEBHOOK_URL.startswith(
    "https://hooks.slack.com/services/"
):
    LOGGER.warning(
        "Invalid Slack webhook URL provided. Notifications will be disabled."
    )
    SLACK_WEBHOOK_URL = None


# Record data about past chef runs in chefdata/ dir
DATA_DIR = "chefdata"
DATA_FILENAME = "chef_data.json"
DATA_PATH = os.path.join(DATA_DIR, DATA_FILENAME)
CHEF_DATA_DEFAULT = {
    "current_run": None,
    "runs": [],
    "tree_archives": {"previous": None, "current": None},
}
TREES_DATA_DIR = os.path.join(DATA_DIR, "trees")


# Character limits based on Kolibri models
TRUNCATE_MSG = (
    "\t\t{kind} {id}: {field} {value} is too long - max {max} characters (truncating)"
)

MAX_TITLE_LENGTH = 200
MAX_SOURCE_ID_LENGTH = 200
MAX_DESCRIPTION_LENGTH = 400
MAX_TAGLINE_LENGTH = 150
MAX_AUTHOR_LENGTH = 200
MAX_AGGREGATOR_LENGTH = 200
MAX_PROVIDER_LENGTH = 200
MAX_SOURCE_URL_LENGTH = 400
MAX_ORIGINAL_FILENAME_LENGTH = 255
MAX_LICENSE_DESCRIPTION_LENGTH = 400
MAX_COPYRIGHT_HOLDER_LENGTH = 200
MAX_TAG_LENGTH = 30

MAX_CHAR_LIMITS = {
    "title": {"kind": "Node", "field": "title", "max": MAX_TITLE_LENGTH},
    "source_id": {"kind": "Node", "field": "source_id", "max": MAX_SOURCE_ID_LENGTH},
    "description": {
        "kind": "Node",
        "field": "description",
        "max": MAX_DESCRIPTION_LENGTH,
    },
    "tagline": {"kind": "Channel", "field": "tagline", "max": MAX_TAGLINE_LENGTH},
    "author": {"kind": "Node", "field": "author", "max": MAX_AUTHOR_LENGTH},
    "question_source_url": {
        "kind": "Question",
        "field": "source url",
        "max": MAX_SOURCE_URL_LENGTH,
    },
    "original_filename": {
        "kind": "File",
        "field": "original filename",
        "max": MAX_ORIGINAL_FILENAME_LENGTH,
    },
    "file_source_url": {
        "kind": "File",
        "field": "source url",
        "max": MAX_SOURCE_URL_LENGTH,
    },
    "license_description": {
        "kind": "License",
        "field": "license description",
        "max": MAX_LICENSE_DESCRIPTION_LENGTH,
    },
    "copyright_holder": {
        "kind": "License",
        "field": "copyright holder",
        "max": MAX_COPYRIGHT_HOLDER_LENGTH,
    },
    "provider": {"kind": "Provider", "field": "provider", "max": MAX_PROVIDER_LENGTH},
    "aggregator": {
        "kind": "Aggregator",
        "field": "aggregator",
        "max": MAX_AGGREGATOR_LENGTH,
    },
}


def print_truncate(field, id, value, kind=None):
    limit = MAX_CHAR_LIMITS.get(field)
    LOGGER.warning(
        TRUNCATE_MSG.format(
            kind=kind or limit["kind"],
            id=id,
            field=limit["field"],
            value=value,
            max=limit["max"],
        )
    )


def get_storage_path(filename):
    """get_storage_path: returns path to storage directory for downloading content
    Args: filename (str): Name of file to store
    Returns: string path to file
    """
    directory = os.path.abspath(
        os.path.join(STORAGE_DIRECTORY, filename[0], filename[1])
    )
    # Make storage directory for downloaded files if it doesn't already exist
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, filename)


def get_existing_storage_path(filename):
    """Like get_storage_path, but verify the file is actually present.

    Raises FileNotFoundException when the .ricecookerfilecache references a
    file that is no longer in storage/, so callers report the mismatch
    descriptively instead of crashing with a bare FileNotFoundError.
    """
    path = get_storage_path(filename)
    if not os.path.isfile(path):
        raise FileNotFoundException(
            f"Storage file missing: {path}. The .ricecookerfilecache references a file that is not present "
            f"in storage/. Re-run the chef to re-download it (missing files are re-fetched automatically), "
            f"or delete .ricecookerfilecache to force a full re-scan."
        )
    return path


def authentication_url():
    """authentication_url: returns url to login to Kolibri Studio
    Args: None
    Returns: string url to authenticate_user_internal endpoint
    """
    return AUTHENTICATION_URL.format(domain=DOMAIN)


def check_version_url():
    """check_version_url: returns url to check ricecooker version
    Args: None
    Returns: string url to check version endpoint
    """
    return VERSION_CHECK_URL.format(domain=DOMAIN)


def get_upload_url():
    """file_upload_url: returns url to upload files
    Args: None
    Returns: string url to file_upload endpoint
    """
    return GET_UPLOAD_URL.format(domain=DOMAIN)


def get_storage_url(filename):
    """get_storage_url: returns the URL for a given file on the storage service
    Args: filename (str): Name of file
    Returns: string URL for file
    """
    return "{}{}/{}/{}".format(get_storage_prefix(), filename[0], filename[1], filename)


def get_storage_prefix():
    prefix = FILE_STORAGE_URL.split("{f}", 1)[0].format(domain=DOMAIN)
    if DOMAIN == DEFAULT_DOMAIN:
        # If we are targeting the default domain, don't make content storage requests
        # to api.studio because it will skip cloudflare.
        prefix = prefix.replace("api.", "")
    return prefix


def set_download_attempts(attempts):
    retry = Retry(
        total=attempts,
        connect=0,
        other=0,
        backoff_factor=1,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        raise_on_status=False,
    )
    DOWNLOAD_SESSION.mount("http://", HTTPAdapter(max_retries=retry))
    DOWNLOAD_SESSION.mount("https://", HTTPAdapter(max_retries=retry))
    storage_retry = retry.new(connect=None, allowed_methods=frozenset(["GET", "HEAD"]))
    DOWNLOAD_SESSION.mount(get_storage_prefix(), HTTPAdapter(max_retries=storage_retry))


set_download_attempts(3)


def create_channel_url():
    """create_channel_url: returns url to create channel
    Args: None
    Returns: string url to create_channel endpoint
    """
    return CREATE_CHANNEL_URL.format(domain=DOMAIN)


def add_nodes_url():
    """add_nodes_url: returns url to add nodes to channel
    Args: None
    Returns: string url to add_nodes endpoint
    """
    return ADD_NODES_URL.format(domain=DOMAIN)


def content_nodes_url():
    return CONTENT_NODES_URL.format(domain=DOMAIN)


def search_nodes_url():
    return SEARCH_NODES_URL.format(domain=DOMAIN)


def finish_channel_url():
    """finish_channel_url: returns url to finish uploading a channel
    Args: None
    Returns: string url to finish_channel endpoint
    """
    return FINISH_CHANNEL_URL.format(domain=DOMAIN)


def open_channel_url(channel, staging=False):
    """open_channel_url: returns url to uploaded channel
    Args:
        channel (str): channel id of uploaded channel
    Returns: string url to open channel
    """
    frontend_domain = DOMAIN.replace(
        "api.", ""
    )  # Don't send them to the API domain for preview / review.
    return OPEN_CHANNEL_URL.format(
        domain=frontend_domain,
        channel_id=channel,
        access="staging" if staging or STAGE else "edit",
    )


def publish_channel_url():
    """open_channel_url: returns url to publish channel
    Args: None
    Returns: string url to publish channel
    """
    return PUBLISH_CHANNEL_URL.format(domain=DOMAIN)
