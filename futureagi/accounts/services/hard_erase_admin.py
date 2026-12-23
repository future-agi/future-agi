"""Truthful admin refusal without replacing Django's permission checks."""

from typing import Any

from django.db import router, transaction
from django.http import HttpResponseForbidden

from accounts.models.organization import Organization
from accounts.services.gateway_content import remove_gateway_content
from accounts.services.hard_erase import (
    HardEraseRefused,
    _delete_without_recheck,
    locked_preflight,
)


class HardEraseAdminMixin:
    model: Any

    def _organization_ids(self, objs):
        return [obj.pk for obj in objs] if self.model is Organization else []

    def delete_model(self, request, obj):
        # Enforce the scoped fail-closed preflight boundary for admin deletion.
        using = router.db_for_write(self.model, instance=obj)
        with locked_preflight([obj], using=using, origin=obj) as collector:
            organizations = self._organization_ids([obj])
            result = _delete_without_recheck(collector)
            for pk in organizations:
                remove_gateway_content(pk)
            setattr(obj, obj._meta.pk.attname, None)
            return result

    def delete_queryset(self, request, queryset):
        # delete_selected passes the entire batch; preflight refuses it as
        # one transaction rather than looping over and partly deleting targets.
        using = router.db_for_write(self.model)
        with locked_preflight(queryset, using=using, origin=queryset) as collector:
            organizations = self._organization_ids(queryset)
            result = _delete_without_recheck(collector)
            for pk in organizations:
                remove_gateway_content(pk)
            return result

    def delete_view(self, request, object_id, extra_context=None):
        try:
            return super().delete_view(  # type: ignore[misc]
                request, object_id, extra_context
            )
        except HardEraseRefused as exc:
            return HttpResponseForbidden(str(exc), content_type="text/plain")

    def changelist_view(self, request, extra_context=None):
        try:
            # delete_selected writes its admin LogEntry BEFORE delete_queryset.
            # Roll that back too, rather than recording a deletion we refused.
            with transaction.atomic(using=router.db_for_write(self.model)):
                return super().changelist_view(  # type: ignore[misc]
                    request, extra_context
                )
        except HardEraseRefused as exc:
            return HttpResponseForbidden(str(exc), content_type="text/plain")
