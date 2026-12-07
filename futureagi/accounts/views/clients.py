"""API views for workspace API client libraries and deprecation status."""

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.selectors.client_usage import client_libraries_for
from accounts.serializers.clients import ClientLibrariesResponseSerializer
from accounts.serializers.contracts import ACCOUNTS_ERROR_RESPONSES
from tfc.utils.api_contracts import validated_request


class ClientLibrariesView(APIView):
    """List API client libraries seen in the caller's workspace over the last 30 days."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={200: ClientLibrariesResponseSerializer, **ACCOUNTS_ERROR_RESPONSES}
    )
    def get(self, request: Request) -> Response:
        workspace = getattr(request, "workspace", None)
        payload = client_libraries_for(workspace)
        serializer = ClientLibrariesResponseSerializer(payload)
        return Response(serializer.data, status=status.HTTP_200_OK)
