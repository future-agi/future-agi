from rest_framework import serializers

from accounts.models import Organization


class OrganizationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Organization
        # The waitlist gate value is internal; user-info exposes waitlist_status.
        exclude = ["waitlist_gated"]
