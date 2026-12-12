"""Request and response contracts of the hosted connect link mint
(agentcc/docs/HOSTED-CONNECT-END-USERS.md)."""

from rest_framework import serializers

from agentcc.services.hosted_connect import (
    MAX_REDIRECT_CHARS,
    MAX_RETURN_URL_CHARS,
    PROOF_MAX_CHARS,
)


class _StrictString(serializers.CharField):
    """A JSON string, as given: no number coercion and no trimming."""

    def __init__(self, **kwargs):
        kwargs.setdefault("trim_whitespace", False)
        kwargs.setdefault("allow_blank", True)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class HostedConnectLinkRequestSerializer(serializers.Serializer):
    external_user_id = _StrictString(
        max_length=256,
        help_text="Your own id for your end user: 1-128 characters of "
        "A-Z a-z 0-9 . _ : @ -. Opaque to Future AGI.",
    )
    server_id = _StrictString(
        max_length=64,
        help_text="One of the organization's MCP servers whose credential mode "
        "is per_user.",
    )
    return_url = _StrictString(
        max_length=MAX_RETURN_URL_CHARS,
        allow_blank=False,
        help_text="Where the hosted page sends the browser that opens the link, "
        "with the connect proof in the URL fragment. Its origin (scheme, host "
        "and port) must equal one of the organization's registered return "
        "origins.",
    )
    success_redirect_uri = _StrictString(
        max_length=MAX_REDIRECT_CHARS,
        required=False,
        help_text="Where the hosted page sends the end user after connecting. "
        "Must equal one of the organization's allow-listed URLs.",
    )


class HostedConnectLinkResultSerializer(serializers.Serializer):
    url = serializers.CharField(
        help_text="The hosted connect page for this end user. Single use."
    )
    link_id = serializers.UUIDField(
        help_text="Names this link when your backend confirms the connection "
        "for the user it signed in."
    )
    expires_at = serializers.DateTimeField(
        help_text="When the link stops working (10 minutes after minting)."
    )


class HostedConnectLinkResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = HostedConnectLinkResultSerializer()


class HostedConnectConfirmRequestSerializer(serializers.Serializer):
    external_user_id = _StrictString(
        max_length=256,
        help_text="The end user this link was minted for, as your backend "
        "signed them in. A different id is refused.",
    )
    connect_proof = _StrictString(
        max_length=PROOF_MAX_CHARS,
        allow_blank=False,
        help_text="The one-time proof the opening browser carried to your app "
        "in the return URL's fragment. Spent by a successful confirm.",
    )


class HostedConnectConfirmResultSerializer(serializers.Serializer):
    confirmed = serializers.BooleanField()


class HostedConnectConfirmResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = HostedConnectConfirmResultSerializer()


class HostedConnectAppProfileSerializer(serializers.Serializer):
    """The app profile in a settings ``PUT``: every key optional, null or ""
    for not set. The whole object replaces the stored profile."""

    website = _StrictString(
        required=False,
        allow_null=True,
        help_text="The app's website: an absolute https URL on a public host, "
        "at most 2048 characters, no userinfo or fragment. Its client's "
        "client_uri.",
    )
    logo_png = _StrictString(
        required=False,
        allow_null=True,
        help_text="The app's logo: a base64 PNG of at most 64 KiB, 16 to 1024 "
        "pixels on each side. Served from Future AGI as its client's logo_uri.",
    )
    terms_url = _StrictString(
        required=False,
        allow_null=True,
        help_text="The app's terms of service page (its client's tos_uri), "
        "the same kind of URL as website.",
    )
    privacy_url = _StrictString(
        required=False,
        allow_null=True,
        help_text="The app's privacy policy page (its client's policy_uri), "
        "the same kind of URL as website.",
    )

    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = sorted(str(k) for k in data if k not in self.fields)
            if unknown:
                raise serializers.ValidationError(
                    {key: ["Unknown field."] for key in unknown}
                )
        return super().to_internal_value(data)


class HostedConnectSettingsSerializer(serializers.Serializer):
    return_origins = serializers.ListField(
        child=serializers.JSONField(),
        max_length=20,
        help_text="The origins a link's return_url may name: bare https "
        "origins (scheme, host, optional port; no path, query or userinfo).",
    )
    app = HostedConnectAppProfileSerializer(
        required=False,
        allow_null=True,
        help_text="The app's profile, shown on a vendor's consent page. "
        "Omitted: the stored profile stays. null or {}: it is cleared.",
    )


class HostedConnectAppProfileResultSerializer(serializers.Serializer):
    website = serializers.CharField(allow_null=True)
    terms_url = serializers.CharField(allow_null=True)
    privacy_url = serializers.CharField(allow_null=True)
    has_logo = serializers.BooleanField(
        help_text="Whether a logo is set. Its bytes are never echoed."
    )


class HostedConnectSettingsResultSerializer(serializers.Serializer):
    return_origins = serializers.ListField(child=serializers.CharField())
    app = HostedConnectAppProfileResultSerializer()


class HostedConnectSettingsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = HostedConnectSettingsResultSerializer()


class EndUserConnectionSerializer(serializers.Serializer):
    """One end-user connection, value-free: no token, header or issuer."""

    id = serializers.CharField()
    external_user_id = serializers.CharField()
    server_id = serializers.CharField()
    status = serializers.CharField()
    connected_at = serializers.DateTimeField()


class EndUserConnectionPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    results = EndUserConnectionSerializer(many=True)


class EndUserConnectionPageResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = EndUserConnectionPageSerializer()


class EndUserConnectionsRevokedSerializer(serializers.Serializer):
    revoked = serializers.IntegerField()
    gateway_synced = serializers.BooleanField()
    cleanup_pending = serializers.BooleanField()


class EndUserConnectionsRevokedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = EndUserConnectionsRevokedSerializer()
