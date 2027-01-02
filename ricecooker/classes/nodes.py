# Node models to represent channel's tree
import copy
import json
import re
import uuid

from le_utils.constants import completion_criteria
from le_utils.constants import content_kinds
from le_utils.constants import exercises
from le_utils.constants import format_presets
from le_utils.constants import languages
from le_utils.constants import mastery_criteria
from le_utils.constants import modalities
from le_utils.constants import roles
from le_utils.constants.labels import accessibility_categories
from le_utils.constants.labels import learning_activities
from le_utils.constants.labels import levels
from le_utils.constants.labels import needs
from le_utils.constants.labels import resource_type
from le_utils.constants.labels import subjects

from ricecooker.utils.pipeline.exceptions import ExpectedFileException
from ricecooker.utils.pipeline.exceptions import InvalidFileException
from ricecooker.utils.processing_run import run_once

from .. import __version__
from .. import config
from ..exceptions import InvalidNodeException
from ..exceptions import InvalidQuestionException
from ..utils.validators import is_valid_uuid_string
from .curriculum import LearningObjective
from .files import ExtractedEPubThumbnailFile
from .files import ExtractedHTMLZipThumbnailFile
from .files import ExtractedKPUBThumbnailFile
from .files import ExtractedPdfThumbnailFile
from .files import File
from .licenses import License
from .questions import QTIQuestion
from .questions import VARIANT_A
from .questions import VARIANT_B

MASTERY_MODELS = (*exercises.RESOURCE_MASTERY_MODELS, exercises.PRE_POST_TEST)
FIXED_MASTERY_VALUES = {
    exercises.NUM_CORRECT_IN_A_ROW_10: 10,
    exercises.NUM_CORRECT_IN_A_ROW_5: 5,
    exercises.NUM_CORRECT_IN_A_ROW_3: 3,
    exercises.NUM_CORRECT_IN_A_ROW_2: 2,
    exercises.SKILL_CHECK: 1,
}
ROLES = [id for id, name in roles.choices]
EXERCISE_SETTING_KEYS = ("mastery_model", "m", "n", "randomize", "options")
PRESET_LOOKUP = {p.id: p for p in format_presets.PRESETLIST}


# Used to map content kind to learning activity when a list of learning_activiies is not provided
kind_activity_map = {
    content_kinds.EXERCISE: learning_activities.PRACTICE,
    content_kinds.VIDEO: learning_activities.WATCH,
    content_kinds.AUDIO: learning_activities.LISTEN,
    content_kinds.DOCUMENT: learning_activities.READ,
    content_kinds.HTML5: learning_activities.EXPLORE,
    content_kinds.H5P: learning_activities.EXPLORE,
}


inheritable_simple_value_fields = {
    "language",
    "license",
    "author",
    "aggregator",
    "provider",
}


inheritable_metadata_label_fields = [
    "grade_levels",
    "resource_types",
    "categories",
    "learner_needs",
]


METADATA_LABEL_CHOICES = {
    "grade_levels": levels.LEVELSLIST,
    "resource_types": resource_type.RESOURCETYPELIST,
    "learning_activities": learning_activities.LEARNINGACTIVITIESLIST,
    "accessibility_labels": accessibility_categories.ACCESSIBILITYCATEGORIESLIST,
    "categories": subjects.SUBJECTSLIST,
    "learner_needs": needs.NEEDSLIST,
}


