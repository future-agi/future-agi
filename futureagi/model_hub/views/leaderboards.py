"""Authenticated workspace leaderboard CRUD and live ranked reads."""

from django.db import transaction
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from model_hub.models.develop_dataset import Dataset
from model_hub.models.leaderboards import Leaderboard
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.leaderboards import (
    BoardDeletedResponseSerializer,
    BoardErrorResponseSerializer,
    BoardListResponseSerializer,
    BoardListSerializer,
    BoardPatchSerializer,
    BoardQuerySerializer,
    BoardReadSerializer,
    BoardResponseSerializer,
    BoardWriteSerializer,
)
from model_hub.services.leaderboards import (
    BoardInvalid,
    definition_of,
    has_unshared_sources,
    page_info,
    prepare,
    read_board,
    read_sources,
    revision,
    source_names,
    visible_definition,
)
from model_hub.services.results_catalog import ResultsReadError
from model_hub.utils.json_parser import BoundedJSONParser
from model_hub.utils.workspace_scope import request_organization, request_workspace
from tfc.constants.levels import Level
from tfc.permissions.utils import get_effective_workspace_level
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

_gm = GeneralMethods()


def invalid(errors):
    def sentence(value):
        if not value:
            return "Invalid value."
        if isinstance(value, dict):
            return sentence(next(iter(value.values())))
        if isinstance(value, list):
            return sentence(value[0])
        return str(value)

    fields = {key: sentence(value) for key, value in errors.items()}
    return _gm.bad_request({"message": next(iter(fields.values())), "errors": fields})


class BoardView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [BoundedJSONParser]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        org, workspace = request_organization(request), request_workspace(request)
        if not org or not workspace or workspace.organization_id != org.id:
            raise PermissionDenied("An active organization and workspace are required.")
        level = get_effective_workspace_level(request.user, workspace.id)
        if level is None or level < Level.VIEWER:
            raise PermissionDenied("Workspace access required.")
        self.organization, self.workspace = org, workspace

    def boards(self):
        return Leaderboard.objects.filter(
            organization=self.organization, workspace=self.workspace
        )

    def writable(self, request):
        if not request.user.can_write_to_workspace(self.workspace):
            raise ResultsReadError("Workspace write access required", 403)

    def handle_exception(self, exc):
        if isinstance(exc, BoardInvalid):
            return invalid(exc.errors)
        if isinstance(exc, ResultsReadError):
            from rest_framework.response import Response

            return Response({"status": False, "result": str(exc)}, status=exc.status)
        return super().handle_exception(exc)

    def one(self, leaderboard_id, lock=False):
        boards = self.boards()
        if lock:
            boards = boards.select_for_update()
        board = boards.filter(pk=leaderboard_id).first()
        if board is None:
            raise ResultsReadError("Leaderboard not found", 404)
        return board


