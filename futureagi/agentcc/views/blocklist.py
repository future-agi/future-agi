import structlog
from rest_framework.decorators import action
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from accounts.permissions import RefusesSupportSession
from agentcc.models.blocklist import AgentccBlocklist
from agentcc.permissions import GatewaySettingsWritePermissionMixin
from agentcc.serializers.blocklist import AgentccBlocklistSerializer
from agentcc.services.keyword_blocklist_rules import STORED_BLOCKLIST_WRITE_REFUSED
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


class AgentccBlocklistViewSet(
    GatewaySettingsWritePermissionMixin, BaseModelViewSetMixinWithUserOrg, ModelViewSet
):
    """CRUD for named word blocklists. Org-scoped."""

    permission_classes = [IsAuthenticated]
    serializer_class = AgentccBlocklistSerializer
    queryset = AgentccBlocklist.no_workspace_objects.all()
    _gm = GeneralMethods()

    def get_permissions(self):
        # Support sessions may read blocklists, not change them.
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()
            serializer = AgentccBlocklistSerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except Exception as e:
            logger.exception("blocklist_list_error", error=str(e))
            return self._gm.bad_request(str(e))

    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            return self._gm.success_response(AgentccBlocklistSerializer(instance).data)
        except Exception as e:
            logger.exception("blocklist_retrieve_error", error=str(e))
            return self._gm.not_found("Blocklist not found")

    def _refuse_stored_write(self):
        return self._gm.bad_request(STORED_BLOCKLIST_WRITE_REFUSED)

    def create(self, request, *args, **kwargs):
        return self._refuse_stored_write()

    def update(self, request, *args, **kwargs):
        return self._refuse_stored_write()

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            instance.delete()
            return self._gm.success_response({"deleted": True})
        except Exception as e:
            logger.exception("blocklist_delete_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=True, methods=["post"], url_path="add-words")
    def add_words(self, request, pk=None):
        """Add words to the blocklist (deduplicates)."""
        return self._refuse_stored_write()

    @action(detail=True, methods=["post"], url_path="remove-words")
    def remove_words(self, request, pk=None):
        """Remove words from the blocklist."""
        return self._refuse_stored_write()