class Node(object):
    """Base model representing all nodes in the content tree.

    This is the base class for all node types including channels, topics, and content.

    Attributes:
        source_id (str): unique identifier for the content from the source
        title (str): title of the content
        author (str): who created the content (optional)
        aggregator (str): website or org hosting the content collection but not
            necessarily the creator or copyright holder (optional)
        provider (str): organization that commissioned or is distributing the content (optional)
        copyright_holder (str): holder of the content's copyright (optional)
        license (str or License): content's license (optional for some node types)
        license_description (str): additional license description (optional)
        tags ([str]): list of tags for the content (optional)
        domain_ns (str): domain namespace, typically the source domain (optional)
        grade_levels ([str]): target grade levels from le_utils.constants.labels.levels (optional)
        resource_types ([str]): resource types from le_utils.constants.labels.resource_type (optional)
        learning_activities ([str]): learning activities from le_utils.constants.labels.learning_activities (optional)
        accessibility_labels ([str]): accessibility labels from le_utils.constants.labels.accessibility_categories (optional)
        categories ([str]): subject categories from le_utils.constants.labels.subjects (optional)
        learner_needs ([str]): learner needs from le_utils.constants.labels.needs (optional)
        role (str): roles.LEARNER or roles.COACH for teacher-facing materials (default roles.LEARNER)
        language (str or Language): language code or Language object (optional)
        description (str): description of the content (optional)
        thumbnail (str or ThumbnailFile): local path, url, or ThumbnailFile for thumbnail (optional)
        files ([File]): list of File objects for the node (optional)
        derive_thumbnail (bool): whether to auto-generate thumbnail from content (default False)
        node_modifications (dict): modifications passed in by CSV import (optional)
        extra_fields (dict): additional data needed for the node (optional)
        suggested_duration (int): suggested duration in seconds (optional)
    """

    kind = None
    license = None
    language = None
    valid = False
    # Nodes with questions (ExerciseNode, UnitNode) set this True.
    # This gates Node._validate() to allow a non-empty `questions` list,
    # which TreeNode.to_dict() serializes for the Studio API.
    _allows_questions = False

    def __init__(
        self,
        source_id,
        title,
        author="",
        aggregator="",
        provider="",
        copyright_holder="",
        license=None,
        license_description=None,
        tags=None,
        domain_ns=None,
        grade_levels=None,
        resource_types=None,
        learning_activities=None,
        accessibility_labels=None,
        categories=None,
        learner_needs=None,
        role=roles.LEARNER,
        language=None,
        description=None,
        thumbnail=None,
        files=None,
        derive_thumbnail=False,
        node_modifications={},
        extra_fields=None,
        suggested_duration=None,
    ):
        assert isinstance(source_id, str), "source_id must be a string"
        self.source_id = source_id

        self.files = []
        self.children = []
        self.descendants = []
        self.parent = None
        self.node_id = None
        self.content_id = None
        self.title = title
        self.set_language(language)
        self.description = description or ""
        self.derive_thumbnail = derive_thumbnail
        self.extra_fields = extra_fields or {}
        self._run_key = object()

        for f in files or []:
            self.add_file(f)

        self.set_thumbnail(thumbnail)
        # save modifications passed in by csv
        self.node_modifications = node_modifications

        self.author = author or ""
        self.aggregator = aggregator or ""
        self.provider = provider or ""
        self.tags = tags or []
        self.domain_ns = domain_ns
        self.suggested_duration = suggested_duration
        self.questions = (
            self.questions if hasattr(self, "questions") else []
        )  # Needed for to_dict method

        self.grade_levels = grade_levels or []
        self.resource_types = resource_types or []
        self.learning_activities = learning_activities or []
        self.accessibility_labels = accessibility_labels or []
        self.categories = categories or []
        self.learner_needs = learner_needs or []
        self.role = role

        self._set_license_fields(license, copyright_holder, license_description)

    # License data lives on the node's License object, so it cannot be setattr'd.
    _LICENSE_METADATA_KEYS = ("license", "copyright_holder", "license_description")

    def _set_license_fields(
        self, license=None, copyright_holder=None, license_description=None
    ):
        """Set the node's License, filling unsupplied fields from its current one."""
        current = self.license
        if license is None:
            license = current
        if isinstance(license, License) and (copyright_holder or license_description):
            # Rights without a license type refine the existing license.
            current = license
            license = license.license_id
        if current is not None:
            copyright_holder = copyright_holder or current.copyright_holder
            license_description = license_description or current.description
        self.set_license(
            license, copyright_holder=copyright_holder, description=license_description
        )

    def _merge_extra_fields(self, extra_fields):
        extra_fields = dict(extra_fields)
        options = {
            **(self.extra_fields.get("options") or {}),
            **(extra_fields.pop("options", None) or {}),
        }
        options = {key: value for key, value in options.items() if value is not None}
        self.extra_fields = {**self.extra_fields, **extra_fields, "options": options}

    def set_metadata(self, metadata):
        """Apply constructor-style metadata fields to an already-built node.

        Only supplied keys are touched: ``extra_fields`` merges rather than
        replaces, license fields go through ``set_license``.
        """
        metadata = dict(metadata)
        extra_fields = metadata.pop("extra_fields", None)
        if extra_fields:
            self._merge_extra_fields(extra_fields)
        if "language" in metadata:
            self.set_language(metadata.pop("language"))
        license_fields = {
            key: metadata.pop(key)
            for key in self._LICENSE_METADATA_KEYS
            if key in metadata
        }
        if license_fields:
            self._set_license_fields(**license_fields)
        for key, value in metadata.items():
            setattr(self, key, value)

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

    def _str_metadata(self):
        count = self.count()
        return "{0} {1}".format(count, "descendant" if count == 1 else "descendants")

    def __str__(self):
        return "{title} ({kind}) ({source_id}): {metadata}".format(
            title=self.title,
            kind=self.__class__.__name__,
            source_id=self.source_id,
            metadata=self._str_metadata(),
        )

    def __repr__(self):
        return self.__str__()

    def truncate_fields(self):
        if len(self.title) > config.MAX_TITLE_LENGTH:
            config.print_truncate("title", self.source_id, self.title, kind=self.kind)
            self.title = self.title[: config.MAX_TITLE_LENGTH]

        if self.source_id and len(self.source_id) > config.MAX_SOURCE_ID_LENGTH:
            config.print_truncate(
                "source_id", self.source_id, self.source_id, kind=self.kind
            )
            self.source_id = self.source_id[: config.MAX_SOURCE_ID_LENGTH]

        for f in self.files:
            f.truncate_fields()

        for q in self.get_questions():
            q.truncate_fields()

    def to_dict(self):
        """to_dict: puts data in format CC expects
        Args: None
        Returns: dict of channel data
        """

    def get_questions(self):
        return self.questions

    def add_child(self, node):
        """add_child: Adds child node to node
        Args: node to add as child
        Returns: None
        """
        assert isinstance(node, Node), "Child node must be a subclass of Node"
        node.parent = self
        self.children += [node]

    def copy(self, parent=None):
        """Return a recursive clone for placing this node under ``parent``.

        Resets node_id/content_id so each placement derives a distinct node_id
        from its own parent chain, while keeping source_id (and thus content_id)
        identical. File objects are shared, not copied.
        """
        clone = copy.copy(self)
        clone.parent = parent
        clone.node_id = None
        clone.content_id = None
        clone.descendants = []
        clone.files = list(self.files)
        clone.children = [child.copy(parent=clone) for child in self.children]
        return clone

    def add_file(self, file_to_add):
        """add_file: Add to node's associated files
        Args: file_to_add (File): file model to add to node
        Returns: None
        """
        from .files import File

        assert isinstance(file_to_add, File), (
            "Files being added must be instances of a subclass of File class"
        )
        file_to_add.node = self
        if file_to_add not in self.files:
            self.files.append(file_to_add)

    def generate_thumbnail(self):
        """Each node subclass implements its own thumbnail generation logic.

        Returns:
            A Thumbnail object (unprocessed) or None.
        """
        return None

    def has_thumbnail(self):
        from .files import ThumbnailFile

        return any(f for f in self.files if isinstance(f, ThumbnailFile))
        # TODO deep check: f.process_file() and check f.filename is not None

    def set_thumbnail(self, thumbnail):
        """set_thumbnail: Set node's thumbnail
        Args: thumbnail (ThumbnailFile): file model to add to node
        Returns: None
        """
        self.thumbnail = thumbnail
        if isinstance(self.thumbnail, str):
            from .files import ThumbnailFile

            self.thumbnail = ThumbnailFile(path=self.thumbnail)

        if self.thumbnail:
            self.add_file(self.thumbnail)

    def get_thumbnail_preset(self):
        """
        Returns the format preset corresponding to this Node's type,
        or None if the node doesn't have a format preset.
        """
        if isinstance(self, ChannelNode):
            return format_presets.CHANNEL_THUMBNAIL
        try:
            preset = next(
                filter(
                    lambda x: x.thumbnail and x.kind == self.kind,
                    format_presets.PRESETLIST,
                )
            )
            return preset.id
        except StopIteration:
            return None

    def process_files(self):
        """Processes all the files associated with this Node, including:
        - download files if not present in the local storage
        - convert and compress video files
        - (optionally) generate thumbnail file from the node's content
        Returns: content-hash based filenames of all the files for this node
        """
        filenames = []
        for file in self.files:
            filenames.append(run_once(file, file.process_file))
            extra_fields = (file.content_node_metadata or {}).get("extra_fields")
            if extra_fields:
                self._merge_extra_fields(extra_fields)

        # Auto-generation of thumbnails happens here if derive_thumbnail or config.THUMBNAILS is set
        if not self.has_thumbnail() and (config.THUMBNAILS or self.derive_thumbnail):
            thumbnail_file = self.generate_thumbnail()
            if thumbnail_file:
                thumbnail_file.node = self
                thumbnail_file = run_once(
                    (
                        self._run_key,
                        getattr(thumbnail_file, "path", None),
                        tuple(getattr(thumbnail_file, "sources", ())),
                    ),
                    lambda: thumbnail_file.process_file() and thumbnail_file,
                )
                if thumbnail_file:
                    self.set_thumbnail(thumbnail_file)
                    filenames.append(thumbnail_file.filename)
                else:
                    pass  # failed to generate thumbnail
            else:
                pass  # method generate_thumbnail is not implemented or no suitable source file found

        return filenames

    def count(self):
        """count: get number of nodes in tree
        Args: None
        Returns: int
        """
        total = len(self.children)
        for child in self.children:
            total += child.count()
        return total

    def get_topic_count(self):
        """get_topic_count: get number of topics in tree
        Args: None
        Returns: int
        """
        total = 0
        if self.kind == content_kinds.TOPIC or self.kind == "Channel":
            total = 1
            for child in self.children:
                total += child.get_topic_count()
        return total

    def get_non_topic_descendants(self):
        if len(self.descendants) == 0:
            for child_node in self.children:
                if child_node.kind == content_kinds.TOPIC:
                    self.descendants += child_node.get_non_topic_descendants()
                elif child_node not in self.descendants:
                    self.descendants.append(child_node)
        return self.descendants

    def print_tree(self, indent=2):
        """print_tree: prints out structure of tree
        Args: indent (int): What level of indentation at which to start printing
        Returns: None
        """
        config.LOGGER.info(
            "{indent}{data}".format(indent="   " * indent, data=str(self))
        )
        for child in self.children:
            child.print_tree(indent + 1)

    def get_json_tree(self):
        tree = self.to_dict()
        if len(self.children) > 0:
            tree["children"] = []
            for child in self.children:
                tree["children"].append(child.get_json_tree())

        return tree

    def save_channel_children_to_csv(self, metadata_csv, structure_string=""):
        # Not including channel title in topic structure
        is_channel = isinstance(self, ChannelNode)
        if not is_channel:
            # Build out tag string
            tags_string = ",".join(self.tags)
            new_title = self.node_modifications.get("New Title") or ""
            new_description = self.node_modifications.get("New Description") or ""
            new_tags = self.node_modifications.get("New Tags") or ""
            # New Tags is being saved as a list. Check if list and if so, join to correctly write it to csv
            if isinstance(new_tags, list):
                new_tags = ",".join(new_tags)

            record = [
                self.source_id,
                structure_string,
                self.title,
                new_title,  # New Title
                self.description,
                new_description,  # New Description
                tags_string,
                new_tags,  # New Tags
                "",  # Last Modified
            ]
            metadata_csv.writerow(record)

            # add current level to structure_string_list
            if structure_string == "":
                structure_string = self.title
            else:
                structure_string += "/" + self.title
        for child in self.children:
            child.save_channel_children_to_csv(metadata_csv, structure_string)

    def _validate_values(self, assertion, error_message):
        if assertion:
            raise InvalidNodeException(error_message)

    def _drop_invalid_values(self, field, is_valid, requirement=None):
        containers = (
            (list, tuple) if field in ("grade_levels", "resource_types") else list
        )
        setattr(
            self,
            field,
            self._valid_values(
                field, getattr(self, field), is_valid, requirement, containers
            ),
        )

    def _valid_values(self, label, values, is_valid, requirement=None, containers=list):
        self._validate_values(
            not isinstance(values, containers), f"{label} must be a list"
        )
        kept = []
        for value in values:
            if is_valid(value):
                kept.append(value)
                continue
            message = f"Invalid {label} value {value!r}"
            if requirement:
                message = f"{message}: {requirement}"
            self._validate_values(config.STRICT, message)
            config.LOGGER.warning(f"{self}: {message}. Dropped it.")
        return kept

    @staticmethod
    def _is_valid_tag(tag):
        return isinstance(tag, str) and len(tag) <= config.MAX_TAG_LENGTH

    def _valid_tags(self, label, tags, containers=list):
        return self._valid_values(
            label,
            tags,
            self._is_valid_tag,
            f"tags must be strings of {config.MAX_TAG_LENGTH} chars or less",
            containers,
        )

    def _validate_question(self, question):
        try:
            question.validate()
        except InvalidQuestionException as e:
            self._validate_values(True, f"question {question.source_id}: {e}")

    def _validate_learning_objectives(self, learning_objectives):
        """Validate that all items are valid LearningObjective instances."""
        if not learning_objectives:
            raise InvalidNodeException("Must have at least one learning objective")
        for lo in learning_objectives:
            if not isinstance(lo, LearningObjective):
                raise InvalidNodeException(
                    f"Expected LearningObjective, got {type(lo).__name__}"
                )

    def infer_learning_activities(self):
        # learning_activities can be set to a default based on the kind if not provided directly
        if not self.learning_activities and self.kind in kind_activity_map:
            self.learning_activities = [kind_activity_map[self.kind]]

    def set_license(self, license, copyright_holder=None, description=None):
        # Add license (create model if it's just a path)
        if isinstance(license, str):
            from .licenses import get_license

            license = get_license(
                license, copyright_holder=copyright_holder, description=description
            )
        self.license = license

    def _validate(self):  # noqa: C901
        """Validate the node. Raises InvalidNodeException on failure; returns None."""
        self._validate_values(self.source_id is None, "Must have a source_id")

        if self.__class__.kind is not None:
            self._validate_values(
                self.kind != self.__class__.kind,
                f"{self.__class__.__name__} must have kind {self.__class__.kind}",
            )
            if not self._allows_questions:
                self._validate_values(
                    bool(self.questions),
                    f"{self.__class__.__name__} should not have questions",
                )

        self._validate_values(not isinstance(self.title, str), "Title is not a string")
        self._validate_values(len(self.title.strip()) == 0, "Title cannot be empty")
        self._validate_values(
            not (isinstance(self.description, str) or self.description is None),
            "Description is not a string",
        )
        self._validate_values(
            not isinstance(self.children, list), "Children is not a list"
        )

        for f in self.files:
            self._validate_values(not isinstance(f, File), "Files must be file class")
            f.validate()

        source_ids = [c.source_id for c in self.children]
        duplicates = set([x for x in source_ids if source_ids.count(x) > 1])
        self._validate_values(
            len(duplicates) > 0,
            f"Must have unique source id among siblings ({duplicates} appears multiple times)",
        )

        self.infer_learning_activities()
        self._validate_values(
            not isinstance(self.author, str), "Author is not a string"
        )
        self._validate_values(
            not isinstance(self.aggregator, str), "Aggregator is not a string"
        )
        self._validate_values(
            not isinstance(self.provider, str), "Provider is not a string"
        )
        self._validate_values(not isinstance(self.files, list), "Files is not a list")
        self._validate_values(
            not isinstance(self.questions, list), "Questions is not a list"
        )
        self._validate_values(
            not isinstance(self.extra_fields, dict), "Extra fields is not a dict"
        )
        self.tags = self._valid_tags("tags", self.tags)

        if self.license is not None:
            self._validate_values(
                not isinstance(self.license, License), "License is not a license object"
            )
            try:
                self.license.validate()
            except AssertionError as e:
                self._validate_values(True, str(e))

        self._validate_values(
            self.role not in ROLES, f"Role must be one of the following: {ROLES}"
        )

        for field, choices in METADATA_LABEL_CHOICES.items():
            if getattr(self, field) is not None:
                self._drop_invalid_values(field, choices.__contains__)

    def validate(self):
        self.valid = False
        self._validate()
        self.valid = True

    def get_metadata_dict(self, metadata: dict[str, any]) -> dict[str, any]:
        """
        Supplements the metadata in the metadata dict argument with metadata from the node.
        """
        for field in inheritable_simple_value_fields:
            # These fields, if not set, will be either None or empty string
            value = getattr(self, field)
            if value is not None and value != "":
                metadata[field] = value
        for field in inheritable_metadata_label_fields:
            # These fields, if not set, will be empty list
            ancestor_values = metadata.get(field, [])
            node_values = getattr(self, field)
            final_values = set()
            # Get a list of all keys in reverse order of length so we can remove any less specific values
            all_values = sorted(
                set(ancestor_values).union(set(node_values)), key=len, reverse=True
            )
            for value in all_values:
                if not any(k != value and k.startswith(value) for k in final_values):
                    final_values.add(value)
            if final_values:
                metadata[field] = list(final_values)
        return metadata

    def gather_ancestor_metadata(self):
        return self.get_metadata_dict({})


