"""Pydantic input models for AgentDefinition service layer.

These types define the structured credential input contract between
views/serializers and the service functions in
``simulate.services.agent_definition``.
"""

from collections.abc import Collection, Mapping
from typing import Any

from pydantic import BaseModel, Field


class ProviderCredentialsInput(BaseModel):
    """Credential payload for :func:`simulate.services.agent_definition.sync_provider_credentials`.

    Captures every field that can land in a ``ProviderCredentials`` row,
    regardless of provider. ``provider`` is the discriminator:

    - ``livekit`` / ``livekit_bridge`` → uses the six ``livekit_*`` fields.
    - ``retell`` / default (``vapi``) → uses ``api_key`` + ``assistant_id``.

    Fields are ``Optional`` because DRF may or may not include them in
    ``validated_data`` depending on the request payload. Missing values are
    treated as "don't touch" by the sync logic (secrets are never cleared
    by a missing key).
    """

    provider: str
    api_key: str | None = Field(default=None, repr=False)
    assistant_id: str | None = None
    livekit_url: str | None = None
    livekit_api_key: str | None = Field(default=None, repr=False)
    livekit_api_secret: str | None = Field(default=None, repr=False)
    livekit_agent_name: str | None = None
    livekit_config_json: dict[str, Any] | None = None
    livekit_max_concurrency: int | None = None
    # Vapi only: the assistant's public key. ``None`` or blank keeps the saved
    # key; ``remove_vapi_public_key`` removes it.
    vapi_public_key: str | None = Field(default=None, repr=False)
    remove_vapi_public_key: bool = False
    provider_was_provided: bool = False

    @classmethod
    def from_request(
        cls, data: Mapping[str, Any], submitted: Collection[str], fallback: str
    ) -> "ProviderCredentialsInput":
        """Keep explicit nulls and blanks, but not a serializer's defaults."""
        fields = {k: data[k] for k in cls.model_fields if k in submitted and k in data}
        fields["provider"] = fields.get("provider", fallback) or ""
        fields["provider_was_provided"] = "provider" in submitted
        if "vapi_public_key" in submitted and data.get("vapi_public_key") is None:
            fields["remove_vapi_public_key"] = True
        return cls.model_validate(fields)
