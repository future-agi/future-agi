"""Skills wire contracts, shared by runtime validation and OpenAPI generation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import cache

from django.conf import settings
from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers as s

from model_hub.services.skills_hub import limits
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.file_refs import (
    check_item_shape,
    file_refs_enabled,
    is_sha256,
)
from model_hub.services.skills_hub.resolve import MANIFEST_PAGE_SIZE
from model_hub.services.skills_hub.usage import fetches_7d_map
from model_hub.services.skills_hub.v11.principals import (
    principal_from_request,
    require_scope_access,
    require_skill_admin,
)
from tfc.utils.api_serializers import ManagementAPIErrorResponseSerializer


class HubSerializer(s.Serializer):
    """Namespace OpenAPI definitions without changing public wire field names."""

    Meta: type

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if "Meta" not in cls.__dict__:
            cls.Meta = type("Meta", (), {"ref_name": f"SkillsHub{cls.__name__}"})


class EmptyRequest(HubSerializer):
    pass


class FileText(s.CharField):
    """Keep file bytes intact; the domain checker reports invalid text and paths."""

    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return data

    def run_validators(self, value):
        # NUL and control characters must become file_not_text/path_invalid checks,
        # rather than an unrelated DRF validation code. Draft storage rechecks too.
        return None


class FileInput(HubSerializer):
    path = FileText(trim_whitespace=False, allow_blank=True)
    content = FileText(trim_whitespace=False, allow_blank=True)


class PushFileInput(HubSerializer):
    """A pushed file: its content, or the hash of bytes the skill already holds.

    Send exactly one of content and sha256. Only publish by name accepts sha256,
    and SKILL.md is always sent as content. Every other route keeps FileInput.
    """

    path = FileText(trim_whitespace=False, allow_blank=True)
    content = FileText(trim_whitespace=False, allow_blank=True, required=False)
    sha256 = FileText(
        trim_whitespace=False,
        allow_blank=True,
        required=False,
        help_text=(
            "Bare 64-character lowercase hex SHA-256 of the file content, as a "
            "manifest lists it. Names a file that an earlier published version of "
            "this skill holds; send it instead of content, never with it."
        ),
    )

    def to_internal_value(self, data):
        if isinstance(data, Mapping) and "sha256" in data:
            if not file_refs_enabled():
                if "content" in data:
                    # References off: the item contract is the one before they
                    # existed. A manifest lists a hash next to each file's
                    # content, so a client may send both, with any value; the
                    # hash was always ignored.
                    data = {k: v for k, v in data.items() if k != "sha256"}
            elif not isinstance(data["sha256"], str):
                # Not a hash at all. Name it as a bad file item, as a malformed
                # string is named, rather than as a field type error.
                check_item_shape(data)
        return super().to_internal_value(data)

    def validate(self, attrs):
        # Without references an item with neither field keeps its old error; a
        # hash-only item falls through and is refused as file_refs_disabled.
        if not file_refs_enabled() and "content" not in attrs and "sha256" not in attrs:
            raise s.ValidationError(
                {"content": [s.Field.default_error_messages["required"]]}
            )
        check_item_shape(attrs)
        return attrs


class CreateSkillRequest(HubSerializer):
    name = s.RegexField(limits.NAME_RE, max_length=limits.MAX_NAME)
    description = s.CharField(max_length=limits.MAX_DESCRIPTION)
    tags = s.ListField(
        child=s.RegexField(limits.TAG_RE), max_length=limits.MAX_TAGS, default=list
    )
    template_id = s.CharField(required=False)


class TagsRequest(HubSerializer):
    tags = s.ListField(child=s.RegexField(limits.TAG_RE), max_length=limits.MAX_TAGS)


class ChecksRequest(HubSerializer):
    files = FileInput(many=True)
    name = s.CharField(required=False)


class ReleaseRequest(HubSerializer):
    expected_digest = s.RegexField(r"^sha256:[0-9a-f]{64}$", required=False)
    expected_release_revision = s.IntegerField(min_value=0, required=False)
    evidence_run_id = s.UUIDField(required=False)


class ArchiveRequest(HubSerializer):
    expected_release_revision = s.IntegerField(min_value=0, required=False)


class PublishOptions(ReleaseRequest):
    note = s.CharField(max_length=limits.MAX_NOTE, allow_blank=True, required=False)
    labels = s.ListField(
        child=s.RegexField(limits.LABEL_RE), max_length=limits.MAX_LABELS, default=list
    )
    acknowledge_warnings = s.BooleanField(default=False)
    force = s.BooleanField(default=False)


class StrictBoolean(s.BooleanField):
    """Accept only a JSON true or false; never coerce 0, 1 or strings."""

    def to_internal_value(self, data):
        if type(data) is not bool:
            self.fail("invalid", input=data)
        return data


class PushRequest(ReleaseRequest):
    # Each item is {path, content}, or {path, sha256} for a file the skill holds.
    files = PushFileInput(many=True)
    note = s.CharField(max_length=limits.MAX_NOTE, allow_blank=True, default="")
    labels = s.ListField(
        child=s.RegexField(limits.LABEL_RE), max_length=limits.MAX_LABELS, default=list
    )
    # Omitted tags keep the skill's current tags; only a supplied list replaces them.
    tags = s.ListField(
        child=s.RegexField(limits.TAG_RE), max_length=limits.MAX_TAGS, required=False
    )
    acknowledge_warnings = s.BooleanField(default=False)
    # Optional compare-and-swap on the published head, unlike expected_digest
    # (the candidate). Omitted skips the check; null requires no published version.
    # Version numbers restart when a name is archived and reused: send the digest
    # with the version so the check also binds the content that was pulled.
    expected_head_version = s.IntegerField(min_value=1, allow_null=True, required=False)
    expected_head_digest = s.RegexField(
        r"^sha256:[0-9a-f]{64}$", allow_null=True, required=False
    )
    # True runs every pre-write check and returns a PushPreview; nothing is written.
    # Only a JSON boolean is accepted: a coerced false-like value such as 0 or
    # "off" would otherwise turn a requested dry run into a real publish.
    dry_run = StrictBoolean(default=False)


class PublishVersionRequest(PublishOptions):
    files = FileInput(many=True)
    base_version = s.IntegerField(min_value=1, allow_null=True, default=None)
    note = s.CharField(max_length=limits.MAX_NOTE, allow_blank=True, default="")


class PublishDraftRequest(PublishOptions):
    class Meta:
        # Preserve the existing draft-publish contract name when extending it.
        ref_name = "SkillsHubPublishOptions"

    revision = s.IntegerField(required=False)


class DraftRequest(HubSerializer):
    files = FileInput(many=True)
    note = s.CharField(max_length=limits.MAX_NOTE, allow_blank=True, default="")
    base_version = s.IntegerField(min_value=1, allow_null=True)
    revision = s.IntegerField(min_value=0)


class DiscardDraftQuery(HubSerializer):
    # Same compare-and-swap as a save: zero means "I hold no live draft".
    revision = s.IntegerField(min_value=0)


class RestoreRequest(HubSerializer):
    note = s.CharField(max_length=limits.MAX_NOTE, allow_blank=True, default="")


class RemoveLabelRequest(ArchiveRequest):
    expected_version = s.IntegerField(min_value=1, allow_null=True, required=False)


class SetLabelRequest(RemoveLabelRequest, ReleaseRequest):
    version = s.IntegerField(min_value=1)
    note = s.CharField(max_length=500, allow_blank=True, default="")
    require_note_without_evidence = s.BooleanField(default=False, required=False)


class SetVersionLabelsRequest(HubSerializer):
    labels = s.ListField(
        child=s.RegexField(limits.LABEL_RE),
        max_length=limits.MAX_LABELS,
        allow_empty=True,
        help_text="The complete list of labels this version should have.",
    )
    expected_release_revision = s.IntegerField(min_value=0)
    expected_digest = s.RegexField(r"^sha256:[0-9a-f]{64}$", required=False)
    note = s.CharField(max_length=500, allow_blank=True, default="")


class PageQuery(HubSerializer):
    page = s.IntegerField(min_value=1, default=1)
    page_size = s.IntegerField(
        min_value=1, max_value=limits.MAX_PAGE_SIZE, default=limits.DEFAULT_PAGE_SIZE
    )


class OneOrMany(s.ListField):
    """A query value sent once or as repeated keys, such as ?tag=a&tag=b.

    A bare string, such as an MCP {"tag": "approved"}, becomes a one-item list.
    The OpenAPI declares repeated keys (collectionFormat multi), as simulate's
    OneOrManyField does for GET /agent-definitions/.
    """

    swagger_collection_format = "multi"

    def to_internal_value(self, data):
        if isinstance(data, str):
            data = [data]
        return super().to_internal_value(data)


def _distinct_values(values):
    """Drop repeats and blanks; a blank value filters nothing, as before."""
    return list(dict.fromkeys(value for value in values if value))


class LibraryQuery(PageQuery):
    search = s.CharField(required=False, allow_blank=True)
    tag = OneOrMany(
        child=s.CharField(allow_blank=True),
        max_length=limits.MAX_TAGS,
        required=False,
        help_text="One tag or several (repeated query key or a list); any matches.",
    )
    label = OneOrMany(  # type: ignore[assignment]
        child=s.CharField(allow_blank=True),
        max_length=limits.MAX_LABELS,
        required=False,
        help_text="One label or several (repeated query key or a list); any matches.",
    )
    sort = s.ChoiceField(choices=["updated", "name", "created"], default="updated")
    order = s.ChoiceField(choices=["asc", "desc"], default="desc")

    def validate_tag(self, value):
        return _distinct_values(value)

    def validate_label(self, value):
        return _distinct_values(value)


FRONTMATTER_VALUE_OPS = {
    "equals",
    "contains",
    "starts_with",
    "ends_with",
    "not_equals",
    "not_contains",
}
FRONTMATTER_PRESENCE_OPS = {"is_set", "is_not_set"}


class ContentSearchText(s.CharField):
    def to_internal_value(self, data):
        try:
            return limits.clean_content_query(data)
        except ValueError as exc:
            raise s.ValidationError(str(exc)) from exc


class SkillLibraryQuery(LibraryQuery):
    """Skill-only filters; agent contexts share LibraryQuery but have no frontmatter."""

    content_search = ContentSearchText(
        min_length=limits.MIN_CONTENT_QUERY,
        max_length=limits.MAX_CONTENT_QUERY,
        required=False,
        help_text="Literal text in eligible latest-version files. Narrow large searches with other filters.",
    )
    latest_test_failed = s.BooleanField(required=False)
    no_runtime_load_days = s.IntegerField(
        min_value=1,
        max_value=30,
        required=False,
        help_text="Recording-capable published skills with no verified load in the preceding N days.",
    )
    regressed_after_last_label_move = s.BooleanField(required=False)
    used_by_agent_id = s.UUIDField(required=False)

    frontmatter_key = s.RegexField(
        limits.FRONTMATTER_KEY_RE,
        max_length=limits.MAX_FRONTMATTER_KEY,
        required=False,
        allow_blank=True,
        help_text=(
            "SKILL.md frontmatter key in the latest version. Use dots for nested "
            "keys, such as metadata.owner: up to 4 segments of letters, digits, "
            "_ or -."
        ),
    )
    frontmatter_op = s.ChoiceField(
        choices=[
            "equals",
            "contains",
            "starts_with",
            "ends_with",
            "is_set",
            "not_equals",
            "not_contains",
            "is_not_set",
        ],
        required=False,
        help_text=(
            "How frontmatter_key is matched; defaults to equals. Contains, prefix "
            "and suffix matches ignore case. not_equals and not_contains also match skills whose latest "
            "frontmatter lacks the key. Skills without a published version never "
            "match."
        ),
    )
    frontmatter_value = s.CharField(
        max_length=limits.MAX_FRONTMATTER_VALUE,
        required=False,
        allow_blank=True,
        help_text=(
            "Value for a text match; omit it for is_set "
            "and is_not_set. Non-text values compare by their JSON text."
        ),
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # DRF treats an explicitly empty optional HTML query parameter as
        # omitted. Evidence selectors must not silently broaden such a query.
        for field in (
            "content_search",
            "used_by_agent_id",
            "no_runtime_load_days",
            "latest_test_failed",
            "regressed_after_last_label_move",
        ):
            if field in self.initial_data and self.initial_data[field] == "":
                raise s.ValidationError({field: "Enter a value or omit this filter."})
        # The regression check reads the last move of one label.
        if (
            attrs.get("regressed_after_last_label_move")
            and len(attrs.get("label", [])) > 1
        ):
            raise s.ValidationError(
                {"label": "Choose one label to check for regressions."}
            )
        for field in ("frontmatter_key", "frontmatter_value"):
            if attrs.get(field) == "":
                attrs.pop(field)
        if "frontmatter_key" not in attrs:
            if "frontmatter_op" in attrs or "frontmatter_value" in attrs:
                raise s.ValidationError(
                    {"frontmatter_key": "Choose a frontmatter key to filter by."}
                )
            return attrs
        op = attrs.get("frontmatter_op", "equals")
        if op in FRONTMATTER_VALUE_OPS and "frontmatter_value" not in attrs:
            raise s.ValidationError(
                {"frontmatter_value": "Enter a value for this frontmatter match."}
            )
        if op in FRONTMATTER_PRESENCE_OPS and "frontmatter_value" in attrs:
            raise s.ValidationError(
                {"frontmatter_value": "Leave the value empty for presence matches."}
            )
        return attrs


class SkillLibrarySearchRequest(SkillLibraryQuery):
    """POST /model-hub/skills/search/ body: the library query with typed text."""


class SelectorQuery(HubSerializer):
    label = s.CharField(required=False)  # type: ignore[assignment]  # DRF removes field declarations.
    version = s.IntegerField(min_value=1, required=False)

    def validate(self, attrs):
        if "label" in attrs and "version" in attrs:
            raise s.ValidationError("Choose a label or a version, not both.")
        return attrs


class ResolveQuery(SelectorQuery):
    name = s.CharField()
    include_content = s.BooleanField(default=False)
    file_offset = s.IntegerField(
        min_value=0,
        max_value=limits.STORED_MAX_FILES,
        default=0,
        help_text="Zero-based file offset. Pin version when following next_file_offset.",
    )
    file_limit = s.IntegerField(
        min_value=1,
        max_value=MANIFEST_PAGE_SIZE,
        required=False,
        help_text="Files per manifest page (1–25). REST defaults to all files; MCP defaults to 25.",
    )


class DownloadQuery(SelectorQuery):
    names = s.CharField(required=False)
    tag = s.CharField(required=False)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        names = list(dict.fromkeys(filter(None, attrs.get("names", "").split(","))))
        if not names and not attrs.get("tag"):
            raise s.ValidationError("Choose skill names or a tag.")
        if len(names) > limits.MAX_DOWNLOAD_SKILLS:
            raise SkillsHubError(
                "payload_too_large",
                f"Download up to {limits.MAX_DOWNLOAD_SKILLS} skills at a time.",
                status=413,
            )
        if "version" in attrs and (len(names) != 1 or attrs.get("tag")):
            raise s.ValidationError(
                "A pinned version requires exactly one name and no tag."
            )
        return attrs


class FileQuery(HubSerializer):
    path = s.CharField(trim_whitespace=False)
    offset = s.IntegerField(min_value=0, default=0)
    max_bytes = s.IntegerField(
        min_value=1,
        max_value=limits.MAX_CHUNK_BYTES,
        default=limits.DEFAULT_CHUNK_BYTES,
    )


class FilesByHashQuery(HubSerializer):
    hashes = s.CharField(
        help_text=(
            "Comma-separated SHA-256 hashes of files in this version: 1 to "
            f"{MANIFEST_PAGE_SIZE}, each 64 lowercase hex characters, as a manifest "
            "lists them. Repeated hashes count once."
        )
    )

    def validate_hashes(self, value: str) -> list[str]:
        hashes = list(dict.fromkeys(value.split(",")))
        if len(hashes) > MANIFEST_PAGE_SIZE or not all(map(is_sha256, hashes)):
            raise s.ValidationError(
                f"Send 1 to {MANIFEST_PAGE_SIZE} comma-separated lowercase hex "
                "SHA-256 hashes."
            )
        return hashes


class CompareQuery(HubSerializer):
    # 'from' is a Python keyword, not a different wire field.
    def get_fields(self):
        return {
            "from": s.RegexField(r"^(draft|[1-9][0-9]*)$"),
            "to": s.RegexField(r"^(draft|[1-9][0-9]*)$"),
        }


class HistoryQuery(PageQuery):
    label = s.CharField(required=False)  # type: ignore[assignment]  # DRF removes field declarations.


class UsageQuery(HubSerializer):
    days = s.ChoiceField(choices=[7, 30, 90], default=7)
    # One fetch read for both resource kinds (SKILL-TRACES §7.4, §16 UXF-07):
    # an agent context names its kind here instead of gaining its own route.
    kind = s.ChoiceField(choices=["skill", "agent_context"], default="skill")


class UploadFilesField(s.FileField):
    """Multipart repeats the `files` part; Swagger 2 describes the part once."""

    def get_value(self, dictionary):
        return (
            dictionary.getlist(self.field_name)
            if hasattr(dictionary, "getlist")
            else dictionary.get(self.field_name, s.empty)
        )

    def to_internal_value(self, data):
        if not isinstance(data, list) or not data:
            raise s.ValidationError("Upload at least one file.")
        return [super(UploadFilesField, self).to_internal_value(item) for item in data]


class ImportPreviewRequest(HubSerializer):
    files = UploadFilesField(
        allow_empty_file=True,
        help_text="Repeat this multipart part for each file. Filename is its relative POSIX path.",
    )


class ImportRequest(ImportPreviewRequest):
    selected = s.CharField(help_text="JSON array of bundle keys returned by preview.")
    labels = s.CharField(default="[]", help_text="JSON array of labels to move.")
    acknowledge_warnings = s.BooleanField(default=False)

    expected_release_revisions = s.CharField(
        default="{}",
        help_text="JSON object mapping preview bundle keys to reviewed release revisions.",
    )

    acknowledged_omissions = s.CharField(
        default="{}",
        max_length=100000,
        help_text="JSON object mapping bundle keys to the exact reviewed omitted path/reason pairs. Required to import a supported subset.",
    )

    def validate_acknowledged_omissions(self, value):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError) as exc:
            raise s.ValidationError("Use a JSON object of omission lists.") from exc
        if not isinstance(parsed, dict) or len(parsed) > limits.MAX_IMPORT_SKILLS:
            raise s.ValidationError("Use a bounded object of omission lists.")
        for key, rows in parsed.items():
            if (
                not isinstance(key, str)
                or not isinstance(rows, list)
                or len(rows) > limits.MAX_ZIP_ENTRIES
            ):
                raise s.ValidationError("Use a bounded list for each bundle key.")
            if any(
                not isinstance(row, dict)
                or set(row) != {"path", "reason"}
                or not all(isinstance(item, str) for item in row.values())
                for row in rows
            ):
                raise s.ValidationError(
                    "Each omission needs its exact path and reason."
                )
        return parsed

    def validate(self, attrs):
        try:
            revisions = json.loads(attrs["expected_release_revisions"])
        except (ValueError, TypeError) as exc:
            raise s.ValidationError(
                {"expected_release_revisions": "Use a JSON object of revisions."}
            ) from exc
        if (
            not isinstance(revisions, dict)
            or len(revisions) > limits.MAX_IMPORT_SKILLS
            or any(
                not isinstance(key, str) or type(value) is not int or value < 0
                for key, value in revisions.items()
            )
        ):
            raise s.ValidationError(
                {
                    "expected_release_revisions": "Use a JSON object of nonnegative revisions."
                }
            )
        attrs["expected_release_revisions"] = revisions
        for field in ("selected", "labels"):
            try:
                value = json.loads(attrs[field])
            except (ValueError, TypeError) as exc:
                raise s.ValidationError(
                    {field: "Use a JSON array of strings."}
                ) from exc
            if not isinstance(value, list) or any(
                not isinstance(item, str) for item in value
            ):
                raise s.ValidationError({field: "Use a JSON array of strings."})
            attrs[field] = value
        if len(attrs["selected"]) > limits.MAX_IMPORT_SKILLS:
            raise SkillsHubError(
                "payload_too_large",
                f"Import up to {limits.MAX_IMPORT_SKILLS} skills at a time.",
                status=413,
            )
        return attrs


class Person(HubSerializer):
    class Meta:
        # Swagger 2 references discard field-level nullability; inline nullable DTOs.
        ref_name = None

    id = s.UUIDField()
    name = s.CharField(allow_blank=True)


class Check(HubSerializer):
    code = s.CharField()
    severity = s.ChoiceField(choices=["error", "warning", "info"])
    message = s.CharField()
    path = s.CharField(required=False)
    line = s.IntegerField(required=False)
    detail = s.JSONField(required=False)


class CheckSummary(HubSerializer):
    errors = s.IntegerField()  # type: ignore[assignment]
    warnings = s.IntegerField()
    infos = s.IntegerField()


class Tokens(HubSerializer):
    metadata = s.IntegerField()
    skill_md = s.IntegerField()
    total = s.IntegerField()


class ChecksResult(HubSerializer):
    items = Check(many=True)
    summary = CheckSummary()
    tokens = Tokens()
    frontmatter = s.JSONField(allow_null=True)


class LabelSummary(HubSerializer):
    name = s.CharField()
    version = s.IntegerField(source="version.number")


def _principal(context):
    request = context["request"]
    principal = getattr(request, "skill_principal", None)
    if principal is None:
        principal = principal_from_request(request)
        request.skill_principal = principal
    return principal


def _release_permissions(context, skill):
    cache_key = (str(skill.pk), skill.release_revision)
    cached = context.setdefault("release_permissions", {})
    if cache_key not in cached:
        principal = _principal(context)
        writer = admin = False
        try:
            require_scope_access(principal=principal, write=True)
            writer = True
            require_skill_admin(principal=principal, skill=skill)
            admin = True
        except SkillsHubError:
            pass
        assigned = any(
            label.name in skill.protected_label_names for label in skill.labels.all()
        )
        cached[cache_key] = {
            "writer": writer,
            "can_manage_label_protection": admin,
            "can_archive": writer and (not assigned or admin),
            "can_run_tests": writer
            and principal.kind != "system_key"
            and bool(getattr(settings, "SKILLS_TESTING_ENABLED", False)),
        }
    return cached[cache_key]


class LabelOut(LabelSummary):
    version_id = s.UUIDField()
    updated_at = s.DateTimeField()
    updated_by = Person(allow_null=True)
    is_protected = s.SerializerMethodField()
    can_move = s.SerializerMethodField()
    can_remove = s.SerializerMethodField()
    release_revision = s.IntegerField(source="skill.release_revision")

    def get_is_protected(self, obj) -> bool:
        return obj.name in obj.skill.protected_label_names

    def get_can_move(self, obj) -> bool:
        permissions = _release_permissions(self.context, obj.skill)
        return bool(
            permissions["can_manage_label_protection"]
            if self.get_is_protected(obj)
            else permissions["writer"]
        )

    def get_can_remove(self, obj) -> bool:
        return self.get_can_move(obj)


class LabelSetVersion(HubSerializer):
    class Meta:
        ref_name = None

    id = s.UUIDField()
    number = s.IntegerField()
    digest = s.CharField()


class LabelMove(HubSerializer):
    class Meta:
        ref_name = None

    label = s.CharField()  # type: ignore[assignment]
    from_version = s.IntegerField()


class VersionLabelSetResult(HubSerializer):
    version = LabelSetVersion()
    labels = s.ListField(child=s.CharField())
    added = s.ListField(child=s.CharField())
    moved = LabelMove(many=True)
    removed = s.ListField(child=s.CharField())
    unchanged = s.ListField(child=s.CharField())
    release_revision = s.IntegerField()
    changed = s.BooleanField()


class VersionSummary(HubSerializer):
    class Meta:
        ref_name = None

    id = s.UUIDField()
    number = s.IntegerField()
    digest = s.CharField()
    note = s.CharField(allow_blank=True)
    created_at = s.DateTimeField()
    created_by = Person(allow_null=True)
    file_count = s.IntegerField()
    total_bytes = s.IntegerField()
    labels = s.SerializerMethodField()
    source = s.JSONField()  # type: ignore[assignment]

    @swagger_serializer_method(serializer_or_field=s.ListField(child=s.CharField()))
    def get_labels(self, obj):
        return sorted(label.name for label in obj.labels.all())


class FileMetadata(HubSerializer):
    path = s.CharField()
    size_bytes = s.IntegerField()
    sha256 = s.CharField()


class VersionFile(FileMetadata):
    token_estimate = s.IntegerField()


class VersionDetail(VersionSummary):
    frontmatter = s.JSONField()
    checks = ChecksResult()
    files = VersionFile(many=True)


class SkillSummary(HubSerializer):
    release_revision = s.IntegerField()
    protected_label_names = s.ListField(child=s.CharField())
    id = s.UUIDField()
    name = s.CharField()
    description = s.CharField()
    tags = s.ListField(child=s.CharField())
    latest_version = s.SerializerMethodField()
    labels = LabelSummary(many=True)
    has_draft = s.SerializerMethodField()
    updated_at = s.DateTimeField()
    updated_by = Person(allow_null=True)
    created_at = s.DateTimeField()
    fetches_7d = s.SerializerMethodField()
    file_count = s.SerializerMethodField()
    used_by = s.SerializerMethodField()

    @swagger_serializer_method(serializer_or_field=s.IntegerField(allow_null=True))
    def get_latest_version(self, obj):
        return obj.latest_version_number or None

    def get_has_draft(self, obj) -> bool:
        principal = _principal(self.context)
        return principal.kind != "system_key" and any(
            draft.user_id == principal.user_id for draft in obj.drafts.all()
        )

    def get_fetches_7d(self, obj) -> int:
        counts = self.context.get("fetch_counts")
        return (
            counts.get(obj.pk, 0)
            if counts is not None
            else fetches_7d_map([obj.pk]).get(obj.pk, 0)
        )

    def get_used_by(self, obj) -> int:
        counts = self.context.get("used_by_counts")
        if counts is not None:
            return int(counts.get(obj.pk, 0))
        from simulate.services.agent_skills import skills_used_by_counts

        return int(
            skills_used_by_counts(
                [obj.pk],
                organization_id=obj.organization_id,
                workspace_id=obj.workspace_id,
            ).get(obj.pk, 0)
        )

    def _latest_version(self, obj):
        versions = self.context.get("latest_versions")
        return (
            versions.get(obj.pk)
            if versions is not None
            else obj.versions.filter(number=obj.latest_version_number)
            .select_related("created_by")
            .prefetch_related("labels")
            .first()
        )

    @swagger_serializer_method(serializer_or_field=s.IntegerField(allow_null=True))
    def get_file_count(self, obj):
        latest = self._latest_version(obj)
        return latest.file_count if latest else None


class DraftSummary(HubSerializer):
    user = Person()
    updated_at = s.DateTimeField()
    base_version = s.IntegerField(allow_null=True)
    is_mine = s.SerializerMethodField()

    def get_is_mine(self, obj) -> bool:
        principal = _principal(self.context)
        return bool(principal.kind != "system_key" and obj.user_id == principal.user_id)


class SkillPermissions(HubSerializer):
    can_manage_label_protection = s.BooleanField()
    can_archive = s.BooleanField()
    can_run_tests = s.BooleanField()


class SkillAttachedAgentSelector(HubSerializer):
    label = s.CharField(required=False)  # type: ignore[assignment]
    version_id = s.UUIDField(required=False)


class SkillAttachedAgentProject(HubSerializer):
    class Meta:
        ref_name = None

    id = s.UUIDField()
    name = s.CharField()


class SkillAttachedAgent(HubSerializer):
    agent_id = s.UUIDField()
    agent_name = s.CharField()
    agent_version_id = s.UUIDField()
    agent_version_number = s.IntegerField()
    source = s.CharField(allow_null=True)  # type: ignore[assignment]
    managed_by_environment = s.BooleanField(default=False)
    observe_project = SkillAttachedAgentProject(allow_null=True)
    selector = SkillAttachedAgentSelector()
    selector_kind = s.ChoiceField(choices=["label", "version"])
    label = s.CharField(allow_null=True)  # type: ignore[assignment]
    resolved_version_id = s.UUIDField(allow_null=True)
    resolved_version_number = s.IntegerField(allow_null=True)
    display = s.CharField()
    attached_at = s.DateTimeField()


class SkillDetail(SkillSummary):
    source = s.JSONField()  # type: ignore[assignment]
    created_by = Person(allow_null=True)
    labels = LabelOut(many=True)
    latest = s.SerializerMethodField()
    drafts = s.SerializerMethodField()
    permissions = s.SerializerMethodField()
    agents = s.SerializerMethodField()

    @swagger_serializer_method(serializer_or_field=DraftSummary(many=True))
    def get_drafts(self, obj):
        if _principal(self.context).kind == "system_key":
            return []
        return DraftSummary(obj.drafts.all(), many=True, context=self.context).data

    @swagger_serializer_method(serializer_or_field=SkillPermissions())
    def get_permissions(self, obj):
        return SkillPermissions(_release_permissions(self.context, obj)).data

    @swagger_serializer_method(serializer_or_field=VersionSummary(allow_null=True))
    def get_latest(self, obj):
        latest = self._latest_version(obj)
        return VersionSummary(latest).data if latest else None

    def _agents(self, obj):
        cache = self.context.setdefault("_agents_by_skill", {})
        if obj.pk not in cache:
            from simulate.services.agent_skills import agents_using_skill

            cache[obj.pk] = agents_using_skill(obj)
        return cache[obj.pk]

    def get_used_by(self, obj) -> int:
        counts = self.context.get("used_by_counts")
        if counts is not None:
            return int(counts.get(obj.pk, 0))
        return len(self._agents(obj))

    @swagger_serializer_method(serializer_or_field=SkillAttachedAgent(many=True))
    def get_agents(self, obj):
        return SkillAttachedAgent(self._agents(obj), many=True).data


class Stats(HubSerializer):
    total = s.IntegerField()
    in_production = s.IntegerField()
    fetches_7d = s.IntegerField()
    my_drafts = s.IntegerField()


class Page(HubSerializer):
    count = s.IntegerField()
    page = s.IntegerField()
    page_size = s.IntegerField()
    total_pages = s.IntegerField()


class ContentMatch(HubSerializer):
    path = s.CharField()
    version = s.IntegerField()
    snippet = s.CharField(max_length=limits.MAX_CONTENT_SNIPPET)


class SkillLibraryRow(SkillSummary):
    # DRF forwards max_length to the many=True ListSerializer; stubs omit it.
    content_matches = ContentMatch(many=True, required=False, max_length=1)  # type: ignore[call-arg]

    @swagger_serializer_method(serializer_or_field=s.IntegerField(allow_null=True))
    def get_file_count(self, obj):
        return obj.library_file_count


class SkillPage(Page):
    results = SkillLibraryRow(many=True)
    stats = Stats()
    # Present with content_search: some file text could not be searched safely.
    content_search_incomplete = s.BooleanField(required=False)
    # Present with content_search: how many skills were left out of file-text
    # search, whatever the reason.
    content_search_withheld = s.IntegerField(required=False, min_value=0)


class VersionPage(Page):
    results = VersionSummary(many=True)


class Requested(HubSerializer):
    label = s.CharField(required=False)  # type: ignore[assignment]  # DRF removes field declarations.
    version = s.IntegerField(required=False)


class ManifestFile(FileMetadata):
    content = s.CharField(required=False, allow_blank=True, trim_whitespace=False)


class Manifest(HubSerializer):
    skill_id = s.UUIDField()
    name = s.CharField()
    description = s.CharField()
    version = s.IntegerField()
    version_id = s.UUIDField()
    digest = s.CharField()
    requested = Requested()
    frontmatter = s.JSONField(
        required=False,
        help_text="REST only. MCP callers read the original frontmatter from SKILL.md in chunks.",
    )
    files = ManifestFile(many=True)
    file_count = s.IntegerField()
    file_offset = s.IntegerField()
    next_file_offset = s.IntegerField(allow_null=True)
    created_at = s.DateTimeField()


class FileChunk(HubSerializer):
    path = s.CharField()
    sha256 = s.CharField()
    size_bytes = s.IntegerField()
    total_chars = s.IntegerField()
    offset = s.IntegerField()
    next_offset = s.IntegerField(allow_null=True)
    eof = s.BooleanField()
    text = s.CharField(allow_blank=True, trim_whitespace=False)


class FileByHash(HubSerializer):
    sha256 = s.CharField()
    size_bytes = s.IntegerField()
    paths = s.ListField(
        child=s.CharField(),
        help_text="Every path in this version that holds these bytes.",
    )
    content = s.CharField(allow_blank=True, trim_whitespace=False)


class FilesByHashResult(HubSerializer):
    skill_id = s.UUIDField()
    version = s.IntegerField()
    digest = s.CharField()
    files = FileByHash(many=True)
    missing = s.ListField(
        child=s.CharField(),
        help_text="Requested hashes that no file of this version holds.",
    )


class DraftOut(HubSerializer):
    recovery_digest = s.SerializerMethodField()

    def get_recovery_digest(self, obj) -> str:
        from model_hub.services.skills_hub.r3.draft_recovery import (
            draft_recovery_digest,
        )

        return draft_recovery_digest(obj)

    def get_fields(self):
        return {**super().get_fields(), "source": s.JSONField()}

    base_version = s.IntegerField(allow_null=True)
    files = FileInput(many=True)
    note = s.CharField(allow_blank=True)
    revision = s.IntegerField()
    updated_at = s.DateTimeField()


class EvidenceCurrentness(HubSerializer):
    content = s.BooleanField()
    baseline = s.BooleanField(allow_null=True)
    suite = s.BooleanField(allow_null=True)
    competitors = s.BooleanField(allow_null=True)
    payload_available = s.BooleanField()


class ReleaseEvidence(HubSerializer):
    class Meta:
        ref_name = None

    run_id = s.UUIDField()
    currentness = EvidenceCurrentness()
    validity = s.ChoiceField(choices=["reviewed", "diagnostic"])


class PublishResult(HubSerializer):
    release_revision = s.IntegerField()
    evidence = ReleaseEvidence(allow_null=True)
    version = VersionSummary()
    unchanged = s.BooleanField()
    checks = ChecksResult()


class PushResult(HubSerializer):
    release_revision = s.IntegerField()
    evidence = ReleaseEvidence(allow_null=True)
    skill = SkillSummary()
    version = VersionSummary()
    unchanged = s.BooleanField()


class HistoryActor(Person):
    class Meta:
        ref_name = None

    kind = s.ChoiceField(choices=["user", "api_key"])


class ConsequenceEvidence(HubSerializer):
    class Meta:
        ref_name = None

    before_traces = s.IntegerField()
    after_traces = s.IntegerField()
    agents = s.IntegerField()
    truncated = s.BooleanField()


class ConsequenceTrigger(HubSerializer):
    """Which kind of metric decided the outcome, and for how many agents.

    No project, service or agent identity and no per-agent value is kept.
    """

    class Meta:
        ref_name = None

    metric = s.CharField()
    agents = s.IntegerField()


class LabelConsequence(HubSerializer):
    """The recorded outcome of one label move, once the evidence settled it."""

    class Meta:
        # Swagger 2 references discard field-level nullability; inline nullable DTOs.
        ref_name = None

    outcome = s.ChoiceField(choices=["regressed", "held", "insufficient_evidence"])
    verdict = s.CharField()
    window_hours = s.IntegerField()
    window_complete = s.BooleanField()
    trigger = ConsequenceTrigger(allow_null=True)
    evidence = ConsequenceEvidence()
    evaluated_at = s.DateTimeField()


class LabelEvent(HubSerializer):
    event_id = s.UUIDField(source="pk", read_only=True)
    release_revision = s.IntegerField(allow_null=True)
    label = s.CharField()  # type: ignore[assignment]
    from_version = s.IntegerField(allow_null=True)
    to_version = s.IntegerField(allow_null=True)
    actor = s.SerializerMethodField()
    note = s.CharField(allow_blank=True)
    created_at = s.DateTimeField()
    consequence = s.SerializerMethodField()

    @swagger_serializer_method(serializer_or_field=LabelConsequence(allow_null=True))
    def get_consequence(self, obj):
        from model_hub.services.skills_hub.consequences import consequence_payload

        payload = consequence_payload(obj)
        return LabelConsequence(payload).data if payload else None

    @swagger_serializer_method(serializer_or_field=HistoryActor(allow_null=True))
    def get_actor(self, obj):
        actor = obj.actor_api_key or obj.actor
        if actor is None:
            return None
        return {
            "id": str(actor.pk),
            "name": actor.name or "",
            "kind": "api_key" if obj.actor_api_key else "user",
        }


class HistoryPage(Page):
    results = LabelEvent(many=True)


class CompareFile(HubSerializer):
    path = s.CharField()
    status = s.ChoiceField(choices=["added", "removed", "modified", "unchanged"])
    from_sha256 = s.CharField(allow_null=True)
    to_sha256 = s.CharField(allow_null=True)
    from_text = s.CharField(
        required=False, allow_null=True, allow_blank=True, trim_whitespace=False
    )
    to_text = s.CharField(
        required=False, allow_null=True, allow_blank=True, trim_whitespace=False
    )


class CompareSummary(HubSerializer):
    added = s.IntegerField()
    removed = s.IntegerField()
    modified = s.IntegerField()
    unchanged = s.IntegerField()


class CompareRef(s.JSONField):
    """The service returns integer version numbers or the literal draft."""

    class Meta:
        swagger_schema_fields = {
            "x-oneOf": [
                {"type": "integer", "minimum": 1},
                {"type": "string", "enum": ["draft"]},
            ],
        }


class CompareResult(HubSerializer):
    files = CompareFile(many=True)
    summary = CompareSummary()

    def get_fields(self):
        fields = super().get_fields()
        # Version numbers or the literal 'draft'. JSON preserves the integer.
        return {
            "from": CompareRef(
                help_text="Positive version number or the literal draft."
            ),
            "to": CompareRef(help_text="Positive version number or the literal draft."),
            **fields,
        }


class PushChanges(CompareSummary):
    class Meta:
        # Inline, so the documented schema keeps its nullability.
        ref_name = None


class PushPreview(HubSerializer):
    """What a push by name would publish; a dry_run push never writes.

    changes is null when the current head is not eligible for distribution
    (for example quarantined): nothing derived from its files is reported.
    """

    dry_run = s.BooleanField()
    action = s.ChoiceField(choices=["create", "publish", "unchanged"])
    name = s.CharField()
    skill_id = s.UUIDField(allow_null=True)
    head_version = s.IntegerField(allow_null=True)
    head_digest = s.CharField(allow_null=True)
    release_revision = s.IntegerField()
    candidate_digest = s.CharField()
    next_version = s.IntegerField(allow_null=True)
    labels = s.ListField(child=s.CharField())
    tags = s.ListField(child=s.CharField())
    file_count = s.IntegerField()
    total_bytes = s.IntegerField()
    changes = PushChanges(allow_null=True)
    checks = ChecksResult()


class PushOutcome(HubSerializer):
    """The 200 result of publish/: an unchanged PushResult or a dry-run PushPreview.

    Swagger 2 has no anyOf. The outer object lists the union of both variants'
    fields, all optional and closed, so it accepts either result (as
    SkillsHubUnprocessableDetail does); x-anyOf keeps the exact alternatives for
    the generated clients. UnionVariantsInspector registers both variant
    definitions. Never used to render output.

    Runtime response validation does not use the optional fields: a result whose
    dry_run is true must be a complete PushPreview, and any other result a
    complete PushResult.
    """

    swagger_variants = (PushResult, PushPreview)

    class Meta:
        ref_name = "SkillsHubPushOutcome"
        swagger_schema_fields = {
            "additionalProperties": False,
            "x-anyOf": [
                {"$ref": "#/definitions/SkillsHubPushResult"},
                {"$ref": "#/definitions/SkillsHubPushPreview"},
            ],
        }

    def get_fields(self):
        # Fresh unbound copies on every call; the first variant to declare a
        # name supplies it. Optional, because each result carries only its own.
        fields: dict[str, s.Field] = {}
        for variant in self.swagger_variants:
            for name, field in variant().get_fields().items():
                if name not in fields:
                    field.required = False
                    fields[name] = field
        return fields

    def to_internal_value(self, data):
        is_preview = isinstance(data, dict) and data.get("dry_run") is True
        chosen = (PushPreview if is_preview else PushResult)(data=data)
        if not chosen.is_valid():
            raise s.ValidationError(chosen.errors)
        return chosen.validated_data


class UsageDay(HubSerializer):
    day = s.DateField()
    version = s.IntegerField()
    count = s.IntegerField()


class UsageVersion(HubSerializer):
    version = s.IntegerField()
    count = s.IntegerField()
    last_at = s.DateTimeField()


class Consumer(HubSerializer):
    label = s.CharField(allow_blank=True)  # type: ignore[assignment]
    channel = s.ChoiceField(choices=["api", "download", "mcp", "sdk"])
    count = s.IntegerField()
    last_at = s.DateTimeField()
    # SKILL-TRACES §6.7: the newest bucket's SDK version and tracing mode, and
    # whether that consumer can record loads. A capability hint, never a load.
    sdk_version = s.CharField(allow_null=True, required=False)
    tracing_mode = s.ChoiceField(
        choices=["on", "load_only", "off", "no_otel"], allow_null=True, required=False
    )
    can_record = s.BooleanField(required=False)


class Channels(HubSerializer):
    api = s.IntegerField()
    download = s.IntegerField()
    mcp = s.IntegerField()
    # Present once an SDK fetch exists in the window (the legacy shape is kept).
    sdk = s.IntegerField(required=False)


class Usage(HubSerializer):
    days = s.IntegerField()
    total = s.IntegerField()
    by_day = UsageDay(many=True)
    by_channel = Channels()
    by_version = UsageVersion(many=True)
    consumers = Consumer(many=True)
    last_fetched_at = s.DateTimeField(allow_null=True)
    # All time, not the window: tells "never fetched" from "none in this period".
    first_fetched_on = s.DateField(allow_null=True)


class TemplateFile(HubSerializer):
    path = s.CharField()
    size_bytes = s.IntegerField()


class Template(HubSerializer):
    id = s.CharField()
    name = s.CharField()
    title = s.CharField()
    description = s.CharField()
    tags = s.ListField(child=s.CharField())
    files = TemplateFile(many=True)


class Limits(HubSerializer):
    """The configured bounds the UI states and checks, read from the limits module."""

    max_tags = s.IntegerField(source="MAX_TAGS")
    max_files = s.IntegerField(source="MAX_FILES")
    max_file_bytes = s.IntegerField(source="MAX_FILE_BYTES")
    max_version_bytes = s.IntegerField(source="MAX_VERSION_BYTES")
    max_zip_bytes = s.IntegerField(source="MAX_ZIP_BYTES")
    max_unzipped_bytes = s.IntegerField(source="MAX_UNZIPPED_BYTES")
    max_import_skills = s.IntegerField(source="MAX_IMPORT_SKILLS")
    max_loose_files = s.IntegerField(source="MAX_LOOSE_FILES")


class ImportOmission(HubSerializer):
    path = s.CharField()
    reason = s.CharField()


class ImportBundle(HubSerializer):
    key = s.CharField()
    root = s.CharField(allow_blank=True)  # type: ignore[assignment]
    name = s.CharField()
    file_count = s.IntegerField()
    total_bytes = s.IntegerField()
    status = s.ChoiceField(choices=["new", "changed", "unchanged", "invalid"])
    omissions = ImportOmission(many=True)
    skill_id = s.UUIDField(required=False)
    latest_version = s.IntegerField(required=False, allow_null=True)
    checks = ChecksResult()


class Rejected(HubSerializer):
    path = s.CharField()
    reason = s.CharField()


class ImportPreview(HubSerializer):
    bundles = ImportBundle(many=True)
    rejected = Rejected(many=True)
    skipped = s.ListField(child=s.CharField())


class Imported(HubSerializer):
    key = s.CharField()
    name = s.CharField()
    skill_id = s.UUIDField()
    version = s.IntegerField()
    version_id = s.UUIDField()
    digest = s.CharField()


class ImportFailure(HubSerializer):
    key = s.CharField()
    name = s.CharField()
    code = s.CharField()
    message = s.CharField()


class ImportResult(HubSerializer):
    created = Imported(many=True)
    updated = Imported(many=True)
    unchanged = Imported(many=True)
    failed = ImportFailure(many=True)


class SkillsError(ManagementAPIErrorResponseSerializer):
    """Retain standard aliases and structured domain detail for release failures."""

    def get_fields(self):
        fields = super().get_fields()
        if type(fields["detail"]) is s.CharField:
            fields["detail"] = SkillsErrorDetail(required=False, allow_null=True)
        return fields


class ConflictDetail(HubSerializer):
    class Meta:
        ref_name = "SkillsHubConflictDetail"
        swagger_schema_fields = {"additionalProperties": False}

    base_version = s.IntegerField(required=False, allow_null=True)
    latest_version = s.IntegerField(required=False, allow_null=True)
    current_version = s.IntegerField(required=False, allow_null=True)
    revision = s.IntegerField(required=False)
    updated_at = s.DateTimeField(required=False, allow_null=True)
    release_revision = s.IntegerField(required=False)
    protected_labels = s.ListField(child=s.CharField(), required=False)
    retry_at = s.DateTimeField(required=False, allow_null=True)
    reason = s.CharField(required=False)
    # Push-by-name head compare-and-swap: stale_base on publish (including its
    # dry run), and release_conflict when a head precondition was also sent.
    # Equal latest_digest and candidate_digest mean the requested bytes are
    # already at head, not that this request's labels or evidence committed.
    latest_digest = s.CharField(required=False, allow_null=True)
    candidate_digest = s.CharField(required=False)
    expected_head_digest = s.CharField(required=False, allow_null=True)
    request_id = s.CharField(required=False)
    status = s.CharField(required=False)
    subject_id = s.CharField(required=False)
    subject_kind = s.CharField(required=False)
    name = s.CharField(required=False)
    author_id = s.CharField(required=False)


class SkillsErrorDetail(s.JSONField):
    """Standard text errors or the explicitly documented Skills domain payloads."""

    class Meta:
        # Swagger 2's text fallback plus the existing typed-union extension.
        swagger_schema_fields = {
            "type": "string",
            "x-anyOf": [
                {"type": "string"},
                {"$ref": "#/definitions/SkillsHubConflictDetail"},
                {"$ref": "#/definitions/SkillsHubChecksResult"},
            ],
        }

    def to_internal_value(self, data):
        if isinstance(data, str):
            return data
        if not isinstance(data, dict):
            raise s.ValidationError("Expected text or a Skills error detail object.")
        serializer = (
            ChecksResult if "items" in data or "summary" in data else ConflictDetail
        )
        detail = serializer(data=data)
        if set(data) - set(detail.fields):
            raise s.ValidationError("Unknown Skills error detail fields.")
        detail.is_valid(raise_exception=True)
        return data


class SkillsConflictError(SkillsError):
    detail = ConflictDetail()  # type: ignore[assignment]


class SkillsChecksError(SkillsError):
    detail = ChecksResult()  # type: ignore[assignment]


class MissingFileRef(HubSerializer):
    path = FileText(trim_whitespace=False, allow_blank=True)
    sha256 = s.CharField()


class FileRefsUnresolvedDetail(HubSerializer):
    missing = MissingFileRef(many=True)


class UnprocessableDetail(HubSerializer):
    """Check diagnostics, the unresolved file references, or an empty object.

    A push can be refused with checks_failed/warnings_unacknowledged (a full
    ChecksResult), with file_refs_unresolved (the missing path and hash pairs
    to resend with content) or with an empty detail object (context_quarantined,
    or a storage pre-check refusal that carries no diagnostics).

    Swagger 2 has no anyOf. The outer object lists the ChecksResult fields and
    missing, all optional and closed, so it accepts every body (as
    SkillsHubConflictDetail does); x-anyOf keeps the exact alternatives for the
    generated clients. Runtime validation does not use the optional fields: a
    non-empty detail must be a complete ChecksResult or a complete missing list.
    """

    class Meta:
        ref_name = "SkillsHubUnprocessableDetail"
        swagger_schema_fields = {
            "additionalProperties": False,
            "x-anyOf": [
                {"$ref": "#/definitions/SkillsHubChecksResult"},
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["missing"],
                    "properties": {
                        "missing": {
                            "type": "array",
                            "items": {"$ref": "#/definitions/SkillsHubMissingFileRef"},
                        }
                    },
                },
                {"type": "object", "additionalProperties": False, "maxProperties": 0},
            ],
        }

    items = Check(many=True, required=False)
    summary = CheckSummary(required=False)
    tokens = Tokens(required=False)
    frontmatter = s.JSONField(required=False, allow_null=True)
    missing = MissingFileRef(many=True, required=False)

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise s.ValidationError(
                "Expected a check result, missing files or an empty object."
            )
        if data:
            detail = (
                FileRefsUnresolvedDetail(data=data)
                if "missing" in data
                else ChecksResult(data=data)
            )
            if set(data) - set(detail.fields):
                raise s.ValidationError("Unknown check result fields.")
            detail.is_valid(raise_exception=True)
        return data


class SkillsUnprocessableError(SkillsError):
    detail = UnprocessableDetail()  # type: ignore[assignment]


@cache
def envelope(serializer, *, many=False):
    """Name each success envelope so generated clients preserve its exact shape."""
    return type(
        f"Skills{serializer.__name__}{'List' if many else ''}Response",
        (s.Serializer,),
        {"status": s.BooleanField(), "result": serializer(many=many)},
    )
