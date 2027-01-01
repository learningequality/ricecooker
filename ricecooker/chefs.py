import argparse
import csv
import json
import logging
import os
import re
import shutil
import sys
from datetime import datetime
from warnings import warn

from ricecooker.utils.pipeline import FilePipeline
from ricecooker.utils.pipeline.exceptions import ExpectedFileException
from ricecooker.utils.pipeline.exceptions import InvalidFileException
from ricecooker.utils.request_utils import DomainSpecificAuth

from . import config
from .classes import files
from .classes import nodes
from .commands import check_removed_options
from .commands import RESUME_REMOVED
from .commands import uploadchannel_wrapper
from .exceptions import InvalidNodeException
from .exceptions import InvalidUsageException
from .exceptions import raise_for_invalid_channel
from .utils.jsontrees import build_tree_from_json
from .utils.jsontrees import get_channel_node_from_json
from .utils.jsontrees import read_tree_from_json
from .utils.linecook import build_ricecooker_json_tree
from .utils.linecook import FolderExistsAction
from .utils.metadata_provider import CsvMetadataProvider
from .utils.metadata_provider import DEFAULT_CHANNEL_INFO_FILENAME
from .utils.metadata_provider import DEFAULT_CONTENT_INFO_FILENAME
from .utils.metadata_provider import DEFAULT_EXERCISE_QUESTIONS_INFO_FILENAME
from .utils.metadata_provider import DEFAULT_EXERCISES_INFO_FILENAME
from .utils.remote.cli import run_remote_command
from .utils.remote.driver import chef_argv
from .utils.remote.driver import client_flag
from .utils.remote.driver import env_name
from .utils.remote.driver import env_pair
from .utils.remote.driver import forwarded_env
from .utils.remote.driver import run_remotely
from .utils.tokens import get_content_curation_token
from .utils.youtube import YouTubePlaylistUtils
from .utils.youtube import YouTubeVideoUtils

# SUSHI CHEF BASE CLASS
################################################################################


