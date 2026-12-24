"""Public score-config creation returns 404 for invisible or missing projects."""

import uuid
from types import SimpleNamespace

from rest_framework.exceptions import ErrorDetail

from tracer.views.public_score_configs import PublicScoreConfigListView


def _make_request(validated_data):
    return SimpleNamespace(validated_data=validated_data)


def _visible_qs(exists_result):
    return SimpleNamespace(
        filter=lambda **_kwargs: SimpleNamespace(exists=lambda: exists_result)
    )


def test_post_returns_404_when_project_not_visible(monkeypatch):
    view = PublicScoreConfigListView()
    missing_project_id = uuid.uuid4()
    monkeypatch.setattr(view, "_visible_projects", lambda _req: _visible_qs(False))

    serializer_called = []
    monkeypatch.setattr(
        "tracer.views.public_score_configs.AnnotationsLabelsSerializer",
        lambda *_args, **_kwargs: serializer_called.append(True),
    )

    response = PublicScoreConfigListView.post.__wrapped__(
        view,
        _make_request(
            {
                "name": "quality",
                "type": "thumbs_up_down",
                "project": missing_project_id,
            }
        ),
    )

    assert response.status_code == 404
    assert response.data["code"] == "not_found"
    assert response.data["message"] == "Project not found."
    assert serializer_called == []


def test_post_returns_404_when_serializer_reports_project_does_not_exist(monkeypatch):
    view = PublicScoreConfigListView()
    project_id = uuid.uuid4()
    monkeypatch.setattr(view, "_visible_projects", lambda _req: _visible_qs(True))

    class _MissingProjectSerializer:
        errors = {
            "project": [
                ErrorDetail(
                    f'Invalid pk "{project_id}" - object does not exist.',
                    code="does_not_exist",
                )
            ]
        }

        def __init__(self, **_kwargs):
            pass

        def is_valid(self):
            return False

    monkeypatch.setattr(
        "tracer.views.public_score_configs.AnnotationsLabelsSerializer",
        _MissingProjectSerializer,
    )

    response = PublicScoreConfigListView.post.__wrapped__(
        view,
        _make_request(
            {"name": "quality", "type": "thumbs_up_down", "project": project_id}
        ),
    )

    assert response.status_code == 404
    assert response.data["code"] == "not_found"
    assert response.data["message"] == "Project not found."


def test_post_keeps_400_for_non_project_validation_errors(monkeypatch):
    view = PublicScoreConfigListView()
    project_id = uuid.uuid4()
    monkeypatch.setattr(view, "_visible_projects", lambda _req: _visible_qs(True))

    class _InvalidSettingsSerializer:
        errors = {"settings": [ErrorDetail("Invalid settings.", code="invalid")]}

        def __init__(self, **_kwargs):
            pass

        def is_valid(self):
            return False

    monkeypatch.setattr(
        "tracer.views.public_score_configs.AnnotationsLabelsSerializer",
        _InvalidSettingsSerializer,
    )

    response = PublicScoreConfigListView.post.__wrapped__(
        view,
        _make_request(
            {"name": "quality", "type": "thumbs_up_down", "project": project_id}
        ),
    )

    assert response.status_code == 400
    assert response.data["code"] == "invalid_score_config"
    assert "Invalid settings." in response.data["message"]