class LeaderboardsView(BoardView):
    @validated_request(
        query_serializer=BoardQuerySerializer,
        responses={200: BoardListResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="leaderboards_list",
    )
    @primary_required
    def get(self, request):
        query, boards = request.validated_query_data, self.boards()
        snapshot = revision(list(boards.values_list("id", "updated_at")), query)
        info = page_info(boards.count(), query)
        results, source_cache = [], {}
        for board in boards[info["offset"] : info["offset"] + info["limit"]]:
            ids = tuple(board.definition["dataset_ids"])
            if ids not in source_cache:
                try:
                    source_cache[ids] = read_sources(request, ids, allow_missing=True)
                except ResultsReadError as exc:
                    # One board whose runs cannot be read (over the run cap, or
                    # changing mid-read) must not hide the others; it is listed
                    # without a count so it can still be opened or deleted.
                    source_cache[ids] = exc
            sources = source_cache[ids]
            if isinstance(sources, ResultsReadError):
                datasets = source_names(request, ids)
                shown, unavailable = visible_definition(definition_of(board), datasets)
                results.append(
                    {
                        **shown,
                        "datasets": datasets,
                        "row_count": None,
                        "read_error": str(sources),
                        "unavailable_dataset_count": unavailable,
                    }
                )
                continue
            read = read_board(board, sources, {"limit": 1})
            results.append(
                {
                    **read["definition"],
                    "datasets": read["datasets"],
                    "row_count": read["count"],
                    "read_error": None,
                    "unavailable_dataset_count": read["unavailable_dataset_count"],
                }
            )
        return _gm.success_response(
            BoardListSerializer(
                {
                    "results": results,
                    "snapshot": snapshot,
                    **info,
                }
            ).data
        )

    @validated_request(
        request_serializer=BoardWriteSerializer,
        responses={
            200: BoardResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            400: BoardErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=invalid,
        operation_id="leaderboards_create",
    )
    @primary_required
    def post(self, request):
        self.writable(request)
        data = request.validated_data
        sources = read_sources(request, data["dataset_ids"])
        data = prepare(data, sources)
        with transaction.atomic():
            board = Leaderboard.objects.create(
                organization=self.organization,
                workspace=self.workspace,
                definition=data,
                created_by=request.user.name or "",
            )
            result = BoardReadSerializer(read_board(board, sources, {})).data
        return _gm.success_response(result)


class LeaderboardDetailView(BoardView):
    @validated_request(
        query_serializer=BoardQuerySerializer,
        responses={
            200: BoardResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            400: BoardErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        operation_id="leaderboards_read",
    )
    @primary_required
    def get(self, request, leaderboard_id):
        board = self.one(leaderboard_id)
        sources = read_sources(
            request, board.definition["dataset_ids"], allow_missing=True
        )
        return _gm.success_response(
            BoardReadSerializer(
                read_board(board, sources, request.validated_query_data)
            ).data
        )

    @validated_request(
        request_serializer=BoardPatchSerializer,
        partial_request_validation=True,
        responses={
            200: BoardResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            400: BoardErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=invalid,
        operation_id="leaderboards_update",
    )
    @primary_required
    def patch(self, request, leaderboard_id):
        with transaction.atomic():
            board = self.one(leaderboard_id, lock=True)
            self.writable(request)
            changes = dict(request.validated_data)
            loaded = changes.pop("updated_at", None)
            # A sort keeps every source as stored, so it needs neither full
            # source access nor a re-read of the sources.
            sort_only = set(changes) == {"sort"}
            # The caller cannot see every source, so a save from their view
            # would silently drop the ones they cannot see.
            if not sort_only and has_unshared_sources(
                request, board.definition["dataset_ids"]
            ):
                raise ResultsReadError(
                    "Some of this leaderboard's datasets are not shared with "
                    "you, so you cannot edit it.",
                    403,
                )
            if loaded is not None and loaded != board.updated_at:
                raise ResultsReadError(
                    "This leaderboard was changed by someone else. "
                    "Reload it to see the changes, then edit again.",
                    409,
                )
            if sort_only:
                sort = dict(changes["sort"])
                if sort.get("column") not in [
                    column["key"] for column in board.definition["columns"]
                ]:
                    raise BoardInvalid("sort", "Sort by one of the columns.")
                board.definition = {**board.definition, "sort": sort}
                board.save(update_fields=["definition", "updated_at"])
                sources = read_sources(
                    request, board.definition["dataset_ids"], allow_missing=True
                )
            else:
                data = {**board.definition, **changes}
                # A deleted source remains in a board definition so that a
                # rename does not silently rewrite history. Read it as an
                # unavailable source and keep its id in the saved definition.
                preserve_ids = "dataset_ids" not in changes
                sources = read_sources(
                    request,
                    data["dataset_ids"],
                    allow_missing=preserve_ids,
                )
                deleted_removed = False
                if "dataset_ids" in changes:
                    removed = set(board.definition["dataset_ids"]) - set(
                        data["dataset_ids"]
                    )
                    deleted_removed = Dataset.all_objects.filter(
                        pk__in=removed,
                        organization=self.organization,
                        deleted=True,
                    ).exists()
                board.definition = prepare(
                    data,
                    sources,
                    preserve_dataset_ids=preserve_ids,
                    # A board can legitimately outlive the only dataset that
                    # exposed its ranking metric. Keep that definition so the
                    # deleted source can be removed or restored later.
                    allow_missing_columns=(
                        "columns" not in changes
                        and (preserve_ids or deleted_removed)
                    ),
                )
                board.save(update_fields=["definition", "updated_at"])
            result = BoardReadSerializer(read_board(board, sources, {})).data
        return _gm.success_response(result)

    @validated_request(
        query_serializer=BoardQuerySerializer,
        responses={200: BoardDeletedResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        operation_id="leaderboards_delete",
        reject_unknown_fields=True,
    )
    @primary_required
    def delete(self, request, leaderboard_id):
        with transaction.atomic():
            board = self.one(leaderboard_id, lock=True)
            self.writable(request)
            board.delete()
        return _gm.success_response({"deleted": str(leaderboard_id)})
