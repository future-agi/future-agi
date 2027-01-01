from collections.abc import Mapping

import structlog
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import (
    Case,
    IntegerField,
    Prefetch,
    Q,
    Value,
    When,
)
from django.http import Http404
from django.utils.decorators import method_decorator
from drf_yasg.utils import swagger_auto_schema
from rest_framework.decorators import action
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from agent_playground.models.choices import GraphVersionStatus
from agent_playground.models.graph import Graph
from agent_playground.models.graph_dataset import GraphDataset
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.serializers.contracts import AGENT_PLAYGROUND_ERROR_RESPONSES
from agent_playground.serializers.graph import (
    BulkDeleteSerializer,
    GraphCreateResponseSerializer,
    GraphCreateSerializer,
    GraphDetailSerializer,
    GraphListSerializer,
    GraphUpdateSerializer,
    ReferenceableGraphSerializer,
    max_concurrent_nodes_error_message,
)
from agent_playground.serializers.graph_version import (
    GraphVersionDetailSerializer,
    GraphVersionListSerializer,
    VersionCreateSerializer,
    VersionMetadataUpdateSerializer,
    prefetch_version_detail,
)
from agent_playground.services.dataset_bridge import (
    activate_version_locked,
    sync_dataset_columns_after_activation,
)
from agent_playground.services.graph_version import resolve_base_version
from agent_playground.utils.cascade_delete import (
    cascade_soft_delete_graph,
    cascade_soft_delete_version_content,
)
from agent_playground.utils.graph import (
    annotate_graph_list_fields,
    get_exposed_ports_for_versions,
    get_global_variable_names_for_versions,
)
from agent_playground.utils.graph_validation import would_create_graph_reference_cycle
from agent_playground.utils.reference_locks import (
    lock_activation_graphs,
    lock_reference_graphs,
    reference_versions,
)
from agent_playground.utils.version_content import update_version_content
from common.utils.pagination import paginate_queryset
from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.develop_dataset import Dataset
from tfc.routers import primary_required
from tfc.utils.base_viewset import reads_every_workspace_of
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

_SYSTEM_TEMPLATE = Q(
    is_template=True,
    organization__isnull=True,
    workspace__isnull=True,
    created_by__isnull=True,
)


def _validation_message(error: ValidationError) -> str:
    """The text of a refused version; several messages stay a printed list."""
    messages = error.messages
    return messages[0] if len(messages) == 1 else str(error)


agent_playground_errors = swagger_auto_schema(
    responses=AGENT_PLAYGROUND_ERROR_RESPONSES
)