class SushiChef(object):
    """
    This is the base class that all content integration scripts should subclass.
    Sushi chef scripts call the `main` method as the entry point, which in turn
    calls the `run` method to do the work (see `uploadchannel` in `commands.py`).
    """

    CHEF_RUN_DATA = config.CHEF_DATA_DEFAULT  # loaded from chefdata/chef_data.json
    TREES_DATA_DIR = config.TREES_DATA_DIR  # tree archives and JsonTreeChef inputs
    DOMAIN_AUTH_HEADERS = {}  # dict of {domain: {header: env var name}} for requests auth

    channel_node_class = nodes.ChannelNode

    file_pipeline = None
    auth = None

    def __init__(self, *args, **kwargs):
        """
        The SushiChef initialization concerns maintly parsing command line args.
        Overrride this method in your sushi chef class to add custom arguments.
        """

        # persistent settings for the chef, we check if it exists first in order to
        # support assignment as a class-level variable.
        if not hasattr(self, "SETTINGS"):
            self.SETTINGS = {}
        else:
            if "generate-missing-thumbnails" in self.SETTINGS:
                warning_text = "thumbnails setting is deprecated and will be replaced by thumbnails in version 0.8 please update"
                config.LOGGER.warn(warning_text)
                warn(warning_text, DeprecationWarning)
                self.SETTINGS["thumbnails"] = self.SETTINGS[
                    "generate-missing-thumbnails"
                ]

            if "compress-videos" in self.SETTINGS:
                warning_text = "compress-videos setting is deprecated and will be replaced by compress in version 0.8 please update"
                config.LOGGER.warn(warning_text)
                warn(warning_text, DeprecationWarning)
                self.SETTINGS["compress"] = self.SETTINGS["compress-videos"]

        # these will be assigned to later by the argparse handling.
        self.args = None
        self.options = None

        # ARGPARSE SETUP
        # We don't want to add argparse help if subclass has an __init__ method
        subclasses = self.__class__.__mro__[:-2]  # all subclasses after this
        if any(["__init__" in c.__dict__.keys() for c in subclasses]):
            add_parser_help = False  # assume subclass' __init__ will add help
        else:
            add_parser_help = True
        parser = argparse.ArgumentParser(
            description="Chef script for uploading content to Kolibri Studio.",
            add_help=add_parser_help,
        )
        self.arg_parser = parser  # save as class attr. for subclasses to extend
        # ARGS
        parser.add_argument(
            "command",
            nargs="?",
            default="uploadchannel",
            help='Desired action: dryrun, uploadchannel (default), or remote (first argument; see "remote -h").',
        )
        parser.add_argument(
            "--token",
            default="#",
            help="Studio API Access Token (specify wither the token value or the path of a file that contains the token).",
        )
        parser.add_argument(
            "-u",
            "--update",
            action="store_true",
            help="Force file re-download (skip .ricecookerfilecache/).",
        )
        parser.add_argument(
            "--debug", action="store_true", help="Print extra debugging infomation."
        )
        parser.add_argument(
            "-v",
            "--verbose",
            action="store_true",
            default=True,
            help="Verbose mode (default).",
        )
        parser.add_argument(
            "--warn", action="store_true", help="Print errors and warnings."
        )
        parser.add_argument("--quiet", action="store_true", help="Print only errors.")
        parser.add_argument(
            "--compress",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Compress video and audio with ffmpeg (default when ffmpeg and ffprobe are installed).",
        )
        parser.add_argument(
            "--thumbnails",
            action="store_true",
            help="Automatically generate thumbnails for content nodes.",
        )
        parser.add_argument(
            "--download-attempts",
            type=int,
            default=3,
            help="Maximum number of times to retry downloading files.",
        )
        parser.add_argument(
            "--prompt",
            action="store_true",
            help="Prompt user to open the channel after the chef run.",
        )
        parser.add_argument(
            "--deploy",
            dest="stage",
            action="store_false",
            help="Immediately deploy changes to channel's main tree. This operation will overwrite the previous channel content. Use only during development.",
        )
        parser.add_argument(
            "--publish",
            action="store_true",
            help="Publish newly uploaded version of the channel.",
        )
        parser.add_argument(
            "--sample",
            type=int,
            metavar="SIZE",
            help="Upload a sample of SIZE nodes from the channel.",
        )
        parser.add_argument(
            "--reset",
            dest="reset_deprecated",
            action="store_true",
            help="(deprecated) Restarting the chef run is the default.",
        )
        parser.add_argument(
            "--stage",
            dest="stage_deprecated",
            action="store_true",
            help=(
                "(deprecated) Stage updated content for review."
                " Uploading a staging tree is now the default behavior. Use --deploy to upload to the main tree."
            ),
        )
        parser.add_argument(
            "--remote",
            nargs="?",
            const="",
            metavar="NAME",
            help=(
                "Run on a remote box; NAME picks a profile in"
                " ~/.config/ricecooker/remote.toml (default: its `default`)."
            ),
        )
        parser.add_argument(
            "--env",
            action="append",
            default=[],
            type=env_pair,
            metavar="KEY=VALUE",
            help="With --remote: set KEY in the chef's environment on the box (repeatable).",
        )
        parser.add_argument(
            "--env-pass",
            action="append",
            default=[],
            type=env_name,
            metavar="KEY",
            help="With --remote: forward KEY from this environment (repeatable).",
        )
        parser.add_argument(
            "--detach",
            action="store_true",
            help="With --remote: start the run, or find it running, and exit without attaching.",
        )

        # [OPTIONS] --- extra key=value options are supported, but do not appear in help

        self.load_chef_data()

    def get_setting(self, setting, default=None):
        """
        Gets a setting set on the chef via its SETTINGS dictionary.

        It is recommended to use this method rather than checking SETTINGS directly,
        as it allows for a default when not set, and allows for command line overrides
        for some settings.

        :param setting: String key of the setting to check
        :param default: Value to return if the key is not found.
        :return: Setting value if set, or default if not set.
        """

        override = None
        if setting == "thumbnails":
            override = self.args and self.args["thumbnails"]

        if setting == "compress" and self.args and self.args["compress"] is not None:
            return self.args["compress"]

        if setting in self.SETTINGS:
            return override or self.SETTINGS[setting]

        return override or default

    def parse_args_and_options(self):
        """
        Parses all known command line args and also additional key=value options.
        NOTE: this should be the only place cli args are parsed in order to have
        a single consistent interface for all chef scripts.

        Args: None, but implicitly depends on `self.arg_parser` and `sys.argv`
        Returns:
          tuple (`args`, `options`)
            args (dict): chef command line arguments
            options (dict): extra key=value options given on command line
        """
        # --remote=NAME only, so a bare --remote cannot swallow the command.
        argv = [a + "=" if client_flag(a) == "--remote" else a for a in sys.argv[1:]]
        # Not registered as flags: argparse would then reject --res/--st as ambiguous.
        removed = {"--resume", "--step"} - self.arg_parser._option_string_actions.keys()
        if any(a.split("=", 1)[0] in removed for a in argv):
            raise InvalidUsageException(RESUME_REMOVED)
        args_namespace, options_list = self.arg_parser.parse_known_args(argv)
        args = args_namespace.__dict__

        # Handle case when command is not specified but key=value options are
        allcommands = [
            "uploadchannel",  # Whole pipeline: pre_run > run > [deploy,publish]
            "dryrun",  # Do pre_run and run but do not upload to Studio
        ]
        command_arg = args["command"]
        if command_arg not in allcommands and "=" in command_arg:
            # a key=value options pair was incorrectly recognized as the command
            args["command"] = "uploadchannel"
            options_list.append(command_arg)  # put command_arg where it belongs
        # main() dispatches only a leading remote; anything else here would upload.
        if args["command"] == "remote":
            raise InvalidUsageException("remote must be the first argument.")
        # Parse additional keyword arguments from `options_list`
        options = {}
        for preoption in options_list:
            try:
                option_key, option_value = preoption.split("=", 1)
                options.update({option_key.strip(): option_value.strip()})
            except ValueError:
                msg = "Invalid option '{0}': use [key]=[value] format (no whitespace)".format(
                    preoption
                )
                raise InvalidUsageException(msg)
        self._check_usage(args, options)

        self._resolve_token(args)

        self.args = args
        self.options = options

        return args, options

    def _check_usage(self, args, options):
        check_removed_options(self, options)

        # Print CLI deprecation warnings info
        if args["stage_deprecated"]:
            config.LOGGER.warning(
                "DEPRECATION WARNING: --stage is now the default bevavior. The --stage flag has been deprecated and will be removed in ricecooker 1.0."
            )
        if args["reset_deprecated"]:
            config.LOGGER.warning(
                "DEPRECATION WARNING: --reset is now the default bevavior. The --reset flag has been deprecated and will be removed in ricecooker 1.0."
            )
        if args["publish"] and args["stage"]:
            raise InvalidUsageException(
                "The --publish argument must be used together with --deploy argument."
            )
        logging_args = [key for key in ["quiet", "warn", "debug"] if args[key]]
        if len(logging_args) > 1:
            raise InvalidUsageException(
                "Agruments --quiet, --warn, and --debug cannot be used together."
            )

        if args["remote"] is None and (
            args["env"] or args["env_pass"] or args["detach"]
        ):
            raise InvalidUsageException(
                "Arguments --env, --env-pass and --detach require --remote."
            )
        if args["detach"] and args["prompt"]:
            raise InvalidUsageException(
                "The --prompt argument cannot be used with --detach."
            )

    def _resolve_token(self, args):
        remote = args["remote"] is not None
        if remote or args["command"] == "uploadchannel":
            # Make sure token is provided. There are four ways to specify:
            #  1. --token=path to token-containing file
            #  2. --token=140fefe...1f3
            # when --token is not given on the command line, it default to # and
            #  3. we look for environment variable STUDIO_TOKEN
            #  4. else prompt user
            # If ALL of these fail, this call will raise and chef run will stop.
            # Under --remote, 4 is skipped: the box's own STUDIO_TOKEN applies.
            args["token"] = get_content_curation_token(
                args["token"], interactive=not remote
            )

    def config_logger(self, args, options):
        """
        Set up stream (stderr), local file logging (logs/yyyy-mm-dd__HHMM.log).
        This method is called as soon as we parse args so we can apply the
        user-preferred logging level settings.
        """
        # Set desired logging level based on command line arguments
        level = logging.INFO
        if args["debug"]:
            level = logging.DEBUG
        elif args["warn"]:
            level = logging.WARNING
        elif args["quiet"]:
            level = logging.ERROR

        # 2. File handler (logs/yyyy-mm-dd__HHMM.log)
        try:
            # FIXME: This code assumes we run chefs from the chef's root directory.
            # We probably want to have chefs set a root directory for files like this.
            if not os.path.exists("logs"):
                os.makedirs("logs")
            logfile_main = datetime.now().strftime("%Y-%m-%d__%H%M") + ".log"
            logfile_error = datetime.now().strftime("%Y-%m-%d__%H%M") + ".err.log"
            main_log = os.path.join("logs", logfile_main)
            error_log = os.path.join("logs", logfile_error)

            config.setup_logging(level=level, main_log=main_log, error_log=error_log)

        except Exception as e:
            config.LOGGER.warning("Unable to setup file logging due to %s" % e)

    def get_channel(self, **kwargs):
        """
        This method creates an empty `ChannelNode` object based on info from the
        chef class' `channel_info` attribute. A subclass can ovveride this method
        in cases where channel metadata is dynamic and depends on `kwargs`.
        Args:
            kwargs (dict): additional keyword arguments given to `uploadchannel`
        Returns: an empty `ChannelNode` that contains all the channel metadata
        """
        if hasattr(self, "channel_info"):
            # Make sure we're not using the template id values in `channel_info`
            template_domains = ["<yourdomain.org>"]
            using_template_domain = (
                self.channel_info["CHANNEL_SOURCE_DOMAIN"] in template_domains
            )
            if using_template_domain:
                config.LOGGER.error(
                    "Template source domain detected. Please change CHANNEL_SOURCE_DOMAIN before running this chef."
                )

            template_ids = ["<unique id for the channel>", "<yourid>"]
            using_template_source_id = (
                self.channel_info["CHANNEL_SOURCE_ID"] in template_ids
            )
            if using_template_source_id:
                config.LOGGER.error(
                    "Template channel source ID detected. Please change CHANNEL_SOURCE_ID before running this chef."
                )

            if using_template_domain or using_template_source_id:
                sys.exit(1)

            # If a sublass has an `channel_info` attribute (dict) it doesn't need
            # to define a `get_channel` method and instead rely on this code:
            channel = self.channel_node_class(
                source_domain=self.channel_info["CHANNEL_SOURCE_DOMAIN"],
                source_id=self.channel_info["CHANNEL_SOURCE_ID"],
                title=self.channel_info["CHANNEL_TITLE"],
                tagline=self.channel_info.get("CHANNEL_TAGLINE"),
                thumbnail=self.channel_info.get("CHANNEL_THUMBNAIL"),
                language=self.channel_info.get("CHANNEL_LANGUAGE"),
                description=self.channel_info.get("CHANNEL_DESCRIPTION"),
            )
            return channel
        else:
            raise NotImplementedError(
                "Subclass must define get_channel method or have a channel_info (dict) attribute."
            )

    def construct_channel(self, **kwargs):
        """
        This should be overriden by the chef script's construct_channel method.
        Args:
            kwargs (dict): additional keyword arguments given to `uploadchannel`
        Returns: a `ChannelNode` object representing the populated topic tree
        """
        raise NotImplementedError("Chef subclass must implement this method")

    def load_chef_data(self):
        if os.path.exists(config.DATA_PATH):
            self.CHEF_RUN_DATA = json.load(open(config.DATA_PATH))

    def save_channel_tree_as_json(self, channel):
        filename = os.path.join(
            self.TREES_DATA_DIR, "{}.json".format(self.CHEF_RUN_DATA["current_run"])
        )
        os.makedirs(self.TREES_DATA_DIR, exist_ok=True)
        json.dump(channel.get_json_tree(), open(filename, "w"), indent=2)
        self.CHEF_RUN_DATA["tree_archives"]["previous"] = self.CHEF_RUN_DATA[
            "tree_archives"
        ]["current"]
        self.CHEF_RUN_DATA["tree_archives"]["current"] = filename.replace(
            os.getcwd() + "/", ""
        )
        self.save_chef_data()

    def save_channel_metadata_as_csv(self, channel):
        # create data folder in chefdata
        DATA_DIR = os.path.join("chefdata", "data")
        os.makedirs(DATA_DIR, exist_ok=True)
        metadata_csv = csv.writer(
            open(
                os.path.join(DATA_DIR, "content_metadata.csv"),
                "w",
                newline="",
                encoding="utf-8",
            )
        )
        metadata_csv.writerow(config.CSV_HEADERS)

        channel.save_channel_children_to_csv(metadata_csv)

    def load_channel_metadata_from_csv(self):
        metadata_dict = dict()
        metadata_csv = None
        CSV_FILE_PATH = os.path.join("chefdata", "data", "content_metadata.csv")
        if os.path.exists(CSV_FILE_PATH):
            metadata_csv = csv.DictReader(open(CSV_FILE_PATH, "r", encoding="utf-8"))
            for line in metadata_csv:
                # Add to metadata_dict any updated data. Skip if none
                line_source_id = line["Source ID"]
                line_new_title = line["New Title"]
                line_new_description = line["New Description"]
                line_new_tags = line["New Tags"]
                if (
                    line_new_title != ""
                    or line_new_description != ""
                    or line_new_tags != ""
                ):
                    metadata_dict[line_source_id] = {}
                    if line_new_title != "":
                        metadata_dict[line_source_id]["New Title"] = line_new_title
                    if line_new_description != "":
                        metadata_dict[line_source_id]["New Description"] = (
                            line_new_description
                        )
                    if line_new_tags != "":
                        tags_arr = re.split(",| ,", line_new_tags)
                        metadata_dict[line_source_id]["New Tags"] = tags_arr
        return metadata_dict

    def save_chef_data(self):
        json.dump(self.CHEF_RUN_DATA, open(config.DATA_PATH, "w"), indent=2)

    def apply_modifications(self, contentNode, metadata_dict={}):
        # Skip if no metadata file passed in or no updates in metadata_dict
        if metadata_dict == {}:
            return

        is_channel = isinstance(contentNode, nodes.ChannelNode)

        if not is_channel:
            # Add modifications to contentNode
            if contentNode.source_id in metadata_dict:
                contentNode.node_modifications = metadata_dict[contentNode.source_id]
                try:
                    contentNode.validate_new_tags()
                except InvalidNodeException as e:
                    raise InvalidNodeException(f"{contentNode}: {e}") from e
        for child in contentNode.children:
            self.apply_modifications(child, metadata_dict)

    def pre_run(self, args, options):
        """
        This function is called before the Chef's `run` mehod is called.
        By default this function does nothing, but subclass can use this hook to
        run prerequisite tasks.
        Args:
            args (dict): chef command line arguments
            options (dict): extra key=value options given on command line
        """

    def build_file_pipeline(self):
        default_context = {"compress": False}
        compress = self.get_setting("compress", True)
        ffmpeg_found = shutil.which("ffmpeg") is not None
        ffprobe_found = shutil.which("ffprobe") is not None
        if not compress:
            config.LOGGER.warning("Compression is off: media is uploaded uncompressed.")
        elif not (ffmpeg_found and ffprobe_found):
            config.LOGGER.warning(
                "ffmpeg and ffprobe are both needed for compression: media is uploaded uncompressed."
            )
        if not ffmpeg_found:
            config.LOGGER.warning("ffmpeg not found: media is uploaded unverified.")
        if not ffprobe_found:
            config.LOGGER.warning(
                "ffprobe not found: media duration and video resolution are not detected."
            )
        if compress and ffmpeg_found and ffprobe_found:
            default_context["compress"] = True
            default_context["video_settings"] = {
                "crf": 32,
                "max_height": self.get_setting("video-height") or 720,
            }
            default_context["audio_settings"] = {"bit_rate": 96}
        return FilePipeline(default_context=default_context)

    def run(self, args, options):
        """
        This function calls uploadchannel which performs all the run steps:
        Args:
            args (dict): chef command line arguments
            options (dict): additional key=value options given on command line
        """
        args_copy = args.copy()
        args_copy["token"] = args_copy["token"][0:6] + "..."
        config.LOGGER.info(
            "In SushiChef.run method. args="
            + str(args_copy)
            + " options="
            + str(options)
        )

        run_id = datetime.now().strftime("%Y-%m-%d__%H%M")
        self.CHEF_RUN_DATA["current_run"] = run_id
        self.CHEF_RUN_DATA["runs"].append({"id": run_id})

        self.file_pipeline = self.build_file_pipeline()
        self.auth = DomainSpecificAuth(self.DOMAIN_AUTH_HEADERS)
        # TODO(Kevin): move self.download_content() call here
        self.pre_run(args, options)
        uploadchannel_wrapper(self, args, options)

    def main(self):
        """
        Main entry point that content integration scripts should call.
        """
        # Before the chef's parser, so chef-added required args and -h cannot intercept it.
        if sys.argv[1:2] == ["remote"]:
            sys.exit(run_remote_command(sys.argv[2:], script=sys.argv[0]))
        try:
            args, options = self.parse_args_and_options()
            if args["remote"] is not None:
                env = forwarded_env(args["token"], args["env"], args["env_pass"])
                sys.exit(
                    run_remotely(
                        chef_argv(sys.argv),
                        env,
                        remote=args["remote"] or None,
                        detach=args["detach"],
                    )
                )
            self.config_logger(args, options)
            self.run(args, options)
        except InvalidUsageException as e:
            sys.exit(str(e))


