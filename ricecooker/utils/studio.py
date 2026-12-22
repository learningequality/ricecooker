from itertools import chain
from itertools import islice

from le_utils.constants import content_kinds
from requests.exceptions import RequestException

from .. import config
from .processing_run import run_once

# Studio runs on gunicorn, whose default limit_request_line is 4094 bytes. A node
# and channel ID pair takes 70 of them.
NODES_PER_REQUEST = 50


def _get(url, **params):
    response = config.SESSION.get(url, params=params, timeout=(30, 60))
    response.raise_for_status()
    return response.json()


def _get_resources(node_and_channel_ids):
    nodes = _get(
        config.content_nodes_url(),
        _node_id_channel_id___in=",".join(chain.from_iterable(node_and_channel_ids)),
    )
    return [node for node in nodes if node["kind"] != content_kinds.TOPIC]


def _find_by_content_id(content_id, channel_id):
    # Studio indexes a channel for search when it is published.
    matches = _get(
        config.search_nodes_url(),
        keywords=content_id,
        channel_id__in=channel_id,
        page_size=NODES_PER_REQUEST,
    )["results"]
    ids = [
        (match["node_id"], channel_id)
        for match in matches
        if match["content_id"] == content_id
    ]
    resources = _get_resources(ids) if ids else []
    return resources[0] if resources else None


def _failure_reason(error):
    if error.response is None:
        return type(error).__name__
    return f"{error.response.status_code} {error.response.reason}"


class StudioThumbnailLookup:
    """Finds sources in the order of Studio's ``handle_remote_node``, which copies them:
    by node ID, then by content ID, never a topic.
    """

    def __init__(self, nodes):
        self._unfetched = iter(
            dict.fromkeys(
                (node.source_node_id, node.source_channel_id)
                for node in nodes
                if node.source_node_id
            )
        )
        self._found = {}
        self._failed = False

    def get_filename(self, node):
        if self._failed:
            return None
        if "Authorization" not in config.SESSION.headers:
            run_once("studio-thumbnails-need-login", self._warn_logged_out)
            return None
        try:
            source = self._find_by_node_id(node)
            if source is None and node.source_content_id:
                ids = (node.source_content_id, node.source_channel_id)
                source = run_once(
                    ("studio-content-id", *ids), lambda: _find_by_content_id(*ids)
                )
        except RequestException as e:
            self._failed = True
            config.LOGGER.warning(
                f"{node}: could not look up thumbnails on Studio to tile: {_failure_reason(e)}"
            )
            return None
        if not source or not source["thumbnail_checksum"]:
            return None
        return f"{source['thumbnail_checksum']}.{source['thumbnail_extension']}"

    def _find_by_node_id(self, node):
        ids = (node.source_node_id, node.source_channel_id)
        while node.source_node_id and ids not in self._found:
            batch = list(islice(self._unfetched, NODES_PER_REQUEST))
            self._found.update(dict.fromkeys(batch))
            for source in _get_resources(batch):
                self._found[source["node_id"], source["channel_id"]] = source
        return self._found.get(ids)

    @staticmethod
    def _warn_logged_out():
        config.LOGGER.warning(
            "Not logged in to Studio: topic thumbnails leave out StudioContentNodes"
        )
