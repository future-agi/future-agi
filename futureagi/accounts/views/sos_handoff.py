from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.serializers.contracts import (
    ACCOUNTS_ERROR_RESPONSES,
    AccountsTokenPairResponseSerializer,
    SosHandoffExchangeRequestSerializer,
)
from accounts.services.sos_service import redeem_handoff_code
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods


class SosHandoffExchangeView(APIView):
    """POST /accounts/sos/exchange/ - Exchange a support hand-off code for the
    session's tokens. Each code works once, for a few minutes after it is made."""

    permission_classes = [AllowAny]
    authentication_classes = []
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=SosHandoffExchangeRequestSerializer,
        responses={
            200: AccountsTokenPairResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        tokens = redeem_handoff_code(request.validated_data["code"])
        if tokens is None:
            return self._gm.bad_request(
                "This support link has expired or was already used."
            )
        return Response(tokens)
