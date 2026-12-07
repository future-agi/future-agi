from rest_framework import serializers

from accounts.services.credentials_since_invite import KINDS


class CredentialSinceInviteSerializer(serializers.Serializer):
    """One API key or MCP grant: what it is and when it was made, never the
    key or token itself."""

    id = serializers.UUIDField()
    kind = serializers.ChoiceField(choices=KINDS)
    name = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    created_at = serializers.DateTimeField()


class CredentialsSinceInviteResponseSerializer(serializers.Serializer):
    since = serializers.DateTimeField(allow_null=True)
    mailbox_confirmed = serializers.BooleanField()
    items = CredentialSinceInviteSerializer(many=True)


class CredentialRevokeRequestSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=KINDS)
    id = serializers.UUIDField()


class CredentialRevokeResponseSerializer(serializers.Serializer):
    revoked = serializers.IntegerField()