@method_decorator(name="list", decorator=agent_playground_errors)
@method_decorator(name="create", decorator=agent_playground_errors)
@method_decorator(name="retrieve", decorator=agent_playground_errors)
@method_decorator(name="update", decorator=agent_playground_errors)
@method_decorator(name="partial_update", decorator=agent_playground_errors)
@method_decorator(name="destroy", decorator=agent_playground_errors)
@method_decorator(name="bulk_delete", decorator=agent_playground_errors)
@method_decorator(name="list_versions", decorator=agent_playground_errors)
@method_decorator(name="create_version", decorator=agent_playground_errors)
@method_decorator(name="retrieve_version", decorator=agent_playground_errors)
@method_decorator(name="update_version", decorator=agent_playground_errors)
@method_decorator(name="delete_version", decorator=agent_playground_errors)
@method_decorator(name="activate_version", decorator=agent_playground_errors)
@method_decorator(name="referenceable_graphs", decorator=agent_playground_errors)
class GraphViewSet(ModelViewSet):
    """
    ViewSet for Graph CRUD and version management.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    # Template graphs are system-seeded and shared across organizations, so
    # only these read actions may resolve them. Every other action gets an
    # empty queryset when is_template=true is passed.
    TEMPLATE_READ_ACTIONS = frozenset(
        {
            "list",
            "retrieve",
            "list_versions",
            "retrieve_version",
            "referenceable_graphs",
        }
    )

    def _is_template_request(self):
        # only strings can be passed via query params
        is_template = self.request.query_params.get("is_template")
        return is_template is not None and is_template.lower() == "true"

    def get_queryset(self):
        """
        Get graphs filtered by organization and workspace, or templates.

        If is_template=true query param is passed, returns system-wide templates
        (no org/workspace filter) for read actions only; write actions get an
        empty queryset. The picker also previews system template versions
        by ID without this flag. Private graphs retain the caller's scope.
        """
        # Templates are system-wide, no org/workspace filter, read-only
        if self._is_template_request():
            if self.action not in self.TEMPLATE_READ_ACTIONS:
                return Graph.no_workspace_objects.none()
            return Graph.no_workspace_objects.filter(is_template=True)

        organization = getattr(self.request, "organization", None)
        workspace = getattr(self.request, "workspace", None)

        if organization is None:
            queryset = Graph.no_workspace_objects.none()
        elif workspace is not None:
            if getattr(workspace, "organization_id", None) != getattr(
                organization, "pk", None
            ):
                queryset = Graph.no_workspace_objects.none()
            else:
                queryset = (
                    Graph.no_workspace_objects.filter(
                        organization=organization,
                        workspace=workspace,
                        is_template=False,
                    )
                    .select_related("created_by")
                    .prefetch_related("collaborators")
                )
        elif reads_every_workspace_of(self.request, organization):
            queryset = (
                Graph.no_workspace_objects.filter(
                    organization=organization, is_template=False
                )
                .select_related("created_by")
                .prefetch_related("collaborators")
            )
        else:
            queryset = Graph.no_workspace_objects.none()

        if (
            self.action == "retrieve_version"
            and "is_template" not in self.request.query_params
        ):
            # The picker uses the same version-detail URL for every option.
            queryset |= Graph.no_workspace_objects.filter(_SYSTEM_TEMPLATE)

        return queryset.order_by("-created_at")

    def get_serializer_class(self):
        """Return appropriate serializer based on action."""
        if self.action == "list":
            return GraphListSerializer
        if self.action == "retrieve":
            return GraphDetailSerializer
        if self.action == "create":
            return GraphCreateSerializer
        if self.action in ("update", "partial_update"):
            return GraphUpdateSerializer
        return GraphListSerializer

    def _locked_graphs(self):
        # Serialize version creation with deletion, locking only the live parent,
        # not the nullable created_by join in the scoped queryset.
        # get_queryset() already enforces exact workspace scope when a workspace
        # is resolved and org-wide scope only for verified org admins/owners.
        return self.get_queryset().using("default").select_for_update(of=("self",))

    def get_object(self, *, for_update=False):
        queryset = self._locked_graphs() if for_update else self.get_queryset()
        queryset = self.filter_queryset(queryset)
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        filter_kwargs = {self.lookup_field: self.kwargs[lookup_url_kwarg]}
        obj = queryset.get(**filter_kwargs)
        self.check_object_permissions(self.request, obj)
        return obj

    def list(self, request, *args, **kwargs):
        """
        List all graphs for the user's org/workspace.
        """
        try:
            queryset = self.get_queryset()
            search = request.query_params.get("search")
            if search:
                queryset = queryset.filter(name__icontains=search)

            # Pin specific IDs to top of results
            pinned_ids_param = request.query_params.get("pinned_ids", "")
            pinned_ids = (
                [i.strip() for i in pinned_ids_param.split(",") if i.strip()]
                if pinned_ids_param
                else []
            )
            if pinned_ids:
                queryset = queryset.annotate(
                    is_pinned=Case(
                        When(id__in=pinned_ids, then=Value(0)),
                        default=Value(1),
                        output_field=IntegerField(),
                    )
                ).order_by("is_pinned", "-created_at")

            queryset = annotate_graph_list_fields(queryset)
            page, metadata = paginate_queryset(queryset, request)
            serializer = GraphListSerializer(page, many=True)
            return self._gm.success_response(
                {"graphs": serializer.data, "metadata": metadata}
            )
        except Exception as e:
            logger.exception("Error listing graphs", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_LIST_GRAPHS")
            )

    def create(self, request, *args, **kwargs):
        """
        Create a new graph with an empty draft version (v1).

        Request body: {name, description (optional)}
        Returns: Graph object with empty draft version.
        """
        try:
            serializer = GraphCreateSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            user = request.user
            organization = request.organization
            workspace = request.workspace

            with transaction.atomic():
                create_kwargs = {
                    "name": serializer.validated_data["name"],
                    "description": serializer.validated_data.get("description"),
                    "organization": organization,
                    "workspace": workspace,
                    "created_by": user,
                    "is_template": False,  # we are not allowing user to create templates for now
                }
                if "max_concurrent_nodes" in serializer.validated_data:
                    create_kwargs["max_concurrent_nodes"] = serializer.validated_data[
                        "max_concurrent_nodes"
                    ]
                graph = Graph.no_workspace_objects.create(**create_kwargs)

                # Create empty draft version
                GraphVersion.no_workspace_objects.create(
                    graph=graph, version_number=1, status=GraphVersionStatus.DRAFT
                )

                # Auto-create linked Dataset for batch execution
                dataset = Dataset.no_workspace_objects.create(
                    name=graph.name,
                    source=DatasetSourceChoices.GRAPH.value,
                    organization=organization,
                    workspace=workspace,
                    user=user,
                )
                GraphDataset.no_workspace_objects.create(
                    graph=graph,
                    dataset=dataset,
                )

            # Return graph with version (without nodes/edges)
            response_serializer = GraphCreateResponseSerializer(graph)
            return self._gm.create_response(response_serializer.data)

        except (Http404, APIException):
            raise
        except Exception as e:
            logger.exception("Error creating graph", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_GRAPH")
            )

    def retrieve(self, request, *args, **kwargs):
        """
        Get graph detail with the active version expanded (or latest draft if no active).

        Returns full nested structure: nodes→ports, edges.
        """
        try:
            instance = self.get_object()
            serializer = GraphDetailSerializer(instance)
            return self._gm.success_response(serializer.data)
        except (Graph.DoesNotExist, ValidationError):
            # An id that is no UUID names no graph either.
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except Exception as e:
            logger.exception("Error retrieving graph", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RETRIEVE_GRAPH")
            )

    def _blocking_reference_message(self, graph_ids):
        version_ids = (
            GraphVersion.no_workspace_objects.using("default")
            .filter(graph_id__in=graph_ids)
            .values_list("id", flat=True)
        )

        node = (
            Node.no_workspace_objects.using("default")
            .filter(ref_graph_version_id__in=version_ids)
            .exclude(graph_version__graph_id__in=graph_ids)
            .select_related("graph_version", "ref_graph_version__graph")
            .first()
        )

        if node is not None:
            # Integrity is global; resolve the optional display name only in scope.
            referencing_name = (
                self.get_queryset()
                .using("default")
                .filter(pk=node.graph_version.graph_id)
                .values_list("name", flat=True)
                .first()
            )
            if (
                referencing_name is None
                or node.graph_version.deleted
                or node.ref_graph_version is None
            ):
                return (
                    "Unable to delete: a graph version is referenced by another graph"
                )
            deleted_name = node.ref_graph_version.graph.name
            return f"Unable to delete {deleted_name}: referenced by {referencing_name}"

        return None

    @primary_required
    def _update_graph_metadata(self, request):
        """
        Update graph metadata only (name, description, max_concurrent_nodes).

        Does NOT touch versions.
        """
        try:
            with transaction.atomic():
                instance = self.get_object(for_update=True)
                serializer = GraphUpdateSerializer(data=request.data, partial=True)
                if not serializer.is_valid():
                    if serializer.errors.get("max_concurrent_nodes"):
                        return self._gm.bad_request(
                            max_concurrent_nodes_error_message(serializer.errors)
                        )
                    return self._gm.bad_request(serializer.errors)

                for field, value in serializer.validated_data.items():
                    setattr(instance, field, value)
                instance.save()

                instance = annotate_graph_list_fields(self.get_queryset()).get(
                    pk=instance.pk
                )
                return self._gm.success_response(GraphListSerializer(instance).data)
        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except Exception as e:
            logger.exception("Error updating graph", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_UPDATE_GRAPH")
            )

    def update(self, request, *args, **kwargs):
        return self._update_graph_metadata(request)

    def partial_update(self, request, *args, **kwargs):
        return self._update_graph_metadata(request)

    def destroy(self, request, *args, **kwargs):
        """
        Soft-delete a graph through the router detail route with cascade validation.
        """
        try:
            with transaction.atomic():
                graph = self.get_object(for_update=True)
                blocking_message = self._blocking_reference_message([graph.pk])
                if blocking_message:
                    return self._gm.bad_request(blocking_message)
                cascade_soft_delete_graph(graph)

            return self._gm.success_response({"message": "Graph deleted successfully"})
        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except Exception as e:
            logger.exception("Error deleting graph", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DELETE_GRAPH")
            )

    @action(detail=False, methods=["post"], url_path="delete")
    def bulk_delete(self, request):
        """
        Bulk soft-delete graphs with reference validation.

        Accepts a list of graph IDs. Before deleting, checks if any graph version
        being deleted is referenced by nodes in graphs outside the deletion set.
        If all referencing graphs are also being deleted, it's allowed; otherwise blocked.
        """
        try:
            if self._is_template_request():
                return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))

            serializer = BulkDeleteSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            select_all = serializer.validated_data.get("select_all", False)
            exclude_ids = serializer.validated_data.get("exclude_ids", [])
            requested_ids = serializer.validated_data.get("ids", [])

            with transaction.atomic():
                queryset = self._locked_graphs().order_by("pk")
                if select_all:
                    # Same search filter the list endpoint applies, so
                    # select_all covers exactly the rows the user sees.
                    search = request.query_params.get("search")
                    if search:
                        queryset = queryset.filter(name__icontains=search)
                    queryset = queryset.exclude(pk__in=exclude_ids)
                else:
                    queryset = queryset.filter(pk__in=requested_ids)

                graphs_to_delete = list(queryset)
                graph_ids = {graph.pk for graph in graphs_to_delete}
                if not select_all:
                    missing_ids = [
                        str(rid) for rid in requested_ids if rid not in graph_ids
                    ]
                    if missing_ids:
                        return self._gm.not_found(
                            {
                                "message": "Some graphs were not found.",
                                "missing_ids": missing_ids,
                            }
                        )

                blocking_message = self._blocking_reference_message(graph_ids)
                if blocking_message:
                    return self._gm.bad_request(blocking_message)

                for graph in graphs_to_delete:
                    cascade_soft_delete_graph(graph)

            return self._gm.success_response({"message": "Graphs deleted successfully"})
        except Exception as e:
            logger.exception("Error deleting graphs", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DELETE_GRAPH")
            )

    def list_versions(self, request, pk=None):
        """
        List all versions for a graph.

        Returns lightweight: id, version_number, status, commit_message, created_at.
        """
        try:
            graph = self.get_object()
            versions = (
                GraphVersion.no_workspace_objects.filter(graph=graph)
                .select_related("base_version")
                .order_by("-version_number")
            )

            search = request.query_params.get("search", "").strip()
            if search:
                # Support searching by "v1", "V1", or just "1"
                numeric = search.lstrip("vV")
                if numeric.isdigit():
                    versions = versions.filter(version_number=int(numeric))

            page, metadata = paginate_queryset(versions, request)
            version_ids = [v.id for v in page]
            global_variables_map = get_global_variable_names_for_versions(version_ids)
            serializer = GraphVersionListSerializer(
                page,
                many=True,
                context={"global_variables_map": global_variables_map},
            )
            return self._gm.success_response(
                {"versions": serializer.data, "metadata": metadata}
            )
        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except Exception as e:
            logger.exception("Error listing versions", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_LIST_VERSIONS")
            )

    @primary_required
    def create_version(self, request, pk=None):
        """
        Create a new draft version (version_number = max + 1) with optional nodes and edges.
        """
        try:
            with transaction.atomic():
                requested_status = request.data.get("status", GraphVersionStatus.DRAFT)
                serializer = VersionCreateSerializer(
                    data=request.data,
                    context={"version_status": requested_status},
                )
                if not serializer.is_valid():
                    return self._gm.bad_request(serializer.errors)

                requested_status = serializer.validated_data.get(
                    "status", GraphVersionStatus.DRAFT
                )
                reference_ids = {
                    node["ref_graph_version_id"]
                    for node in serializer.validated_data.get("nodes", [])
                    if node.get("ref_graph_version_id")
                }
                if reference_ids:
                    # Plan all locks before taking the first one, including our own.
                    owner = self.get_object()
                    if owner.workspace_id != getattr(request.workspace, "pk", None):
                        raise Graph.DoesNotExist
                    lock_reference_graphs(
                        owner,
                        reference_ids,
                        include_nested=(requested_status == GraphVersionStatus.ACTIVE),
                    )
                graph = self.get_object(for_update=True)
                try:
                    base_version = resolve_base_version(
                        graph, serializer.validated_data.get("base_version_id")
                    )
                except GraphVersion.DoesNotExist:
                    return self._gm.bad_request(
                        get_error_message("GRAPH_VERSION_NOT_FOUND_FOR_GRAPH")
                    )
                max_version = (
                    GraphVersion.no_workspace_objects.using("default")
                    .filter(graph=graph)
                    .order_by("-version_number")
                    .values_list("version_number", flat=True)
                    .first()
                    or 0
                )

                # Content creation takes the prompt locks before inserting the version.
                version = GraphVersion(
                    graph=graph,
                    version_number=max_version + 1,
                    status=GraphVersionStatus.DRAFT,
                    commit_message=serializer.validated_data.get("commit_message"),
                    base_version=base_version,
                )

                nodes_data = serializer.validated_data.get("nodes", [])
                node_connections_data = serializer.validated_data.get(
                    "node_connections", []
                )

                if (
                    nodes_data
                    or node_connections_data
                    or requested_status == GraphVersionStatus.ACTIVE
                ):
                    update_version_content(
                        graph=graph,
                        version=version,
                        nodes_data=nodes_data,
                        new_status=requested_status,
                        commit_message=serializer.validated_data.get("commit_message"),
                        node_connections_data=node_connections_data,
                        user=request.user,
                        organization=request.organization,
                        workspace=request.workspace,
                    )
                else:
                    version.save(force_insert=True)

            # Refresh and return
            version.refresh_from_db()
            version = prefetch_version_detail(version)
            response_serializer = GraphVersionDetailSerializer(version)
            return self._gm.create_response(response_serializer.data)
        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except GraphVersion.DoesNotExist:
            return self._gm.not_found(get_error_message("VERSION_NOT_FOUND"))
        except ValidationError as e:
            return self._gm.bad_request(_validation_message(e))
        except Exception as e:
            logger.exception("Error creating version", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_VERSION")
            )

    def retrieve_version(self, request, pk=None, version_id=None):
        """
        Get a specific version with full nested structure (nodes→ports, edges).
        """
        try:
            graph = self.get_object()
            versions = GraphVersion.no_workspace_objects.filter(graph=graph)
            if graph.is_template and not self._is_template_request():
                versions = versions.exclude(status=GraphVersionStatus.DRAFT)
            version = versions.get(id=version_id)
            version = prefetch_version_detail(version)
            serializer = GraphVersionDetailSerializer(version)
            return self._gm.success_response(serializer.data)
        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except GraphVersion.DoesNotExist:
            return self._gm.not_found(get_error_message("VERSION_NOT_FOUND"))
        except Exception as e:
            logger.exception("Error retrieving version", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RETRIEVE_VERSION")
            )

    @primary_required
    def update_version(self, request, pk=None, version_id=None):
        """
        Metadata-only update endpoint (PUT/PATCH).

        Updates commit_message and/or promotes draft → active.
        Content changes (nodes, ports, edges) are done via granular CRUD or create_version.
        """
        try:
            requested_status = (
                request.data.get("status", GraphVersionStatus.DRAFT)
                if isinstance(request.data, Mapping)
                else GraphVersionStatus.DRAFT
            )
            with transaction.atomic():
                if requested_status == GraphVersionStatus.ACTIVE:
                    owner = self.get_object()
                    graph, version = lock_activation_graphs(owner, version_id)
                else:
                    graph = self.get_object(for_update=True)
                    version = (
                        GraphVersion.no_workspace_objects.using("default")
                        .select_for_update()
                        .get(id=version_id, graph=graph)
                    )

                if version.status != GraphVersionStatus.DRAFT:
                    return self._gm.bad_request(
                        get_error_message("ONLY_DRAFT_VERSIONS_UPDATABLE")
                    )

                serializer = VersionMetadataUpdateSerializer(data=request.data)
                if not serializer.is_valid():
                    return self._gm.bad_request(serializer.errors)

                new_status = serializer.validated_data.get(
                    "status", GraphVersionStatus.DRAFT
                )
                commit_message = serializer.validated_data.get("commit_message")

                if new_status == GraphVersionStatus.ACTIVE:
                    activate_version_locked(graph, version, commit_message)
                elif commit_message:
                    version.commit_message = commit_message
                    version.save()

            if new_status == GraphVersionStatus.ACTIVE:
                sync_dataset_columns_after_activation(graph, version)

            version.refresh_from_db()
            version = prefetch_version_detail(version)
            response_serializer = GraphVersionDetailSerializer(version)
            return self._gm.success_response(response_serializer.data)

        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except GraphVersion.DoesNotExist:
            return self._gm.not_found(get_error_message("VERSION_NOT_FOUND"))
        except ValidationError as e:
            return self._gm.bad_request(_validation_message(e))
        except Exception as e:
            logger.exception("Error updating version", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_UPDATE_VERSION")
            )

    @primary_required
    def delete_version(self, request, pk=None, version_id=None):
        """
        Soft-delete a specific version and its content (nodes, ports, edges).

        Cannot delete the only version of a graph, the active version, or a
        version another version links to. Finished runs of the version stay in
        the execution history; unfinished runs are cancelled and removed.
        """
        try:
            with transaction.atomic():
                graph = self.get_object(for_update=True)
                versions = GraphVersion.no_workspace_objects.filter(graph=graph)
                version = versions.get(id=version_id)
                if versions.count() <= 1:
                    return self._gm.bad_request(
                        get_error_message("CANNOT_DELETE_ONLY_VERSION")
                    )
                if (
                    Node.no_workspace_objects.using("default")
                    .filter(ref_graph_version=version)
                    .exclude(graph_version=version)
                    .exists()
                ):
                    return self._gm.bad_request("Unable to delete a referenced version")
                if version.status == GraphVersionStatus.ACTIVE:
                    return self._gm.bad_request(
                        get_error_message("CANNOT_DELETE_ACTIVE_VERSION")
                    )
                cascade_soft_delete_version_content(version, keep_finished_runs=True)

            return self._gm.success_response(
                {"message": "Version deleted successfully"}
            )
        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except GraphVersion.DoesNotExist:
            return self._gm.not_found(get_error_message("VERSION_NOT_FOUND"))
        except Exception as e:
            logger.exception("Error deleting version", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DELETE_VERSION")
            )

    @primary_required
    def activate_version(self, request, pk=None, version_id=None):
        """
        POST /graphs/{graph_id}/versions/{version_id}/activate/

        Promote an inactive version to active.
        The currently active version (if any) is set to inactive.
        """
        try:
            with transaction.atomic():
                owner = self.get_object()
                graph, version = lock_activation_graphs(owner, version_id)

                if version.status != GraphVersionStatus.INACTIVE:
                    return self._gm.bad_request(
                        get_error_message("ONLY_INACTIVE_VERSIONS_ACTIVATABLE")
                    )

                activate_version_locked(graph, version)

            sync_dataset_columns_after_activation(graph, version)

            version.refresh_from_db()
            prefetched = prefetch_version_detail(version)
            return self._gm.success_response(
                GraphVersionDetailSerializer(prefetched).data
            )
        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except GraphVersion.DoesNotExist:
            return self._gm.not_found(get_error_message("VERSION_NOT_FOUND"))
        except ValidationError as e:
            return self._gm.bad_request(_validation_message(e))
        except Exception as e:
            logger.exception("Failed to activate version", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_ACTIVATE_VERSION")
            )

    @action(detail=True, methods=["get"], url_path="referenceable-graphs")
    def referenceable_graphs(self, request, pk=None):
        """
        Returns non-template graphs whose non-draft versions (active or inactive)
        can be used as `ref_graph_version` without creating a cycle.

        Filters:
        - Same organization (and workspace, if present)
        - Excludes the current graph
        - Excludes graphs with only draft versions
        - Excludes graphs that would create a reference cycle
        """
        try:
            current_graph = self.get_object()
            workspace = getattr(request, "workspace", None)
            workspace_id = getattr(workspace, "pk", None)
            if not current_graph.is_template:
                if workspace is not None:
                    if current_graph.workspace_id != workspace_id:
                        raise Graph.DoesNotExist
                elif not reads_every_workspace_of(
                    request, getattr(request, "organization", None)
                ):
                    raise Graph.DoesNotExist

            # Use the same live version scope as saving a reference. Templates
            # can reference other system templates, never private graphs.
            versions = reference_versions(
                None if current_graph.is_template else current_graph.organization_id,
                current_graph.workspace_id,
            ).exclude(status=GraphVersionStatus.DRAFT)
            candidate_graphs = (
                Graph.no_workspace_objects.using("default")
                .filter(
                    Q(is_template=False) | _SYSTEM_TEMPLATE,
                    pk__in=versions.values("graph_id"),
                )
                .exclude(id=current_graph.id)
                .prefetch_related(
                    Prefetch(
                        "versions",
                        queryset=versions.order_by("-version_number"),
                        to_attr="non_draft_versions",
                    )
                )
            )

            result = []
            valid_candidates = []

            for candidate in candidate_graphs:
                # Skip if no non-draft versions
                if (
                    not hasattr(candidate, "non_draft_versions")
                    or not candidate.non_draft_versions
                ):
                    continue

                # Skip if would create cycle
                if would_create_graph_reference_cycle(
                    source_graph_id=current_graph.id,
                    target_graph_id=candidate.id,
                ):
                    continue

                valid_candidates.append(candidate)

            # Collect all version IDs for batch exposed ports query
            all_version_ids = []
            for candidate in valid_candidates:
                all_version_ids.extend([v.id for v in candidate.non_draft_versions])

            # Batch-fetch exposed ports for all versions. A port a candidate
            # mirrors from a graph it may not use is left out.
            exposed_ports_map = get_exposed_ports_for_versions(
                all_version_ids, usable_only=True
            )

            # Build response with all versions
            for candidate in valid_candidates:
                versions_data = []
                for version in candidate.non_draft_versions:
                    versions_data.append(
                        {
                            "id": version.id,
                            "version_number": version.version_number,
                            "status": version.status,
                            "exposed_ports": exposed_ports_map.get(version.id, []),
                        }
                    )

                result.append(
                    {
                        "id": candidate.id,
                        "name": candidate.name,
                        "description": candidate.description,
                        "is_template": candidate.is_template,
                        "versions": versions_data,
                    }
                )

            serializer = ReferenceableGraphSerializer(result, many=True)
            return self._gm.success_response({"graphs": serializer.data})

        except (Graph.DoesNotExist, Http404, ValidationError):
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except APIException:
            raise
        except Exception as e:
            logger.exception("Error getting referenceable graphs", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_REFERENCEABLE_GRAPHS")
            )