class ChannelNode(Node):
    """Model representing the channel being created.

    The root node of a content tree. Requires a source_domain and language.

    Attributes:
        source_domain (str): domain of the content provider (e.g. learningequality.org)
        tagline (str): short tagline for the channel (optional)

    See Node for inherited attributes.
    """

    kind = "Channel"

    def __init__(self, source_id, source_domain, title, tagline=None, **kwargs):
        # Map parameters to model variables
        self.source_domain = source_domain
        self.tagline = tagline

        super(ChannelNode, self).__init__(source_id, title, **kwargs)

    def get_domain_namespace(self):
        return uuid.uuid5(uuid.NAMESPACE_DNS, self.source_domain)

    def get_content_id(self):
        return uuid.uuid5(self.get_domain_namespace(), self.get_node_id().hex)

    def get_node_id(self):
        return uuid.uuid5(self.get_domain_namespace(), self.source_id)

    def truncate_fields(self):
        if self.description and len(self.description) > config.MAX_DESCRIPTION_LENGTH:
            config.print_truncate(
                "description", self.source_id, self.description, kind=self.kind
            )
            self.description = self.description[: config.MAX_DESCRIPTION_LENGTH]
        if self.tagline and len(self.tagline) > config.MAX_TAGLINE_LENGTH:
            config.print_truncate(
                "tagline", self.source_id, self.tagline, kind=self.kind
            )
            self.tagline = self.tagline[: config.MAX_TAGLINE_LENGTH]
        super(ChannelNode, self).truncate_fields()

    def to_dict(self):
        """to_dict: puts channel data into the format that Kolibri Studio expects
        Args: None
        Returns: dict of channel data
        """
        return {
            "id": self.get_node_id().hex,
            "name": self.title,
            "thumbnail": self.thumbnail.filename if self.thumbnail else None,
            "language": self.language,
            "description": self.description or "",
            "tagline": self.tagline or "",
            "license": self.license.license_id if self.license else None,
            "source_domain": self.source_domain,
            "source_id": self.source_id,
            "ricecooker_version": __version__,
            "extra_fields": json.dumps(self.extra_fields),
            "files": [
                f.to_dict()
                for f in self.files
                if f
                and f.filename
                and not (self.thumbnail and self.thumbnail.filename is f.filename)
            ],
        }

    def _validate(self):
        """Validate the channel. Raises InvalidNodeException on failure; returns None."""
        self._validate_values(
            not isinstance(self.source_domain, str), "Channel domain must be a string"
        )
        self._validate_values(self.language is None, "Channel must have a language")
        super(ChannelNode, self)._validate()


