import copy
import math
import uuid
from typing import Any

import jsonschema
from django.core.exceptions import ValidationError
from django.db import models, router, transaction

from agent_playground.models.choices import (
    RESERVED_NAME_CHARS,
    GraphVersionStatus,
    NodeType,
)
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node_template import NodeTemplate
from agent_playground.utils.jsonschema import validate as validate_jsonschema
from tfc.utils.base_model import BaseModel

# Keywords whose dict value maps names to subschemas (keep the names).
_SCHEMA_NAME_MAPS = frozenset(
    {
        "properties",
        "patternProperties",
        "definitions",
        "$defs",
        "dependencies",
        "dependentSchemas",
    }
)
# Keywords whose value is literal data or combinator/conditional logic
# (stripping `required` inside combinators changes their semantics).
_SCHEMA_OPAQUE = frozenset(
    {
        "const",
        "enum",
        "default",
        "examples",
        "oneOf",
        "anyOf",
        "allOf",
        "not",
        "if",
        "then",
        "else",
    }
)


def _strip_required(schema: Any) -> Any:
    """Copy of a JSON Schema with `required` stripped outside combinators."""
    if isinstance(schema, list):
        return [_strip_required(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    stripped: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "required":
            continue
        if key in _SCHEMA_OPAQUE:
            stripped[key] = copy.deepcopy(value)
        elif key in _SCHEMA_NAME_MAPS and isinstance(value, dict):
            stripped[key] = {name: _strip_required(sub) for name, sub in value.items()}
        else:
            stripped[key] = _strip_required(value)
    return stripped


def validate_config_schema(
    config: Any, schema: dict[str, Any], partial: bool = False
) -> None:
    """Raise ValidationError when ``config`` does not match ``schema``.

    partial=True checks shape only (``required`` stripped, see _strip_required).
    """
    if partial:
        schema = _strip_required(schema)
    try:
        validate_jsonschema(config, schema)
    except jsonschema.ValidationError as e:
        raise ValidationError(f"Invalid config: {e.message}") from e


class Node(BaseModel):
    """
    Atomic unit of execution or Subgraph reference.

    Node Categories:
    - Atomic Nodes: type="atomic". ref_graph_version MUST be None.
                   node_template MUST be set. Execute a single operation.
    - Subgraph Nodes: type="subgraph". ref_graph_version MUST be set (active or inactive versions only).
                   node_template MUST be None. Execute another Graph.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    graph_version = models.ForeignKey(
        GraphVersion, on_delete=models.CASCADE, related_name="nodes"
    )
    node_template = models.ForeignKey(
        NodeTemplate,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="nodes",
        help_text="If set: References a node template (for atomic nodes). Null for subgraph nodes.",
    )
    ref_graph_version = models.ForeignKey(
        GraphVersion,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="referenced_by_nodes",
        help_text="If set: This node references a reusable subgraph",
    )

    type = models.CharField(
        max_length=20,
        choices=NodeType.choices,
        help_text="'subgraph' for subgraph nodes, 'atomic' for nodes using a NodeTemplate",
    )
    name = models.CharField(max_length=255, help_text="Display name")
    config = models.JSONField(
        default=dict,
        help_text="Node-specific configuration (validated against node_template.config_schema for atomic nodes)",
    )

    position = models.JSONField(
        default=dict, help_text='UI coordinates {"x": 0, "y": 0}'
    )

    class Meta:
        db_table = "agent_playground_node"
        constraints = [
            models.UniqueConstraint(
                fields=["graph_version", "name"],
                condition=models.Q(deleted=False),
                name="unique_node_name_per_graph_version",
            )
        ]
        indexes = [
            models.Index(fields=["graph_version", "type"]),
            models.Index(fields=["ref_graph_version"]),
            models.Index(fields=["node_template"]),
        ]

    def __str__(self):
        return f"{self.name} ({self.type})"

    def _validate_subgraph_node_fields(self) -> None:
        """
        Validate subgraph node fields.

        Subgraph nodes must have ref_graph_version set and NO node_template.
        """
        if self.type != NodeType.SUBGRAPH:
            return
        if not self.ref_graph_version:
            raise ValidationError("Subgraph nodes must have ref_graph_version set")
        if self.node_template:
            raise ValidationError("Subgraph nodes cannot have node_template")

    def _validate_atomic_node_fields(self) -> None:
        """
        Validate atomic node fields.

        Atomic nodes must have node_template set and NO ref_graph_version.
        """
        if self.type != NodeType.ATOMIC:
            return
        if not self.node_template:
            raise ValidationError("Atomic nodes must have node_template set")
        if self.ref_graph_version:
            raise ValidationError("Atomic nodes cannot have ref_graph_version")

    def _validate_config_schema(self, partial: bool = False) -> None:
        """
        Validate config against node_template's config_schema for atomic nodes.

        Atomic nodes must have a valid config schema.
        Skipped when a PromptTemplateNode exists (config lives in PTV snapshot).
        partial=True (draft writes) checks shape only: `required` is ignored
        outside combinator/conditional keywords.
        """
        if self.type != NodeType.ATOMIC or not self.node_template:
            return
        # Skip validation if config is managed by PromptTemplateNode
        if self.pk:
            from agent_playground.models.prompt_template_node import PromptTemplateNode

            if PromptTemplateNode.no_workspace_objects.filter(node_id=self.pk).exists():
                return
        validate_config_schema(self.config, self.node_template.config_schema, partial)

    def _validate_position(self) -> None:
        """
        Validate position is UI coordinates: {"x": <number>, "y": <number>}.

        Deliberately narrow, so no row the system already writes can be
        rejected:

        - ``{}`` is valid. The field defaults to it and several write paths omit
          position entirely (``node_crud.create_node``, ``version_content``), so
          an empty dict means "not positioned yet", not "malformed".
        - Extra keys are allowed. Positions carrying a ``z`` are already
          persisted and round-tripped (see
          tests/serializers/test_node_serializers.py), so this checks that x and
          y are present and numeric rather than pinning the whole object.

        What it does reject is the shape that reaches the UI as a broken node:
        a non-object, a missing axis, or an axis that is not a finite number.
        """
        if self.position is None or self.position == {}:
            return

        if not isinstance(self.position, dict):
            raise ValidationError(
                f"Node position must be an object like "
                f'{{"x": 0, "y": 0}}, got {type(self.position).__name__}'
            )

        missing = [axis for axis in ("x", "y") if axis not in self.position]
        if missing:
            raise ValidationError(
                f"Node position is missing required {'key' if len(missing) == 1 else 'keys'}: "
                f"{', '.join(missing)}"
            )

        for axis in ("x", "y"):
            value = self.position[axis]
            # bool is a subclass of int; True as a coordinate is a bug, not a 1.
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValidationError(
                    f"Node position '{axis}' must be a number, "
                    f"got {type(value).__name__}"
                )
            try:
                finite = math.isfinite(value)
            except OverflowError:
                # An integer too large for a float is no usable coordinate either.
                finite = False
            if not finite:
                raise ValidationError(f"Node position '{axis}' must be finite")

    def _validate_subgraph_node_config(self) -> None:
        """
        Validate subgraph nodes have empty config.

        Subgraph nodes don't have a config_schema (no node_template),
        so config must be empty.
        """
        if self.type != NodeType.SUBGRAPH:
            return
        if self.config:
            raise ValidationError("Subgraph nodes must have empty config")

    def _validate_no_self_reference(self) -> None:
        """
        Validate no self-reference.

        ref_graph_version must belong to a different graph (no self-reference).
        """
        if not self.ref_graph_version:
            return
        if self.ref_graph_version.graph_id == self.graph_version.graph_id:
            raise ValidationError(
                "Subgraph nodes cannot reference versions of the same graph"
            )

    def _validate_ref_is_validated_version(self) -> None:
        """
        Validate ref_graph_version is a validated version (active or inactive).

        ref_graph_version must be either active or inactive. Draft versions are
        excluded because they haven't been validated yet.
        """
        if not self.ref_graph_version:
            return

        if self.ref_graph_version.status not in (
            GraphVersionStatus.ACTIVE,
            GraphVersionStatus.INACTIVE,
        ):
            raise ValidationError(
                "Subgraph nodes can only reference active or inactive versions. "
                "Draft versions cannot be referenced."
            )

    def _validate_single_version_per_graph(self) -> None:
        """
        Validate only one version of each external graph can be referenced per graph_version.

        Only one version of each external graph can be referenced per graph_version.
        """
        if not self.ref_graph_version:
            return
        existing_ref = (
            Node.no_workspace_objects.filter(
                graph_version=self.graph_version,
                ref_graph_version__graph=self.ref_graph_version.graph,
                type=NodeType.SUBGRAPH,
            )
            .exclude(id=self.id)
            .first()
        )

        if (
            existing_ref
            and existing_ref.ref_graph_version_id != self.ref_graph_version_id
        ):
            raise ValidationError(
                f"This graph already references a different version of '{self.ref_graph_version.graph.name}'"
            )

    def _validate_no_graph_reference_cycle(self) -> None:
        """
        Validate that adding this subgraph reference would not create a
        circular dependency between graphs.
        """
        if self.type != NodeType.SUBGRAPH or not self.ref_graph_version:
            return
        from agent_playground.utils.graph_validation import (
            would_create_graph_reference_cycle,
        )

        if would_create_graph_reference_cycle(
            source_graph_id=self.graph_version.graph_id,
            target_graph_id=self.ref_graph_version.graph_id,
        ):
            raise ValidationError(
                "This reference would create a circular dependency between graphs"
            )

    def _validate_name_chars(self) -> None:
        """Reject node names containing reserved characters used in dot-notation."""
        bad = RESERVED_NAME_CHARS.intersection(self.name)
        if bad:
            raise ValidationError(
                f"Node name cannot contain reserved characters: {sorted(bad)}"
            )

    def clean(self):
        """
        Validate node type, template, and reference consistency.
        """
        super().clean()

        self._validate_name_chars()
        self._validate_subgraph_node_fields()
        self._validate_atomic_node_fields()
        self._validate_config_schema()
        self._validate_subgraph_node_config()
        self._validate_position()
        self._validate_no_self_reference()
        self._validate_ref_is_validated_version()
        self._validate_single_version_per_graph()
        self._validate_no_graph_reference_cycle()

    def save(self, *args, **kwargs):
        from agent_playground.services.engine.output_sinks.scope import (
            validate_node_sink_save,
        )

        using = kwargs.get("using") or router.db_for_write(type(self))
        kwargs["using"] = using
        skip_validation = kwargs.pop("skip_validation", False)
        with transaction.atomic(using=using):
            # Compare to persisted primary state, not a stale/cached instance.
            # Draft/schema bypasses never bypass exact tenant authorization.
            validate_node_sink_save(
                self, using=using, update_fields=kwargs.get("update_fields")
            )
            if self.ref_graph_version_id and not self.deleted:
                from agent_playground.utils.reference_locks import lock_reference_graphs

                # Draft saves skip content validation, not referential integrity.
                owner = (
                    GraphVersion.no_workspace_objects.using("default")
                    .select_related("graph")
                    .get(pk=self.graph_version_id)
                )
                lock_reference_graphs(
                    owner.graph,
                    [self.ref_graph_version_id],
                    owner_version_id=owner.pk,
                )
            if not skip_validation:
                self.clean()
            return super().save(*args, **kwargs)