# JSON TREE CHEF
################################################################################


class JsonTreeChef(SushiChef):
    """
    This sushi chef loads the data from a channel from a ricecooker json tree file
    which conatins the json representation of a full ricecooker node tree.
    For example the content hierarchy with two levels of subfolders and a PDF
    content node looks like this::

        {
          "title": "Open Stax",
          "source_domain": "openstax.org",
          "source_id": "open-stax",
          "language": "en",
          "children": [
            {
              "kind": "topic",
              "title": "Humanities",
              "children": [
                {
                  "kind": "topic",
                  "title": "U.S. History",
                  "children": [
                    {
                      "kind": "document",
                      "source_id": "Open Stax/Humanities/U.S. History/Student Handbook.pdf",
                      "title": "Student Handbook",
                      "author": "P. Scott Corbett, Volker Janssen, ..."",
                      "license": {
                        "license_id": "CC BY"
                      },
                      "files": [
                        {
                          "file_type": "document",
                          "path": "content/open_stax_zip/Open Stax/Humanities/U.S. History/Student Handbook.pdf"
                        }
                      ]
                    }]}]}]}

    Each object in the json tree correponds to a TopicNode, a ContentNode that
    contains a Files or an Exercise that contains Question.
    """

    RICECOOKER_JSON_TREE = "ricecooker_json_tree.json"

    def pre_run(self, args, options):
        """
        This function is called before `run` to create the json tree file.
        """
        raise NotImplementedError(
            "JsonTreeChef subclass must implement the `pre_run` method."
        )

    def get_json_tree_path(self, *args, **kwargs):
        """
        Return path to ricecooker json tree file. Override this method to use
        a custom filename, e.g., for channel with multiple languages.
        """
        json_tree_path = os.path.join(self.TREES_DATA_DIR, self.RICECOOKER_JSON_TREE)
        return json_tree_path

    def get_channel(self, **kwargs):
        # Load channel info from json_tree
        json_tree_path = self.get_json_tree_path(**kwargs)
        json_tree = read_tree_from_json(json_tree_path)
        channel = get_channel_node_from_json(json_tree)
        return channel

    def construct_channel(self, **kwargs):
        """
        Build the channel tree by adding TopicNodes and ContentNode children.
        """
        channel = self.get_channel(**kwargs)
        json_tree_path = self.get_json_tree_path(**kwargs)
        json_tree = read_tree_from_json(json_tree_path)
        build_tree_from_json(channel, json_tree["children"])
        raise_for_invalid_channel(channel)
        return channel