class TreeNode(Node):
    """Model representing nodes in the channel's content tree.

    Base model for topic and content nodes. Adds tree navigation methods
    and node/content ID generation based on parent relationships.

    See Node for inherited attributes.
    """

    # Content-node metadata keys describing a node's shape, not its own fields.
    STRUCTURAL_METADATA_KEYS = frozenset({"children", "files", "kind", "questions"})

    # Fields inherited from the subtree root when the metadata is silent.
    INHERITED_METADATA_KEYS = ("language",)

    # Last "New Tags" value validated, so re-validation does not warn twice.
    _validated_new_tags = None

    @classmethod
    def own_metadata_fields(cls, metadata):
        """The node's own fields in ``metadata``, less the keys describing its shape."""
        return {
            key: value
            for key, value in metadata.items()
            if key not in cls.STRUCTURAL_METADATA_KEYS
        }

    @classmethod
    def from_metadata(cls, metadata, **inherited):
        """Build a node, and its descendants, from a content-node metadata dict.

        ``kind`` picks the class: absent or ``topic`` gives a folder, anything else
        a leaf. Every other non-structural key is a constructor argument.
        """
        node_class = (
            TopicNode
            if metadata.get("kind", content_kinds.TOPIC) == content_kinds.TOPIC
            else ContentNode
        )
        kwargs = {
            key: value
            for key, value in inherited.items()
            if key in node_class.INHERITED_METADATA_KEYS
        }
        kwargs.update(cls.own_metadata_fields(metadata))
        # Manifest identifiers are only unique within their package.
        if inherited.get("source_id_namespace"):
            kwargs["source_id"] = "{}/{}".format(
                inherited["source_id_namespace"], kwargs["source_id"]
            )
        node = node_class(**kwargs)
        # kind is a class attribute, not a constructor argument.
        node.kind = metadata.get("kind") or node_class.kind
        node.add_metadata_content(metadata, inherited)
        return node

    def add_metadata_children(self, metadata, inherited):
        """Attach the descendants ``metadata`` describes."""
        for child_metadata in metadata.get("children") or []:
            self.add_child(self.from_metadata(child_metadata, **inherited))

    def add_metadata_content(self, metadata, inherited):
        """Attach what ``metadata`` hangs off this node. A folder takes children."""
        self.add_metadata_children(metadata, inherited)

    def expand_metadata_tree(self, metadata):
        """Become the folder of the subtree ``metadata`` describes.

        A decomposer (IMSCP/SCORM) returns a tree of content-node metadata in place
        of a file, so the node it was declared on holds the tree as descendants. A
        tree of one leaf needs no folder, so the node becomes that leaf.
        """
        children = metadata.get("children") or []
        fields = self.own_metadata_fields(metadata)
        is_lone_leaf = (
            len(children) == 1
            and children[0].get("kind", content_kinds.TOPIC) != content_kinds.TOPIC
        )
        if is_lone_leaf:
            fields.update(self.own_metadata_fields(children[0]))
        # The chef's fields win; the manifest fills gaps. Its license overrides.
        fields = {
            key: value
            for key, value in fields.items()
            if key in self._LICENSE_METADATA_KEYS
            or key == "extra_fields"
            or not getattr(self, key, None)
        }
        # Read before set_metadata, where the package's extra_fields overwrite the chef's.
        settings = _exercise_settings(self.extra_fields)
        self.set_metadata(fields)
        if is_lone_leaf:
            self.kind = children[0]["kind"]
            self.add_metadata_content(children[0], {"exercise_settings": settings})
            return
        self.kind = content_kinds.TOPIC
        self.add_metadata_children(
            metadata,
            {
                "language": self.language,
                "license": self.license,
                "source_id_namespace": self.source_id,
                "exercise_settings": settings,
            },
        )
        for child in self.children:
            child.process_metadata_subtree()

    def process_metadata_subtree(self):
        """Process and validate a metadata-built node and its descendants, leaves first.

        Descendants must process themselves: ``ChannelManager.process_tree``
        snapshots the node list before calling ``process_files()``, so nodes added
        during that call are never reached by its walk.
        """
        for child in self.children:
            child.process_metadata_subtree()
        try:
            self.process_files()
            # ContentNode.process_files() already validates a leaf.
            if self.kind == content_kinds.TOPIC:
                self.validate()
        except InvalidNodeException as e:
            self._error = str(e)
            raise InvalidNodeException(f"{self}: {e}") from e

    def get_domain_namespace(self):
        if not self.domain_ns:
            self.domain_ns = self.parent.get_domain_namespace()
        return self.domain_ns

    def get_content_id(self):
        if not self.content_id:
            self.content_id = uuid.uuid5(self.get_domain_namespace(), self.source_id)
        return self.content_id

    def get_node_id(self):
        assert self.parent, (
            "Parent not found: node id must be calculated based on parent"
        )
        if not self.node_id:
            self.node_id = uuid.uuid5(
                self.parent.get_node_id(), self.get_content_id().hex
            )
        return self.node_id

    def validate_new_tags(self):
        # Left in node_modifications so the rewritten metadata CSV keeps the user's text.
        new_tags = self.node_modifications.get("New Tags")
        if isinstance(new_tags, (list, tuple)) and new_tags != self._validated_new_tags:
            self._valid_tags("New Tags", new_tags, containers=(list, tuple))
            self._validated_new_tags = new_tags

    def _new_tags(self):
        new_tags = self.node_modifications.get("New Tags")
        if isinstance(new_tags, (list, tuple)):
            return [tag for tag in new_tags if self._is_valid_tag(tag)]
        return new_tags

    def _validate(self):
        super(TreeNode, self)._validate()
        self.validate_new_tags()

    def _truncate_new_title(self):
        new_title = self.node_modifications.get("New Title")
        if isinstance(new_title, str) and len(new_title) > config.MAX_TITLE_LENGTH:
            config.print_truncate("title", self.source_id, new_title, kind=self.kind)
            self.node_modifications["New Title"] = new_title[: config.MAX_TITLE_LENGTH]

    def truncate_fields(self):
        if self.author and len(self.author) > config.MAX_AUTHOR_LENGTH:
            config.print_truncate("author", self.source_id, self.author, kind=self.kind)
            self.author = self.author[: config.MAX_AUTHOR_LENGTH]

        if self.aggregator and len(self.aggregator) > config.MAX_AGGREGATOR_LENGTH:
            config.print_truncate(
                "aggregator", self.source_id, self.aggregator, kind=self.kind
            )
            self.aggregator = self.aggregator[: config.MAX_AGGREGATOR_LENGTH]

        if self.provider and len(self.provider) > config.MAX_PROVIDER_LENGTH:
            config.print_truncate(
                "provider", self.source_id, self.provider, kind=self.kind
            )
            self.provider = self.provider[: config.MAX_PROVIDER_LENGTH]

        self._truncate_new_title()

        self.license and self.license.truncate_fields()

        super(TreeNode, self).truncate_fields()

    def sort_children(self, key=None, reverse=False):
        """
        Sort children of TreeNode
        :param key: A Function to execute to decide the order. Default None
        :param reverse: A Boolean. False will sort ascending, True will sort descending. False by default
        """
        # default natural sorting
        if not key:

            def convert(text):
                return int(text) if text.isdigit() else text.lower()

            def key(key):
                return [
                    convert(re.sub(r"[^A-Za-z0-9]+", "", c.replace("&", "and")))
                    for c in re.split("([0-9]+)", key.title)
                ]

        self.children = sorted(self.children, key=key, reverse=reverse)
        return self.children

    def to_dict(self):
        """to_dict: puts Topic or Content node data into the format that Kolibri Studio expects
        Args: None
        Returns: dict of channel data
        """
        return {
            "title": self.node_modifications.get("New Title") or self.title,
            "language": self.language,
            "description": self.node_modifications.get("New Description")
            or self.description,
            "node_id": self.get_node_id().hex,
            "content_id": self.get_content_id().hex,
            "source_domain": self.domain_ns.hex,
            "source_id": self.source_id,
            "author": self.author,
            "aggregator": self.aggregator,
            "provider": self.provider,
            "files": [
                f.to_dict() for f in self.files if f and f.filename
            ],  # Filter out failed downloads
            "tags": self._new_tags() or self.tags,
            "kind": self.kind,
            "license": None,
            "license_description": None,
            "copyright_holder": "",
            "questions": [],
            "extra_fields": json.dumps(self.extra_fields),
            "grade_levels": self.grade_levels,
            "resource_types": self.resource_types,
            "learning_activities": self.learning_activities,
            "accessibility_labels": self.accessibility_labels,
            "categories": self.categories,
            "learner_needs": self.learner_needs,
            "role": self.role,
        }

    def gather_ancestor_metadata(self):
        if not self.parent:
            raise InvalidNodeException(
                "Parent not found: cannot gather ancestor metadata if no parent exists"
            )
        metadata = self.parent.gather_ancestor_metadata()
        return self.get_metadata_dict(metadata)


