"""Repository for CallExecution model — encapsulates all ORM access."""

from __future__ import annotations

from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

from asgiref.sync import sync_to_async
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Exists, F, JSONField, OuterRef, Q
from django.db.models.expressions import RawSQL

from simulate.models.test_execution import CallExecution


class CallBinding(NamedTuple):
    """Who owns a call execution, and what was stored on it at dispatch."""

    organization_id: str
    # The workflow stored at dispatch, or "" when none was.
    workflow_id: str
    provider_call_data: dict[str, Any] = {}
    service_provider_call_id: str = ""


class CallExecutionRepository:
    """Data access layer for CallExecution."""

    @staticmethod
    async def get_call_config(call_id: UUID) -> dict[str, Any] | None:
        """Return call config fields needed by the agent worker.

        Returns None if the call execution doesn't exist.
        """
        try:
            ce = await CallExecution.objects.aget(id=call_id)
        except CallExecution.DoesNotExist:
            return None
        return {
            "id": str(ce.id),
            "call_metadata": ce.call_metadata or {},
            "provider_call_data": ce.provider_call_data or {},
            "status": ce.status,
            "ended_reason": ce.ended_reason or "",
            "duration_seconds": ce.duration_seconds,
        }

    @staticmethod
    async def get_call_binding(call_id: UUID | str) -> CallBinding | None:
        """Return the owner and stored identifiers of a call execution.

        Returns None if the call execution doesn't exist.
        """
        try:
            rows = CallExecution.objects.filter(id=call_id).values_list(
                "test_execution__run_test__organization_id",
                "provider_call_data",
                "service_provider_call_id",
            )
            row = await rows.afirst()
        except (ValueError, ValidationError):
            return None
        if row is None:
            return None
        org_id, provider_call_data, service_provider_call_id = row
        if not isinstance(provider_call_data, dict):
            provider_call_data = {}
        livekit = provider_call_data.get("livekit")
        workflow_id = livekit.get("workflow_id") if isinstance(livekit, dict) else ""
        if not isinstance(workflow_id, str):
            workflow_id = ""
        return CallBinding(
            organization_id=str(org_id),
            workflow_id=workflow_id,
            provider_call_data=provider_call_data,
            service_provider_call_id=service_provider_call_id or "",
        )

    @staticmethod
    async def room_bound_to_another_call(call_id: UUID | str, room_name: str) -> bool:
        """Whether a call execution other than ``call_id`` holds the room, as
        its provider call id or as its stored LiveKit room."""
        try:
            call_uuid = UUID(str(call_id))
        except ValueError:
            return True
        holders = CallExecution.objects.filter(
            Q(service_provider_call_id=room_name)
            | Q(provider_call_data__livekit__room_name=room_name)
        ).exclude(id=call_uuid)
        return await holders.aexists()

    @staticmethod
    async def get_call_id_by_room_name(room_name: str) -> str | None:
        """Look up a CallExecution by its service_provider_call_id (room name).

        Used by webhook handler for SIP rooms where the room name doesn't
        contain the call_id (e.g. ``sip__+1234_xyz`` vs ``call_{uuid}``).
        """
        try:
            ce = await CallExecution.objects.filter(
                service_provider_call_id=room_name,
            ).afirst()
        except Exception:
            return None
        return str(ce.id) if ce else None

    @staticmethod
    async def update_egress_files(
        call_id: str | None, *, room_name: str, egress_id: str
    ) -> bool:
        """Drop legacy raw-file references only for the bound room and job."""
        if not room_name or not egress_id:
            return False
        # LiveKit authenticates the installation, not a tenant. Never select
        # the first SIP room: the stored room/job pair must identify one call.
        bound = CallExecution.objects.filter(
            provider_call_data__livekit__egress_id=egress_id
        )
        if call_id:
            try:
                pk = UUID(call_id)
            except ValueError:
                return False
            bound = bound.filter(
                Q(service_provider_call_id__isnull=True)
                | Q(
                    service_provider_call_id__in=[
                        "",
                        room_name,
                    ]
                ),
                Q(provider_call_data__livekit__room_name__isnull=True)
                | Q(provider_call_data__livekit__room_name=room_name),
                pk=pk,
            )
        else:
            # Outbound SIP stores the actual bridge room here, while the JSON
            # room_name can still identify the pre-created dispatch room.
            bound = bound.filter(service_provider_call_id=room_name)
            # Resolve ambiguity in the UPDATE's snapshot, not in a prior read.
            competitors = bound.exclude(pk=OuterRef("pk"))
            bound = bound.filter(~Exists(competitors))

        # The webhook has no tenant claim. Require the bound scenario and
        # execution to have the same current owner at the time of the write.
        owned = CallExecution.objects.filter(
            scenario__organization_id=F("test_execution__run_test__organization_id")
        )
        updated = await bound.filter(
            pk__in=owned.values("pk"),
        ).aupdate(
            # file_results lists the raw input, not the split outputs. Leave
            # the feeder's recording map intact, including concurrent writes.
            provider_call_data=RawSQL(
                "provider_call_data #- '{livekit,recording_files}'",
                (),
                output_field=JSONField(),
            )
        )
        return updated > 0

    @staticmethod
    async def merge_provider_call_data(
        call_id: UUID | str,
        provider_key: str,
        updates: dict[str, Any],
        *,
        preserve_keys: tuple[str, ...] = ("workflow_id",),
        scalar_updates: dict[str, Any] | None = None,
        only_if_unset_scalars: dict[str, Any] | None = None,
    ) -> bool:
        """Atomically merge subkeys into ``provider_call_data[provider_key]`` under a row lock.

        Preserves concurrently written keys (notably ``livekit.workflow_id`` on reruns)
        so a late first-run finish cannot overwrite a newer dispatch's binding.
        """

        def _merge_sync() -> bool:
            with transaction.atomic():
                try:
                    ce = CallExecution.objects.select_for_update().get(id=call_id)
                except CallExecution.DoesNotExist:
                    return False
                update_fields: list[str] = []
                if updates:
                    existing = dict(ce.provider_call_data or {})
                    bucket = existing.get(provider_key)
                    merged_bucket = dict(bucket) if isinstance(bucket, dict) else {}
                    for k, v in updates.items():
                        if k in preserve_keys and merged_bucket.get(k):
                            continue
                        merged_bucket[k] = v
                    existing[provider_key] = merged_bucket
                    ce.provider_call_data = existing
                    update_fields.append("provider_call_data")
                for field, value in (scalar_updates or {}).items():
                    setattr(ce, field, value)
                    if field not in update_fields:
                        update_fields.append(field)
                for field, value in (only_if_unset_scalars or {}).items():
                    if not getattr(ce, field, None):
                        setattr(ce, field, value)
                        if field not in update_fields:
                            update_fields.append(field)
                if update_fields:
                    ce.save(update_fields=update_fields)
                return True

        return await sync_to_async(_merge_sync)()

    @staticmethod
    async def update_lifecycle(
        call_id: UUID | str,
        *,
        provider_call_data: dict[str, Any] | None = None,
        started_at: datetime | None = None,
        completed_at: datetime | None = None,
        ended_at: datetime | None = None,
        duration_seconds: int | None = None,
        ended_reason: str | None = None,
        service_provider_call_id: str | None = None,
        token_guard: dict[str, Any] | None = None,
        skip_if_room_finished: bool = False,
        room_finished_sid: str = "",
    ) -> bool:
        """Update lifecycle fields on a CallExecution atomically under a row lock.

        When ``token_guard`` is supplied (call-token PATCH path), acquires a
        transaction-scoped advisory lock per SIP room being bound before locking
        the ``CallExecution`` row, then re-verifies workflow binding, set-once
        identifiers (``room_name``, ``service_provider_call_id``, ``egress_id``,
        ``bridge_room_sid``), room/bridge consistency, and cross-call room
        uniqueness against the committed row snapshot before writing.
        """

        def _update_sync() -> bool:
            from rest_framework.exceptions import PermissionDenied

            with transaction.atomic():
                if token_guard:
                    sip_rooms = sorted(
                        {
                            room
                            for room in (token_guard.get("sip_rooms_to_bind") or ())
                            if isinstance(room, str) and room
                        }
                    )
                    if sip_rooms and connection.vendor == "postgresql":
                        with connection.cursor() as cursor:
                            for room in sip_rooms:
                                cursor.execute(
                                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                                    [f"voice_room_bind:{room}"],
                                )
                try:
                    ce = CallExecution.objects.select_for_update().get(id=call_id)
                except CallExecution.DoesNotExist:
                    return False

                if token_guard is not None:
                    refused_msg = token_guard.get(
                        "refused_message",
                        "This token cannot make that change",
                    )
                    existing_data = ce.provider_call_data or {}
                    livekit_stored = existing_data.get("livekit")
                    if not isinstance(livekit_stored, dict):
                        livekit_stored = {}
                    stored_wf = livekit_stored.get("workflow_id")
                    if not isinstance(stored_wf, str):
                        stored_wf = ""
                    expected_wf = token_guard.get("expected_workflow_id", "")
                    if stored_wf != expected_wf:
                        raise PermissionDenied(
                            "The token is from an earlier dispatch of this call"
                        )

                    dispatch_room = token_guard.get("dispatch_room", f"call_{call_id}")
                    sip_prefix = token_guard.get("sip_prefix", "sip_")
                    old_id = ce.service_provider_call_id or ""
                    bridge_room = old_id if old_id.startswith(sip_prefix) else ""
                    stored_room = livekit_stored.get("room_name")
                    stored_egress = livekit_stored.get("egress_id")
                    stored_bridge_sid = livekit_stored.get("bridge_room_sid")

                    req_room = token_guard.get("room_name")
                    if req_room is not None and req_room != stored_room:
                        if not (
                            stored_room in (None, "") or stored_room == dispatch_room
                        ):
                            raise PermissionDenied(refused_msg)
                        if (
                            req_room != dispatch_room
                            and bridge_room
                            and req_room != bridge_room
                        ):
                            raise PermissionDenied(refused_msg)

                    effective_room = (
                        req_room
                        if req_room is not None
                        else (stored_room or dispatch_room)
                    )

                    req_provider_id = token_guard.get("service_provider_call_id")
                    if req_provider_id is not None and req_provider_id != old_id:
                        if old_id and old_id != dispatch_room:
                            raise PermissionDenied(refused_msg)
                        if (
                            req_provider_id != effective_room
                            and effective_room != dispatch_room
                        ):
                            raise PermissionDenied(refused_msg)

                    req_egress = token_guard.get("egress_id")
                    if req_egress is not None and req_egress != stored_egress:
                        if stored_egress not in (None, ""):
                            raise PermissionDenied(refused_msg)

                    req_bridge_sid = token_guard.get("bridge_room_sid")
                    if (
                        req_bridge_sid
                        and stored_bridge_sid
                        and req_bridge_sid != stored_bridge_sid
                    ):
                        raise PermissionDenied(refused_msg)

                    try:
                        call_uuid = UUID(str(call_id))
                    except ValueError:
                        raise PermissionDenied(
                            "The room belongs to another call"
                        ) from None
                    for room in token_guard.get("sip_rooms_to_bind") or ():
                        already_held = (
                            CallExecution.objects.filter(
                                Q(service_provider_call_id=room)
                                | Q(provider_call_data__livekit__room_name=room)
                            )
                            .exclude(id=call_uuid)
                            .exists()
                        )
                        if already_held:
                            raise PermissionDenied("The room belongs to another call")

                if skip_if_room_finished:
                    livekit_existing = (ce.provider_call_data or {}).get("livekit")
                    if isinstance(livekit_existing, dict) and livekit_existing.get(
                        "room_finished_recorded"
                    ):
                        recorded_sid = str(
                            livekit_existing.get("room_finished_sid") or ""
                        ).strip()
                        if not (
                            recorded_sid
                            and room_finished_sid
                            and recorded_sid != room_finished_sid
                        ):
                            return False

                update_fields: list[str] = []

                if provider_call_data is not None:
                    # Deep-merge into freshly locked data so concurrent writers do
                    # not clobber unrelated keys.
                    existing = dict(ce.provider_call_data or {})
                    for key, val in provider_call_data.items():
                        if isinstance(val, dict) and isinstance(
                            existing.get(key), dict
                        ):
                            merged = dict(existing[key])
                            merged.update(val)
                            existing[key] = merged
                        else:
                            existing[key] = val
                    ce.provider_call_data = existing
                    update_fields.append("provider_call_data")
                if started_at is not None:
                    ce.started_at = started_at
                    update_fields.append("started_at")
                if completed_at is not None:
                    ce.completed_at = completed_at
                    update_fields.append("completed_at")
                if ended_at is not None:
                    ce.ended_at = ended_at
                    update_fields.append("ended_at")
                if duration_seconds is not None:
                    ce.duration_seconds = duration_seconds
                    update_fields.append("duration_seconds")
                if ended_reason is not None:
                    ce.ended_reason = ended_reason
                    update_fields.append("ended_reason")
                if service_provider_call_id is not None:
                    ce.service_provider_call_id = service_provider_call_id
                    update_fields.append("service_provider_call_id")

                if update_fields:
                    ce.save(update_fields=update_fields)

                return True

        return await sync_to_async(_update_sync)()