# SOUSCHEF LINECOOK
################################################################################


class LineCook(JsonTreeChef):
    """
    This sushi chef uses os.walk to import the content in `channeldir` folder
    `directory structure + CSV metadata files  -->  Kolibri channel`.
    Folders and CSV files can be creaed by hand or by a `souschef` script.
    """

    metadata_provider = None

    def __init__(self, *args, **kwargs):
        super(LineCook, self).__init__(*args, **kwargs)

        # We don't want to add argparse help if subclass has an __init__ method
        subclasses = self.__class__.__mro__[:-5]  # all subclasses after this
        if any(["__init__" in c.__dict__.keys() for c in subclasses]):
            add_parser_help = False  # assume subclass' __init__ will add help
        else:
            add_parser_help = True

        self.arg_parser = argparse.ArgumentParser(
            description="Upload the folder hierarchy to the content workshop.",
            add_help=add_parser_help,
            parents=[self.arg_parser],
        )
        self.arg_parser.add_argument(
            "--channeldir",
            required=True,
            action=FolderExistsAction,
            help="The directory that corresponds to the root of the channel.",
        )
        self.arg_parser.add_argument(
            "--channelinfo",
            default=DEFAULT_CHANNEL_INFO_FILENAME,
            help="Filename for the channel metadata (assumed to be sibling of channeldir)",
        )
        self.arg_parser.add_argument(
            "--contentinfo",
            default=DEFAULT_CONTENT_INFO_FILENAME,
            help="Filename for content metadata (assumed to be sibling of channeldir)",
        )
        self.arg_parser.add_argument(
            "--exercisesinfo",
            default=DEFAULT_EXERCISES_INFO_FILENAME,
            help="Filename for execises metadata (assumed to be sibling of channeldir)",
        )
        self.arg_parser.add_argument(
            "--questionsinfo",
            default=DEFAULT_EXERCISE_QUESTIONS_INFO_FILENAME,
            help="Filename for execise questions metadata (assumed to be sibling of channeldir)",
        )
        self.arg_parser.add_argument(
            "--generate",
            action="store_true",
            help="Generate metadata files from directory stucture.",
        )
        self.arg_parser.add_argument(
            "--importstudioid",
            help="Generate CSV metadata from a specified studio_id (e.g. studio_id of main_tree for some channel)",
        )

    def _init_metadata_provider(self, args, options):
        if args["contentinfo"].endswith(".csv"):
            metadata_provider = CsvMetadataProvider(
                args["channeldir"],
                channelinfo=args["channelinfo"],
                contentinfo=args["contentinfo"],
                exercisesinfo=args["exercisesinfo"],
                questionsinfo=args["questionsinfo"],
            )
        else:
            raise ValueError("Uknown contentinfo file format " + args["contentinfo"])
        self.metadata_provider = metadata_provider

    def pre_run(self, args, options):
        """
        This function is called before `run` in order to build the json tree.
        """
        if "generate" in args and args["generate"]:
            self.metadata_provider = CsvMetadataProvider(
                args["channeldir"],
                channelinfo=args["channelinfo"],
                contentinfo=args["contentinfo"],
                exercisesinfo=args["exercisesinfo"],
                questionsinfo=args["questionsinfo"],
                validate_and_cache=False,
            )
            self.metadata_provider.generate_templates(exercise_questions=True)
            self.metadata_provider.generate_contentinfo_from_channeldir(args, options)
            sys.exit(0)

        elif "importstudioid" in args and args["importstudioid"]:
            studio_id = args["importstudioid"]
            config.LOGGER.info("Calling with importstudioid... " + studio_id)
            self.metadata_provider = CsvMetadataProvider(
                args["channeldir"],
                channelinfo=args["channelinfo"],
                contentinfo=args["contentinfo"],
                exercisesinfo=args["exercisesinfo"],
                questionsinfo=args["questionsinfo"],
                validate_and_cache=False,
            )
            self.metadata_provider.generate_templates(exercise_questions=True)
            self.metadata_provider.generate_exercises_from_importstudioid(args, options)
            sys.exit(0)

        if self.metadata_provider is None:
            self._init_metadata_provider(args, options)
        kwargs = {}  # combined dictionary of argparse args and extra options
        kwargs.update(args)
        kwargs.update(options)
        json_tree_path = self.get_json_tree_path(**kwargs)
        build_ricecooker_json_tree(
            args, options, self.metadata_provider, json_tree_path
        )