class TopicNode(TreeNode):
    """Model representing topic nodes for organizing channel content.

    Topic nodes create the folder structure of a channel. When derive_thumbnail
    is True, generates a tiled thumbnail from descendant content nodes.

    See TreeNode and Node for inherited attributes.
    """

    kind = content_kinds.TOPIC

    def generate_thumbnail(self):
        """Generate a ``TiledThumbnailFile`` based on the descendants.
        Returns: a Thumbnail file or None.
        """
        from .files import TiledThumbnailFile

        return TiledThumbnailFile(self.get_non_topic_descendants())


class ContentNode(TreeNode):
    """Model representing content nodes (non-topic leaf nodes) in the channel's tree.

    Base model for different content kinds (video, audio, document, exercise, etc.).
    ContentNodes require a license.

    Attributes:
        uri (str): URI for the main file for this content node (optional)
        pipeline (FilePipeline): FilePipeline instance for handling uri processing (optional)
        context (dict): extra context passed to the pipeline when processing uri, e.g.
            {"subtitle_languages": ["en", "es"]} to also fetch YouTube subtitles (optional)

    See TreeNode and Node for inherited attributes.
    """

    required_presets = tuple()

    def __init__(
        self, source_id, title, license, uri=None, pipeline=None, context=None, **kwargs
    ):
        self.uri = uri
        self._pipeline = pipeline
        self.context = context or {}
        # Flag here to say that files haven't been processed.
        # Until files have been processed we can't be sure that the files are actually valid
        # for example, once we download a file we may discover it doesn't exist, that it's
        # actually a video not a PDF etc.
        self._files_processed = False
        super(ContentNode, self).__init__(source_id, title, license=license, **kwargs)

    @property
    def pipeline(self):
        if self._pipeline is None:
            return config.FILE_PIPELINE
        return self._pipeline

    def _str_metadata(self):
        if len(self.files) == 0 and self.uri:
            return "uri: {}".format(self.uri)
        return "{0} {1}".format(
            len(self.files), "file" if len(self.files) == 1 else "files"
        )

    def _validate_uri(self):
        try:
            should_handle = self.pipeline.should_handle(self.uri, self.context)
        except InvalidFileException:
            should_handle = False
        if not should_handle:
            raise InvalidNodeException(
                "Invalid node: pipeline cannot handle uri {}".format(self.uri)
            )

    def _drop_duplicate_subtitles(self):
        new_files = []
        language_codes_seen = set()
        for file in self.files:
            if (file.preset or file.default_preset) == format_presets.VIDEO_SUBTITLE:
                language_code = file.language
                if language_code not in language_codes_seen:
                    new_files.append(file)
                    if file.filename or not self._files_processed:
                        language_codes_seen.add(language_code)
                else:
                    file_info = getattr(file, "path", file.filename)
                    config.LOGGER.warning(
                        f"Skipping duplicate subs for {language_code} from {file_info}"
                    )
            else:
                new_files.append(file)
        self.files = new_files

    def _validate(self):
        """Validate the content node. Raises InvalidNodeException on failure; returns None."""
        # A node expanded into a folder has no files, license or uri of its own.
        # Typed nodes never expand (CustomNavigationNode is a TOPIC-kind leaf).
        if type(self).kind is None and self.kind == content_kinds.TOPIC:
            super(ContentNode, self)._validate()
            return
        self._drop_duplicate_subtitles()
        if self.kind == content_kinds.EXERCISE:
            self._validate_exercise()
        self._validate_values(self.license is None, "ContentNode must have a license")
        if self._files_processed:
            self._validate_values(self.kind is None, "No kind has been set")
            if self.required_presets:
                num_required_presets = 0
                for f in self.files:
                    num_required_presets += (
                        1
                        if (
                            any(
                                f.filename and f.get_preset() == preset
                                for preset in self.required_presets
                            )
                        )
                        else 0
                    )
                self._validate_values(
                    num_required_presets == 0,
                    f"No required format preset found out of {self.required_presets}",
                )
                self._validate_values(
                    num_required_presets > 1,
                    f"Multiple ({num_required_presets}) required presets found out of {self.required_presets}",
                )
            # We don't need files if we have questions
            if not self.questions:
                has_default_file = False
                for f in self.files:
                    # If files have failed to process, they will not have a filename set.
                    if not f.filename:
                        continue
                    preset = f.get_preset()
                    preset_obj = PRESET_LOOKUP[preset]
                    has_default_file = has_default_file or not preset_obj.supplementary
                self._validate_values(not has_default_file, "No default file")
        if self.uri:
            self._validate_uri()
        super(ContentNode, self)._validate()

    def process_exercise_data(self):
        mastery_model = self.extra_fields["mastery_model"]

        if mastery_model == exercises.M_OF_N:
            given = {}
            for key in ("m", "n"):
                if key in self.extra_fields:
                    try:
                        given[key] = int(self.extra_fields[key])
                    except (TypeError, ValueError, OverflowError):
                        self._validate_values(
                            True, f"{key.upper()} must be an integer coerceable value"
                        )
            default = max(min(5, len(self.questions)), 1)
            m_value = given.get("m") or given.get("n") or default
            n_value = given.get("n") or given.get("m") or default
        elif mastery_model == exercises.DO_ALL:
            m_value = n_value = max(len(self.questions), 1)
        elif mastery_model in FIXED_MASTERY_VALUES:
            m_value = n_value = FIXED_MASTERY_VALUES[mastery_model]
        else:
            m_value = n_value = None

        self.extra_fields = {**self.extra_fields, "m": m_value, "n": n_value}

    def _validate_exercise(self):
        """Validate the exercise. Raises InvalidNodeException on failure; returns None."""
        self._validate_values(
            not self.questions, "Exercise does not have any questions"
        )
        for q in self.questions:
            self._validate_question(q)
        mastery_model = self.extra_fields.get("mastery_model")
        self._validate_values(
            mastery_model not in MASTERY_MODELS,
            "Unrecognized mastery model {}".format(mastery_model),
        )
        self.process_exercise_data()

    # A leaf inherits the package's license as well as its language.
    INHERITED_METADATA_KEYS = ("language", "license")

    def _file_from_metadata(self, metadata):
        """Build a File from pipeline file metadata, inheriting the node's language.

        The pipeline's own language wins where it inferred one (e.g. a subtitle's).
        """
        return File(**{"language": self.language, **metadata})

    def add_metadata_content(self, metadata, inherited):
        """A leaf is backed by its own processed files and questions, not by descendants."""
        for file_metadata in metadata.get("files") or []:
            self.add_file(self._file_from_metadata(file_metadata))
        if metadata.get("questions"):
            self.questions = [
                QTIQuestion(
                    q["id"],
                    q["raw_data"],
                    files=[self._file_from_metadata(f) for f in q["files"]],
                )
                for q in metadata["questions"]
            ]
            self._merge_extra_fields(inherited.get("exercise_settings") or {})

    def _extracted_thumbnail(self, thumbnail_class, file):
        if not file.filename or file.error:
            return None
        source = (
            getattr(file, "path", None) or file.source_url or self.uri or file.filename
        )
        return thumbnail_class(
            source, storage_path=config.get_storage_path(file.filename)
        )

    def _process_uri(self):
        context = self.context
        if type(self).kind is not None:
            # A typed node cannot become a folder or change kind.
            context = {"preserve_kind": True, **context}
        options = self.extra_fields.get("options") or {}
        if options.get("entry"):
            context = {"entry": options["entry"], "explicit_entry": True, **context}
        try:
            file_metadata_list = run_once(
                (self._run_key, self.uri, id(self.pipeline), repr(context)),
                lambda: self._execute_pipeline(context),
            )
        except (InvalidFileException, ExpectedFileException) as e:
            config.LOGGER.error(f"Error processing path: {self.uri} with error: {e}")
            return str(e)
        content_metadata = {}
        file_metadata_dicts = []
        for file_metadata in file_metadata_list:
            metadata_dict = file_metadata.to_dict()
            if "content_node_metadata" in metadata_dict:
                content_metadata.update(metadata_dict.pop("content_node_metadata"))
            file_metadata_dicts.append(metadata_dict)
        # Children ⇒ this node is a decomposed subtree's folder; its files belong
        # to the leaves. Test children, not kind: the extract stage may have
        # overwritten kind.
        if content_metadata.get("children") is not None:
            self.expand_metadata_tree(content_metadata)
            return
        _require_presets(file_metadata_dicts)
        for metadata_dict in file_metadata_dicts:
            self.add_file(self._file_from_metadata(metadata_dict))
        if self.kind is not None:
            uri_kinds = {PRESET_LOOKUP[p].kind for p in self.required_presets} or {
                self.kind
            }
            inferred_kind = content_metadata.pop("kind", None)
            if inferred_kind and inferred_kind not in uri_kinds:
                raise InvalidNodeException(
                    f"Inferred kind {inferred_kind} is not one of {sorted(uri_kinds)}"
                )
        self.set_metadata(content_metadata)

    def _execute_pipeline(self, context):
        file_metadata_list = self.pipeline.execute(
            self.uri, context=context, skip_cache=config.UPDATE
        )
        processed = []
        for file_metadata in file_metadata_list:
            if file_metadata.error is None:
                processed.append(file_metadata)
            else:
                failed = File(
                    preset=file_metadata.preset,
                    language=file_metadata.language,
                    source_url=self.uri,
                )
                failed.node = self
                failed._record_failure(file_metadata.error)
        return processed

    def process_files(self):
        uri_error = self._process_uri() if self.uri else None
        filenames = super().process_files()
        # Now that we have set all the metadata, and files, we validate the node
        # again to ensure that the metadata is valid
        self._files_processed = True
        try:
            self.validate()
        except InvalidNodeException as e:
            # A failed file surfaces only as a missing kind or preset.
            sources = [(self.uri, uri_error)] + [(f, f.error) for f in self.files]
            errors = [f"{source}: {error}" for source, error in sources if error]
            if not errors:
                raise
            raise InvalidNodeException(", ".join([str(e), *errors])) from e
        return filenames

    def to_dict(self):
        """to_dict: puts data in format CC expects
        Args: None
        Returns: dict of channel data
        """
        # Get base dict from TreeNode
        data = super(ContentNode, self).to_dict()

        # Override/add ContentNode-specific fields
        data.update(
            {
                "license": self.license.license_id,
                "license_description": self.license.description,
                "copyright_holder": self.license.copyright_holder,
                "questions": [question.to_dict() for question in self.questions],
                "suggested_duration": self.suggested_duration,
            }
        )

        return data

    def set_metadata_from_ancestors(self):
        metadata = self.gather_ancestor_metadata()
        for field in metadata:
            setattr(self, field, metadata[field])


