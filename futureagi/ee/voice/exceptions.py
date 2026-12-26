import json


class CallDataFetchError(Exception):
    """The final call read failed before any provider data was stored."""


class PermanentCallDataFetchError(CallDataFetchError):
    """The final call read cannot be retried."""


class VapiCallDataFetchError(CallDataFetchError):
    """The final VAPI call read failed before any provider data was stored."""


class VapiPermanentCallDataFetchError(
    VapiCallDataFetchError, PermanentCallDataFetchError
):
    """The final VAPI call read cannot be retried."""


class CallNotPlacedError(RuntimeError):
    """An outbound call failed before the provider dialled, so it can be retried."""


class VapiApiError(Exception):
    """Raised when a VAPI API call returns a non-success status code."""

    def __init__(
        self,
        message: str,
        status_code: int,
        action: str,
        response_body: str = "",
    ):
        self.status_code = status_code
        self.action = action
        self.response_body = response_body
        super().__init__(message)

    def get_provider_message(self) -> str | None:
        """Extract the provider's error message from response_body JSON."""
        if not self.response_body:
            return None
        try:
            data = json.loads(self.response_body)
            msg = data.get("message")
            if isinstance(msg, str) and msg.strip():
                return msg.strip()
        except (json.JSONDecodeError, AttributeError):
            pass
        return None
