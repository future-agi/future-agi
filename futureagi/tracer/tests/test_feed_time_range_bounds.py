import pytest

from tracer.serializers.feed import (
    MAX_FEED_TIME_RANGE_DAYS,
    FeedListQuerySerializer,
    FeedStatsQuerySerializer,
)

QUERY_SERIALIZERS = (FeedListQuerySerializer, FeedStatsQuerySerializer)


@pytest.mark.parametrize("serializer_class", QUERY_SERIALIZERS)
@pytest.mark.parametrize("time_range_days", [1, 30, MAX_FEED_TIME_RANGE_DAYS])
def test_feed_query_serializers_accept_safe_time_ranges(
    serializer_class, time_range_days
):
    serializer = serializer_class(data={"time_range_days": time_range_days})

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["time_range_days"] == time_range_days
    assert serializer.fields["time_range_days"].max_value is None


@pytest.mark.parametrize("serializer_class", QUERY_SERIALIZERS)
@pytest.mark.parametrize("time_range_days", [MAX_FEED_TIME_RANGE_DAYS + 1, 10**12])
def test_feed_query_serializers_reject_unsafe_time_ranges(
    serializer_class, time_range_days
):
    serializer = serializer_class(data={"time_range_days": time_range_days})

    assert not serializer.is_valid()
    assert serializer.errors["time_range_days"] == [
        f"Time range cannot exceed {MAX_FEED_TIME_RANGE_DAYS} days."
    ]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url",
    [
        "/tracer/feed/issues/",
        "/tracer/feed/issues/stats/",
    ],
)
def test_feed_endpoints_return_400_for_unsafe_time_ranges(
    auth_client, monkeypatch, url
):
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *args, **kwargs: None)

    response = auth_client.get(url, {"time_range_days": 10**12})

    assert response.status_code == 400, response.data
    assert response.data["details"]["time_range_days"] == [
        f"Time range cannot exceed {MAX_FEED_TIME_RANGE_DAYS} days."
    ]