class VideoNode(ContentNode):
    """Model representing videos in channel

    Videos must be mp4 or webm format

    Attributes:
        derive_thumbnail (bool): set to generate thumbnail from video (optional)

    See ContentNode for inherited attributes.
    """

    kind = content_kinds.VIDEO
    required_presets = (format_presets.VIDEO_HIGH_RES, format_presets.VIDEO_LOW_RES)

    def generate_thumbnail(self):
        from .files import ExtractedVideoThumbnailFile
        from .files import VideoFile
        from .files import WebVideoFile

        video_files = [
            f
            for f in self.files
            if isinstance(f, VideoFile) or isinstance(f, WebVideoFile)
        ]
        if video_files:
            return self._extracted_thumbnail(
                ExtractedVideoThumbnailFile, video_files[0]
            )
        return None


class AudioNode(ContentNode):
    """Model representing audio content in channel

    Audio must be in mp3 format

    See ContentNode for inherited attributes.
    """

    kind = content_kinds.AUDIO
    required_presets = (format_presets.AUDIO,)


class DocumentNode(ContentNode):
    """Model representing documents in channel

    Documents must be in PDF, ePub, Bloom, or KPUB format

    Attributes:
        derive_thumbnail (bool): automatically generate thumbnail (optional)

    See ContentNode for inherited attributes.
    """

    kind = content_kinds.DOCUMENT
    required_presets = (
        format_presets.DOCUMENT,
        format_presets.EPUB,
        format_presets.BLOOMPUB,
        format_presets.KPUB_ZIP,
    )

    def generate_thumbnail(self):
        pdf_files = [f for f in self.files if f.get_preset() == format_presets.DOCUMENT]
        epub_files = [f for f in self.files if f.get_preset() == format_presets.EPUB]
        kpub_files = [
            f for f in self.files if f.get_preset() == format_presets.KPUB_ZIP
        ]
        if pdf_files:
            return self._extracted_thumbnail(ExtractedPdfThumbnailFile, pdf_files[0])
        elif epub_files:
            return self._extracted_thumbnail(ExtractedEPubThumbnailFile, epub_files[0])
        elif kpub_files:
            return self._extracted_thumbnail(ExtractedKPUBThumbnailFile, kpub_files[0])
        return None


def _require_presets(file_metadata_dicts):
    presetless = [
        metadata_dict.get("original_filename") or metadata_dict.get("filename")
        for metadata_dict in file_metadata_dicts
        if not metadata_dict.get("preset")
    ]
    if presetless:
        raise InvalidNodeException(
            f"No format preset inferred for {', '.join(presetless)}"
        )


def _exercise_settings(extra_fields):
    """The chef's exercise settings, which win over a decomposed package's defaults."""
    return {
        key: extra_fields[key] for key in EXERCISE_SETTING_KEYS if key in extra_fields
    }


class HTML5AppNode(ContentNode):
    """Model representing a zipped HTML5 application

    The zip file must either contain a file called index.html, which will be the first page loaded,
    or pass an entrypoint kwarg.
    All links (e.g. href and src) must be relative URLs, pointing to other files in the zip.

    Attributes:
        entrypoint (str): custom entry point file (optional, defaults to index.html)
        derive_thumbnail (bool): generate thumbnail from largest image inside zip (optional)

    See ContentNode for inherited attributes.
    """

    kind = content_kinds.HTML5
    required_presets = (format_presets.HTML5_ZIP,)

    def __init__(self, *args, entrypoint=None, **kwargs):
        super().__init__(*args, **kwargs)
        if entrypoint:
            self._merge_extra_fields({"options": {"entry": entrypoint}})

    def generate_thumbnail(self):
        html5_files = [
            f for f in self.files if f.get_preset() == format_presets.HTML5_ZIP
        ]
        if html5_files:
            return self._extracted_thumbnail(
                ExtractedHTMLZipThumbnailFile, html5_files[0]
            )
        else:
            return None


class H5PAppNode(ContentNode):
    """Model representing a H5P content nodes

    The .h5p file is self-contained and inlcuding media and javascript libs.

    See ContentNode for inherited attributes.
    """

    kind = content_kinds.H5P
    required_presets = (format_presets.H5P_ZIP,)