class YouTubeSushiChef(SushiChef):
    """
    Class for converting a list of YouTube playlists and/or videos into a channel.

    To use this class, your subclass must implement either the get_playlist_ids() or
    the get_video_ids() method, along with the get_
    """

    CONTENT_ARCHIVE_VERSION = 1
    DATA_DIR = os.path.abspath("chefdata")
    YOUTUBE_CACHE_DIR = os.path.join(DATA_DIR, "youtubecache")
    DOWNLOADS_DIR = os.path.join(DATA_DIR, "downloads")
    ARCHIVE_DIR = os.path.join(
        DOWNLOADS_DIR, "archive_{}".format(CONTENT_ARCHIVE_VERSION)
    )
    USE_PROXY = False

    def get_playlist_ids(self):
        """
        This method should be implemented by subclasses and return a list of playlist IDs.
        It currently doesn't support full YouTube URLs.

        :return: A list of playlists to include in the channel, defaults to empty list.
        """
        return []

    def get_video_ids(self):
        """
        This method should be implemented by subclasses and return a list of video IDs.
        It currently doesn't support full YouTube URLs.

        :return: A list of videos to include in the channel, defaults to empty list.
        """
        return []

    def get_channel_metadata(self):
        """
        Must be implemented by subclasses. Returns a dictionary. Keys can be a special value 'defualt'
        or a specific playlist or video id to apply the value to.

        Currently supported metadata fields are 'license', 'author', and 'provider'.

        :return: A dictionary of metadata values to apply to the content.
        """
        raise NotImplementedError("get_channel_metadata must be implemented.")

    def get_metadata_for_video(self, field, youtube_id=None, playlist_id=None):
        """
        Retrieves the metadata value for the metadata field "field". If the
        youtube_id or playlist_id are specified, it will try to retrieve values
        for that specific video or playlist. If not found, it will look for a default
        value and return that.

        :param field: String name of metadata field.
        :param youtube_id: String ID of the video to retrieve data for. Defaults to None.
        :param playlist_id: String ID of the playlist to retrieve data for. Defaults to None.

        :return: The value (typically string), or None if not found.
        """
        metadata = self.get_channel_metadata()
        if youtube_id and youtube_id in metadata and field in metadata[youtube_id]:
            return metadata[youtube_id][field]
        elif playlist_id and playlist_id in metadata and field in metadata[playlist_id]:
            return metadata[playlist_id][field]
        elif field in metadata["defaults"]:
            return metadata["defaults"][field]

        return None

    def create_nodes_for_playlists(self):
        # Note: We build the tree and download at the same time here for convenience. YT playlists
        # usually aren't massive, and parallel downloading increases the chances of being blocked.
        # We may want to experiment with parallel downloading in the future.

        os.makedirs(self.ARCHIVE_DIR, exist_ok=True)

        playlist_nodes = []

        for playlist_id in self.get_playlist_ids():
            playlist = YouTubePlaylistUtils(
                id=playlist_id, cache_dir=self.YOUTUBE_CACHE_DIR
            )

            playlist_info = playlist.get_playlist_info(use_proxy=self.USE_PROXY)

            # Get channel description if there is any
            playlist_description = ""
            if playlist_info["description"]:
                playlist_description = playlist_info["description"]

            topic_source_id = "playlist-{0}".format(playlist_id)
            topic_node = nodes.TopicNode(
                title=playlist_info["title"],
                source_id=topic_source_id,
                description=playlist_description,
            )
            playlist_nodes.append(topic_node)

            video_ids = []

            # insert videos into playlist topic after creation
            for child in playlist_info["children"]:
                # check for duplicate videos
                if child["id"] not in video_ids:
                    video_node = self.create_video_node(
                        child, parent_id=topic_source_id
                    )
                    if video_node:
                        topic_node.add_child(video_node)
                    video_ids.append(child["id"])

                else:
                    continue

        return playlist_nodes

    def create_video_node(self, video_id, parent_id="", playlist_id=None):
        video = YouTubeVideoUtils(id=video_id, cache_dir=False)
        video_details = video.get_video_info(use_proxy=self.USE_PROXY)
        if not video_details:
            config.LOGGER.error("Unable to retrieve video info: {}".format(video_id))
            return None
        video_source_id = "{0}-{1}".format(parent_id, video_details["id"])

        # Download and convert the thumbnail through the pipeline. YouTube
        # sometimes serves webp bytes under a .jpg URL; the CONVERT stage
        # transcodes from actual content, so no bespoke Content-Type sniffing.
        thumbnail_link = video_details["thumbnail"]
        config.LOGGER.info("thumbnail = {}".format(thumbnail_link))
        pipeline = self.file_pipeline or FilePipeline()
        try:
            thumbnail_results = pipeline.execute(
                thumbnail_link, skip_download_cache=config.UPDATE
            )
            dest_file = thumbnail_results[-1].path
        except (InvalidFileException, ExpectedFileException) as e:
            config.LOGGER.error(
                "Unable to download thumbnail {} for {}: {}".format(
                    thumbnail_link, video_id, e
                )
            )
            dest_file = None

        video_node = nodes.VideoNode(
            source_id=video_source_id,
            title=video_details["title"],
            description=video_details["description"],
            language=self.channel_info["CHANNEL_LANGUAGE"],
            author=self.get_metadata_for_video("author", video_id, playlist_id) or "",
            provider=self.get_metadata_for_video("provider", video_id, playlist_id)
            or "",
            thumbnail=dest_file,
            license=self.get_metadata_for_video("license", video_id, playlist_id),
            files=[
                files.YouTubeVideoFile(
                    youtube_id=video_id,
                    language="en",
                    high_resolution=self.get_metadata_for_video(
                        "high_resolution", video_id, playlist_id
                    )
                    or False,
                )
            ],
        )
        return video_node

    def create_nodes_for_videos(self):
        node_list = []
        for video_id in self.get_video_ids():
            node = self.create_video_node(video_id)
            if node:
                node_list.append(node)

        return node_list

    def construct_channel(self, *args, **kwargs):
        """
        Default construct_channel method for YouTubeSushiChef, override if more custom handling
        is needed.
        """
        channel = self.get_channel(*args, **kwargs)

        if len(self.get_playlist_ids()) == 0 and len(self.get_video_ids()) == 0:
            raise NotImplementedError(
                "Either get_playlist_ids() or get_video_ids() must be implemented."
            )

        # TODO: Replace next line with chef code
        nodes = self.create_nodes_for_playlists()
        for node in nodes:
            channel.add_child(node)

        nodes = self.create_nodes_for_videos()
        for node in nodes:
            channel.add_child(node)

        return channel
