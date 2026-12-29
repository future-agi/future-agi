from enum import StrEnum


class GatewayFailureKind(StrEnum):
    PROVIDER_BUSY = "provider_busy"
    PROVIDER_REFUSED = "provider_refused"
    GATEWAY_DENIED = "gateway_denied"