class ExerciseNode(ContentNode):
    """Model representing exercises in channel

    Exercises are sets of questions to assess learners'
    understanding of the content

    Attributes:
        questions ([<Question>]): list of question objects for node (optional)
        exercise_data ({mastery_model:str, randomize:bool, m:int, n:int}): data on mastery requirements (optional)
        question_objectives (dict): mapping of assessment_id to list of LearningObjective

    See ContentNode for inherited attributes.
    """

    kind = content_kinds.EXERCISE
    _allows_questions = True

    def __init__(self, *args, questions=None, exercise_data=None, **kwargs):
        self.questions = questions or []
        self.question_objectives = {}

        # Set mastery model defaults if none provided
        if not exercise_data:
            exercise_data = {}
        if isinstance(exercise_data, str):
            exercise_data = {"mastery_model": exercise_data}

        exercise_data.update(
            {
                "mastery_model": exercise_data.get("mastery_model", exercises.M_OF_N),
                "randomize": exercise_data.get("randomize", True),
            }
        )

        super(ExerciseNode, self).__init__(*args, extra_fields=exercise_data, **kwargs)

    def _str_metadata(self):
        return "{0} {1}".format(
            len(self.questions), "question" if len(self.questions) == 1 else "questions"
        )

    def add_question(self, question, learning_objectives=None):
        """add_question: adds question to question list
        Args:
            question: question to add to list
            learning_objectives: list of LearningObjective instances the question
                covers, all assigned to the lesson containing the exercise (optional)
        Returns: None
        """
        if learning_objectives is not None:
            try:
                self._validate_learning_objectives(learning_objectives)
            except InvalidNodeException as e:
                raise InvalidNodeException(f"{self}: {e}") from e
            self.question_objectives[question.assessment_id] = learning_objectives
        self.questions += [question]

    def get_tagged_questions(self):
        """Returns: list of (question, learning_objectives) tuples, without untagged questions"""
        return [
            (q, self.question_objectives[q.assessment_id])
            for q in self.questions
            if q.assessment_id in self.question_objectives
        ]

    def _validate(self):
        super()._validate()
        self._validate_question_objectives()

    def _validate_question_objectives(self):
        tagged_questions = self.get_tagged_questions()
        if not tagged_questions:
            return
        lesson = self.parent
        self._validate_values(
            not isinstance(lesson, LessonNode)
            or not isinstance(lesson.parent, UnitNode),
            "An exercise with tagged questions must be in a lesson inside a unit",
        )
        lesson_los = {
            lo.id for lo in lesson.parent.lesson_objectives.get(lesson.source_id, [])
        }
        for question, los in tagged_questions:
            for lo in los:
                self._validate_values(
                    lo.id not in lesson_los,
                    f"question {question.source_id}: learning objective '{lo.text}' "
                    f"is not assigned to lesson {lesson.source_id}",
                )

    def process_files(self):
        """Goes through question fields and replaces image strings
        Returns: content-hash based filenames of all the required image files
        """
        config.LOGGER.info(
            "\t*** Processing images for exercise: {}".format(self.title)
        )
        downloaded = super(ExerciseNode, self).process_files()
        self.questions = [q.copy() for q in self.questions]
        for question in self.questions:
            downloaded += question.process_question()

        config.LOGGER.info("\t*** Images for {} have been processed".format(self.title))
        return downloaded


class CustomNavigationNode(ContentNode):
    kind = content_kinds.TOPIC
    required_presets = (format_presets.HTML5_ZIP,)

    def __init__(self, *args, entrypoint=None, **kwargs):
        super(CustomNavigationNode, self).__init__(*args, **kwargs)
        options = {"modality": modalities.CUSTOM_NAVIGATION}
        if entrypoint:
            options["entry"] = entrypoint
        self._merge_extra_fields({"options": options})

    def generate_thumbnail(self):
        html5_files = [
            f for f in self.files if f.get_preset() == format_presets.HTML5_ZIP
        ]
        if html5_files:
            return self._extracted_thumbnail(
                ExtractedHTMLZipThumbnailFile, html5_files[0]
            )
        else:
            return None


class CustomNavigationChannelNode(ChannelNode):
    required_presets = (format_presets.HTML5_ZIP,)

    def __init__(self, *args, entrypoint=None, **kwargs):
        super(CustomNavigationChannelNode, self).__init__(*args, **kwargs)
        options = {"modality": modalities.CUSTOM_NAVIGATION}
        if entrypoint:
            options["entry"] = entrypoint
        self._merge_extra_fields({"options": options})


class PracticeQuizNode(ExerciseNode):
    """
    Node class for creating Practice Quizzes that are exercises under the hood but
    are displayed as Practice Quizzes in Kolibri.
    """

    def __init__(self, *args, **kwargs):
        super(PracticeQuizNode, self).__init__(*args, **kwargs)
        self._merge_extra_fields({"options": {"modality": modalities.QUIZ}})


class StudioContentNode(TreeNode):
    """
    Node class for creating content nodes in the channel that are imported from
    existing nodes in another channel on Studio.

    Notes:
    - Your account must have read permissions for the target node.
    - You must specify the source_channel_id, and at least one of source_node_id or source_content_id.
    - If you specify both source_node_id and source_content_id, the source_node_id will be used,
      and it will fallback to looking up by source_content_id if source_node_id is not found.
    """

    kind = "remotecontent"

    ALLOWED_OVERRIDES = [
        "title",
        "description",
        "aggregator",
        "provider",
        "tags",
        "grade_levels",
        "resource_types",
        "learning_activities",
        "accessibility_labels",
        "categories",
        "learner_needs",
        "role",
        "thumbnail",
        "extra_fields",
        "suggested_duration",
    ]

    def __init__(
        self, source_channel_id, source_node_id=None, source_content_id=None, **kwargs
    ):
        self.source_channel_id = (
            source_channel_id if is_valid_uuid_string(source_channel_id) else None
        )
        self.source_node_id = (
            source_node_id if is_valid_uuid_string(source_node_id) else None
        )
        self.source_content_id = (
            source_content_id if is_valid_uuid_string(source_content_id) else None
        )
        self.overrides = kwargs.copy()
        overriden_title = kwargs.pop("title", "<title from remote>")
        super(StudioContentNode, self).__init__(
            source_node_id or source_content_id, overriden_title, **kwargs
        )

    def _validate(self):
        if not self.source_channel_id:
            raise InvalidNodeException(
                "Invalid node: source_channel_id must be specified, and be a valid UUID string."
            )
        if not self.source_node_id and not self.source_content_id:
            raise InvalidNodeException(
                "Invalid node: at least one of source_node_id or source_content_id must be specified, and be a valid UUID string."
            )
        for key in self.overrides:
            if key not in self.ALLOWED_OVERRIDES:
                raise InvalidNodeException(
                    "Invalid node: '{}' cannot be overriden on a StudioContentNode.".format(
                        key
                    )
                )
        super(StudioContentNode, self)._validate()

    def _truncate_new_title(self):
        pass

    def validate_new_tags(self):
        pass

    def to_dict(self):
        data = {
            "node_id": self.get_node_id().hex if self.parent else "",
            "source_channel_id": self.source_channel_id,
            "source_node_id": self.source_node_id,
            "source_content_id": self.source_content_id,
        }
        if "thumbnail" in self.overrides:
            self.overrides["files"] = [
                f.to_dict() for f in self.files if f and f.filename
            ]
            del self.overrides["thumbnail"]
        data.update(self.overrides)
        for field in ("title", "tags", *METADATA_LABEL_CHOICES):
            if self.overrides.get(field) is not None:
                data[field] = getattr(self, field)
        return data


# add alias for back-compatibility
RemoteContentNode = StudioContentNode


class _CurriculumNode(TopicNode):
    """
    Internal base class for curriculum-structured topic nodes (Course, Unit, Lesson).

    Provides common functionality for setting modality and validating child types.
    Not intended to be instantiated directly.

    Attributes:
        MODALITY: The modality constant from le_utils.constants.modalities
        CHILD_CLASS: The allowed child node class
    """

    MODALITY = None  # Subclasses must define
    CHILD_CLASS = None  # Subclasses must define

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._merge_extra_fields({"options": {"modality": self.MODALITY}})

    def _validate_child(self, node):
        """Validate that node is an instance of the allowed child class."""
        if not isinstance(node, self.CHILD_CLASS):
            raise InvalidNodeException(
                f"{self.__class__.__name__} can only have {self.CHILD_CLASS.__name__} children"
            )

    def add_child(self, node):
        """Add a child node after validating its type."""
        self._validate_child(node)
        super().add_child(node)


