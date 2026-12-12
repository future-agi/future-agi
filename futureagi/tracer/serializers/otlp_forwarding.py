from rest_framework import serializers

from tracer.services.otlp_forwarding import EndpointRejected, validate_endpoint_url

MAX_HEADERS = 32
MAX_HEADER_BYTES = 8 * 1024  # per header (name + value) and in total


class OtlpForwardingWriteSerializer(serializers.Serializer):
    endpoint_url = serializers.CharField(max_length=2048)
    headers = serializers.DictField(
        child=serializers.CharField(allow_blank=True, trim_whitespace=False),
        required=False,
        allow_empty=True,
    )
    enabled = serializers.BooleanField()
    sampling_ratio = serializers.FloatField(min_value=0.0, max_value=1.0)

    def validate_headers(self, value):
        if len(value) > MAX_HEADERS:
            raise serializers.ValidationError(f"At most {MAX_HEADERS} headers allowed.")
        total = 0
        for name, val in value.items():
            size = len(str(name).encode()) + len(str(val).encode())
            if size > MAX_HEADER_BYTES:
                raise serializers.ValidationError(
                    f"Each header must be at most {MAX_HEADER_BYTES} bytes."
                )
            total += size
        if total > MAX_HEADER_BYTES:
            raise serializers.ValidationError(
                f"Headers must total at most {MAX_HEADER_BYTES} bytes."
            )
        return value

    def validate_endpoint_url(self, value):
        try:
            validate_endpoint_url(value.strip())
        except EndpointRejected as exc:
            raise serializers.ValidationError(str(exc)) from exc
        return value.strip()


class OtlpForwardingReadSerializer(serializers.Serializer):
    endpoint_url = serializers.CharField()
    enabled = serializers.BooleanField()
    sampling_ratio = serializers.FloatField()
    has_headers = serializers.BooleanField()


class OtlpForwardingTestResultSerializer(serializers.Serializer):
    ok = serializers.BooleanField()
    status_code = serializers.IntegerField(required=False)
    error = serializers.CharField(required=False)