class LessonNode(_CurriculumNode):
    """
    Topic node representing a lesson within a unit.

    Lessons can only contain resource nodes (ContentNode subclasses like
    VideoNode, DocumentNode, etc.), not other topic nodes.

    Attributes:
        source_id (str): lesson's original id
        title (str): lesson's title
        description (str): description of lesson (optional)
        thumbnail (str): local path or url to thumbnail image (optional)
    """

    MODALITY = modalities.LESSON
    CHILD_CLASS = ContentNode


class UnitNode(_CurriculumNode):
    """
    Topic node representing a unit within a course.

    Units can only contain LessonNodes as children. Units also manage
    pre/post test questions and learning objectives.

    Attributes:
        source_id (str): unit's original id
        title (str): unit's title
        description (str): description of unit (optional)
        thumbnail (str): local path or url to thumbnail image (optional)
        test_questions (list): list of (question, variant, learning_objectives) tuples
        lesson_objectives (dict): mapping of source_id to list of LearningObjective
    """

    MODALITY = modalities.UNIT
    CHILD_CLASS = LessonNode
    _allows_questions = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.test_questions = []  # List of (question, variant, [LOs])
        self.lesson_objectives = {}  # {source_id: [LOs]}

    def add_child(self, node, learning_objectives):
        """
        Add a LessonNode with its associated learning objectives.

        Note: this intentionally has a different signature from
        _CurriculumNode.add_child(node) — learning_objectives is required.
        This is safe because add_child is only called during channel
        construction by chef code, never by internal tree-walking code.

        Args:
            node: LessonNode to add
            learning_objectives: List of LearningObjective instances
        """
        self._validate_learning_objectives(learning_objectives)
        if node.source_id in self.lesson_objectives:
            raise InvalidNodeException(
                f"Duplicate source_id '{node.source_id}' in {self.__class__.__name__}"
            )
        self.lesson_objectives[node.source_id] = learning_objectives
        super().add_child(node)

    def add_question(self, question, variant, learning_objectives):
        """
        Add a pre/post test question.

        Args:
            question: Question instance (same types as ExerciseNode)
            variant: VARIANT_A or VARIANT_B
            learning_objectives: List of LearningObjective instances
        """
        if variant not in (VARIANT_A, VARIANT_B):
            raise InvalidNodeException("variant must be VARIANT_A or VARIANT_B")
        self._validate_learning_objectives(learning_objectives)
        self.test_questions.append((question, variant, learning_objectives))

    def get_questions(self):
        return [q for q, _, _ in self.test_questions]

    def truncate_fields(self):
        super().truncate_fields()
        self.lesson_objectives = {
            source_id[: config.MAX_SOURCE_ID_LENGTH]: los
            for source_id, los in self.lesson_objectives.items()
        }

    def process_files(self):
        downloaded = super().process_files()
        self.test_questions = [
            (q.copy(), variant, los) for q, variant, los in self.test_questions
        ]
        for question in self.get_questions():
            downloaded += question.process_question()
        return downloaded

    def _validate(self):
        """Validate the unit including question balance and LO matching."""
        # Single pass: validate questions and partition by variant
        variant_a = []
        variant_b = []
        for question, variant, los in self.test_questions:
            self._validate_question(question)
            if variant == VARIANT_A:
                variant_a.append((question, los))
            else:
                variant_b.append((question, los))

        # Minimum 2 questions per variant
        self._validate_values(
            len(variant_a) < 2, "Must have at least 2 VARIANT_A questions"
        )
        self._validate_values(
            len(variant_b) < 2, "Must have at least 2 VARIANT_B questions"
        )

        # Equal total counts
        self._validate_values(
            len(variant_a) != len(variant_b),
            "VARIANT_A and VARIANT_B must have equal question counts",
        )

        # LO sets must match
        lesson_los = {lo.id for los in self.lesson_objectives.values() for lo in los}
        question_los = {lo.id for _, los in variant_a + variant_b for lo in los}
        self._validate_values(
            lesson_los != question_los,
            "Learning objectives on lessons must match those on questions",
        )

        # Each LO equally represented across variants and across LOs
        lo_totals = {}
        for lo_id in lesson_los:
            a_count = sum(
                1 for _, los in variant_a if any(lo.id == lo_id for lo in los)
            )
            b_count = sum(
                1 for _, los in variant_b if any(lo.id == lo_id for lo in los)
            )
            self._validate_values(
                a_count != b_count,
                "Learning objective must have equal questions in each variant",
            )
            lo_totals[lo_id] = a_count + b_count

        # Each LO must have the same total number of questions
        if lo_totals:
            expected = next(iter(lo_totals.values()))
            self._validate_values(
                any(c != expected for c in lo_totals.values()),
                "Each learning objective must have the same total number of questions",
            )

        super()._validate()

    def _get_mastery_criteria(self):
        """Build mastery criteria dict for pre/post test."""
        all_ids = [q.assessment_id for q, _, _ in self.test_questions]
        a_ids = [q.assessment_id for q, v, _ in self.test_questions if v == VARIANT_A]
        b_ids = [q.assessment_id for q, v, _ in self.test_questions if v == VARIANT_B]

        return {
            "mastery_model": mastery_criteria.PRE_POST_TEST,
            "pre_post_test": {
                "assessment_item_ids": all_ids,
                "version_a_item_ids": a_ids,
                "version_b_item_ids": b_ids,
            },
        }

    def _get_learning_objectives_data(self):
        """Build learning objectives structure per le_utils schema."""
        # Collect unique LOs from lesson_objectives
        # (validation guarantees match with questions)
        all_los = {lo.id: lo for los in self.lesson_objectives.values() for lo in los}

        data = {
            "learning_objectives": [lo.to_dict() for lo in all_los.values()],
            "assessment_objectives": {
                q.assessment_id: [lo.id for lo in los]
                for q, _, los in self.test_questions
            },
            "lesson_objectives": {
                child.get_node_id().hex: [
                    lo.id for lo in self.lesson_objectives[child.source_id]
                ]
                for child in self.children
                if child.source_id in self.lesson_objectives
            },
        }
        exercise_objectives = self._get_exercise_objectives()
        if exercise_objectives:
            data["exercise_objectives"] = exercise_objectives
        return data

    def _get_exercise_objectives(self):
        exercise_objectives = {}
        for lesson in self.children:
            for exercise in lesson.children:
                if not isinstance(exercise, ExerciseNode) or not exercise.valid:
                    continue
                question_objectives = {
                    q.assessment_id: [lo.id for lo in los]
                    for q, los in exercise.get_tagged_questions()
                }
                if question_objectives:
                    exercise_objectives[exercise.get_node_id().hex] = (
                        question_objectives
                    )
        return exercise_objectives

    def to_dict(self):
        """Serialize UnitNode including mastery model and learning objectives in options."""
        result = super().to_dict()

        # Parse extra_fields, add mastery model and learning objectives to options
        extra_fields = json.loads(result["extra_fields"])
        extra_fields["options"]["completion_criteria"] = {
            "model": completion_criteria.MASTERY,
            "threshold": self._get_mastery_criteria(),
        }
        extra_fields["options"].update(self._get_learning_objectives_data())
        result["extra_fields"] = json.dumps(extra_fields)

        # Serialize test questions
        result["questions"] = [q.to_dict() for q in self.get_questions()]

        return result


class CourseNode(_CurriculumNode):
    """
    Topic node representing a course.

    Courses can only contain UnitNodes as children.

    Attributes:
        source_id (str): course's original id
        title (str): course's title
        description (str): description of course (optional)
        thumbnail (str): local path or url to thumbnail image (optional)
    """

    MODALITY = modalities.COURSE
    CHILD_CLASS = UnitNode
