"""Unit tests for Phase 2 visual replay panels (build_visual_evidence + withholding + anti-leak)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.services import browser_surface
from simulate.views import run_results_v3


def _resolve_passthrough(
    url: str, key: str | None = None, *, organization_id: str = ""
) -> str | None:
    if url:
        return url
    if key:
        return f"https://signed.example.com/{key}"
    return None


def test_build_visual_evidence_returns_none_when_empty() -> None:
    call = SimpleNamespace(call_metadata={"alk_visual_artifacts": {}})
    assert browser_surface.build_visual_evidence(call) is None


@pytest.mark.parametrize(
    ("panel_key", "panel_payload"),
    [
        (
            "document_grade",
            {
                "editor": "figma",
                "total": 0.89,
                "structure": 0.92,
                "visual": 0.85,
                "order": 1.0,
                "background": 0.96,
                "gate": 1.0,
                "reward_version": "v3",
                "elements": [
                    {
                        "gt_id": "gt-1",
                        "matched_id": "el-1",
                        "score": 0.95,
                        "content": 1.0,
                        "geometry": 0.91,
                        "style": 0.94,
                        "note": "ok",
                    }
                ],
            },
        ),
        (
            "geo_replay",
            {
                "minimap": {"url": "https://cdn.example.com/map.png"},
                "pins": [{"lat": 41.38, "lon": 2.17, "label": "harbor"}],
                "guess": {"lat": 41.39, "lon": 2.18, "country": "Spain"},
                "truth": {"lat": 41.385, "lon": 2.173, "country": "Spain"},
                "distance_km": 0.8,
                "country_hit": True,
                "region_hit": True,
                "cost_ledger": {"n_looks": 2, "n_maps": 1},
                "attribution": {
                    "creator_username": "mapper1",
                    "licence": "CC-BY-SA-4.0",
                    "source": "Mapillary",
                    "credit_line": "Imagery © mapper1 / Mapillary (CC BY-SA 4.0)",
                },
            },
        ),
        (
            "proof_trace",
            {
                "verdict_line": "Your solution is okay!",
                "permitted_axioms": ["Classical.choice", "Quot.sound", "propext"],
                "axiom_check_passed": True,
                "kernel_replay_passed": True,
                "axiom_outcome": "clean",
            },
        ),
        (
            "aesthetic_verdict",
            {
                "render_url": "https://cdn.example.com/art.png",
                "render_sha256": "b" * 64,
                "admissible": True,
                "violations": [],
                "paint_fraction": 0.18,
                "judge_id": "rubric_mock_v1",
                "judged": False,
                "quality_scored": False,
            },
        ),
    ],
)
def test_build_visual_evidence_non_empty_guard_triggers_for_each_phase2_panel(
    panel_key: str,
    panel_payload: dict[str, object],
) -> None:
    """Each of the 4 Phase 2 panels alone must satisfy the any([...]) guard."""
    call = SimpleNamespace(
        call_metadata={
            "alk_visual_artifacts": {
                panel_key: panel_payload,
            }
        }
    )
    with patch.object(
        browser_surface, "_resolve_media_url", side_effect=_resolve_passthrough
    ):
        evidence = browser_surface.build_visual_evidence(call)

    assert evidence is not None
    assert evidence[panel_key] is not None


def test_document_grade_strips_reference_text_and_secret_paths() -> None:
    call = SimpleNamespace(
        call_metadata={
            "alk_visual_artifacts": {
                "document_grade": {
                    "editor": "Inkscape",
                    "total": 0.77,
                    "structure": 0.8,
                    "visual": 0.72,
                    "order": 0.9,
                    "background": 0.88,
                    "gate": 1.0,
                    "reward_version": "v1",
                    "reference_document": {"elements": [{"text": "SECRET_REF"}]},
                    "reference_text": "DO_NOT_LEAK",
                    "secret_path": "/sealed/verifier/ref.json",
                    "ground_truth": {"secret": True},
                    "elements": [
                        {
                            "gt_id": "gt-hero",
                            "matched_id": "el-2",
                            "score": 0.81,
                            "content": 0.9,
                            "geometry": 0.75,
                            "style": 0.78,
                            "note": "aligned",
                            "reference_text": "LEAK_IN_ELEMENT",
                            "secret_path": "/sealed/el.json",
                        }
                    ],
                }
            }
        }
    )
    evidence = browser_surface.build_visual_evidence(call)
    assert evidence is not None
    grade = evidence["document_grade"]
    assert grade["editor"] == "inkscape"
    assert grade["reward_version"] == "v1"
    assert grade["terms"]["structure"] == 0.8
    assert grade["gate"] == 1.0
    assert len(grade["elements"]) == 1
    assert grade["elements"][0]["gt_id"] == "gt-hero"

    serialized = str(grade)
    for forbidden in ("SECRET_REF", "DO_NOT_LEAK", "/sealed/", "LEAK_IN_ELEMENT"):
        assert forbidden not in serialized
    for forbidden_key in (
        "reference_document",
        "reference_text",
        "secret_path",
        "ground_truth",
    ):
        assert forbidden_key not in grade
        assert forbidden_key not in grade["elements"][0]


def test_proof_trace_strips_reference_and_gold_proof_recursively() -> None:
    call = SimpleNamespace(
        call_metadata={
            "alk_visual_artifacts": {
                "proof_trace": {
                    "verdict_line": "Your solution is okay!",
                    "permitted_axioms": ["Classical.choice", "Quot.sound", "propext"],
                    "axiom_check_passed": True,
                    "kernel_replay_passed": True,
                    "axiom_outcome": "clean",
                    "reference_proof": "theorem secret := by exact rfl",
                    "gold_proof": "theorem gold := by simp",
                    "reference_solution": "SECRET_SOLUTION",
                    "marking_scheme": "SECRET_SCHEME",
                }
            }
        }
    )
    evidence = browser_surface.build_visual_evidence(call)
    assert evidence is not None
    trace = evidence["proof_trace"]

    assert trace["verdict_line"] == "Your solution is okay!"
    assert trace["permitted_axioms_ok"] is True
    assert trace["kernel_result"] == "passed"
    assert trace["sorry_or_axiom_outcome"] == "clean"
    for forbidden_key in (
        "reference_proof",
        "gold_proof",
        "reference_solution",
        "marking_scheme",
    ):
        assert forbidden_key not in trace
    serialized = str(trace)
    for secret in (
        "theorem secret",
        "theorem gold",
        "SECRET_SOLUTION",
        "SECRET_SCHEME",
    ):
        assert secret not in serialized


def test_geo_replay_hides_truth_when_non_terminal_and_preserves_mapillary_attribution() -> (
    None
):
    non_terminal_call = SimpleNamespace(
        call_metadata={
            "alk_visual_artifacts": {
                "geo_replay": {
                    "is_terminal": False,
                    "minimap": {
                        "url": "https://cdn.example.com/geo/step1.png",
                        "reveal_truth": False,
                    },
                    "pins": [{"lat": 35.6762, "lon": 139.6503, "label": "Tokyo"}],
                    "truth": {"lat": 35.68, "lon": 139.65, "country": "Japan"},
                    "attribution": {
                        "creator_username": "street_mapper",
                        "licence": "CC-BY-SA-4.0",
                        "source": "Mapillary",
                    },
                }
            }
        }
    )
    with patch.object(
        browser_surface, "_resolve_media_url", side_effect=_resolve_passthrough
    ):
        evidence = browser_surface.build_visual_evidence(non_terminal_call)

    assert evidence is not None
    geo = evidence["geo_replay"]
    assert geo["truth"] is None
    assert geo["minimap"]["url"] == "https://cdn.example.com/geo/step1.png"
    assert "Mapillary" in geo["attribution"]["credit_line"]
    assert "CC-BY-SA-4.0" in geo["attribution"]["credit_line"]


def test_withhold_call_detail_strips_all_four_phase2_replay_panels() -> None:
    fake_call = SimpleNamespace(
        recording_url="https://cdn.example.com/rec.mp4",
        stereo_recording_url=None,
        provider_call_data={},
        call_metadata={},
        snapshots=SimpleNamespace(all=lambda: []),
    )
    visual_evidence = {
        "surface": "browser",
        "video_url": "https://cdn.example.com/rec.mp4",
        "document_grade": {"editor": "figma", "total": 0.9, "elements": []},
        "geo_replay": {
            "distance_km": 1.2,
            "truth": {"lat": 41.3, "lon": 2.1},
            "attribution": {"credit_line": "Mapillary (CC BY-SA 4.0)"},
        },
        "proof_trace": {
            "verdict_line": "Your solution is okay!",
            "permitted_axioms_ok": True,
            "kernel_result": "passed",
            "sorry_or_axiom_outcome": "clean",
        },
        "aesthetic_verdict": {
            "render_url": "https://cdn.example.com/art.png",
            "render_sha256": "c" * 64,
            "admissible": True,
            "violations": [],
            "paint_fraction": 0.2,
            "judge_id": "rubric_mock_v1",
            "judged": False,
            "quality_scored": False,
        },
    }
    data = {
        "id": "call-1",
        "recording_url": "https://cdn.example.com/rec.mp4",
        "visual_evidence": dict(visual_evidence),
    }
    added = {"visual_evidence": dict(visual_evidence)}

    run_results_v3._withhold_call_detail(fake_call, data, added, every_url=False)

    ve_after = data["visual_evidence"]
    assert isinstance(ve_after, dict)
    for key in ("document_grade", "geo_replay", "proof_trace", "aesthetic_verdict"):
        assert key not in ve_after


def test_surface_summary_safe_float_not_shadowed_by_phase2_helper() -> None:
    """Regression for G3-P0-1: two-arg _safe_float(raw_reset, -1.0) must never be shadowed."""
    summary = browser_surface.surface_summary_from_metadata(
        {
            "surface": "browser",
            "simulated_sites": [
                {
                    "name": "shop",
                    "url": "http://127.0.0.1:8000",
                    "reset_seconds": 4.5,
                }
            ],
        }
    )
    assert summary is not None


@pytest.mark.parametrize("is_terminal_value", [None, False, "missing"])
def test_geo_replay_truth_gate_fails_closed_when_not_explicitly_terminal(
    is_terminal_value: object,
) -> None:
    geo_payload: dict[str, object] = {
        "minimap": {
            "object_key": "geo/step1.png",
            "reveal_truth": True,
            "png_base64": "iVBORw0KGgo=",
        },
        "pins": [
            {"lat": 35.6762, "lon": 139.6503, "label": "Guess Pin"},
            {"lat": 35.68, "lon": 139.65, "label": "Ground Truth"},
            {"lat": 35.681, "lon": 139.651, "label": "TRUTH_MARKER"},
        ],
        "truth": {"lat": 35.68, "lon": 139.65, "country": "Japan"},
        "distance_km": 0.4,
        "country_hit": True,
        "region_hit": True,
        "cost_ledger": {
            "n_looks": 2,
            "truth_lat": 35.68,
            "referenceProof": "secret",
        },
        "attribution": {
            "creator_username": "street_mapper",
            "licence": "CC-BY-SA-4.0",
            "source": "Mapillary",
        },
    }
    if is_terminal_value != "missing":
        geo_payload["is_terminal"] = is_terminal_value

    call = SimpleNamespace(
        call_metadata={"alk_visual_artifacts": {"geo_replay": geo_payload}}
    )
    with patch.object(
        browser_surface, "_resolve_media_url", side_effect=_resolve_passthrough
    ):
        evidence = browser_surface.build_visual_evidence(call)

    assert evidence is not None
    geo = evidence["geo_replay"]
    assert geo["truth"] is None
    assert geo["distance_km"] is None
    assert geo["country_hit"] is None
    assert geo["region_hit"] is None
    assert geo["minimap"] is None
    assert [p["label"] for p in geo["pins"]] == ["Guess Pin"]
    assert geo["cost_ledger"] == {"n_looks": 2}


def test_geo_replay_reveals_truth_only_when_is_terminal_is_true() -> None:
    call = SimpleNamespace(
        call_metadata={
            "alk_visual_artifacts": {
                "geo_replay": {
                    "is_terminal": True,
                    "pins": [
                        {"lat": 35.6762, "lon": 139.6503, "label": "Guess"},
                        {"lat": 35.68, "lon": 139.65, "label": "Truth"},
                    ],
                    "truth": {"lat": 35.68, "lon": 139.65, "country": "Japan"},
                    "distance_km": 0.4,
                    "country_hit": True,
                }
            }
        }
    )
    evidence = browser_surface.build_visual_evidence(call)
    assert evidence is not None
    geo = evidence["geo_replay"]
    assert geo["truth"] == {
        "lat": 35.68,
        "lon": 139.65,
        "country": "Japan",
        "subregion": None,
    }
    assert len(geo["pins"]) == 2
    assert geo["distance_km"] == 0.4


@pytest.mark.parametrize("held_out_value", ["missing", None, True])
def test_proof_trace_omits_challenge_unless_held_out_is_explicitly_false(
    held_out_value: object,
) -> None:
    payload: dict[str, object] = {
        "verdict_line": "ok",
        "challenge": "theorem blind_problem : 1 = 1 := by sorry",
    }
    if held_out_value != "missing":
        payload["held_out"] = held_out_value
    call = SimpleNamespace(
        call_metadata={"alk_visual_artifacts": {"proof_trace": payload}}
    )
    evidence = browser_surface.build_visual_evidence(call)
    assert evidence is not None
    assert "challenge" not in evidence["proof_trace"]


def test_proof_trace_emits_challenge_when_held_out_is_false() -> None:
    call = SimpleNamespace(
        call_metadata={
            "alk_visual_artifacts": {
                "proof_trace": {
                    "verdict_line": "ok",
                    "held_out": False,
                    "challenge": "theorem train_problem : 1 = 1 := by sorry",
                }
            }
        }
    )
    evidence = browser_surface.build_visual_evidence(call)
    assert evidence is not None
    assert (
        evidence["proof_trace"]["challenge"]
        == "theorem train_problem : 1 = 1 := by sorry"
    )


def test_aesthetic_verdict_and_strip_forbidden_keys_recurse_lists_tuples_and_mixed_case() -> (
    None
):
    call = SimpleNamespace(
        call_metadata={
            "alk_visual_artifacts": {
                "aesthetic_verdict": {
                    "render_url": "https://cdn.example.com/art.png",
                    "admissible": True,
                    "breakdown": {
                        "composition": 0.9,
                        "reference_render": "gs://secret/ref.png",
                        "referenceRender": "gs://secret/ref2.png",
                        "Reference-Solution": "SECRET_SOL",
                        "TRUTH": "SECRET_TRUTH",
                        "Expected": "SECRET_EXP",
                        "Gold": "SECRET_GOLD",
                        "answer": "SECRET_ANS",
                        "nested_list": [
                            {"score": 0.8, "referenceProof": "SECRET_PROOF"},
                        ],
                        "nested_tuple": (
                            {
                                "score": 0.7,
                                "goldProof": "SECRET_GOLD_PROOF",
                                "marking_scheme": "SECRET_MS",
                            },
                        ),
                    },
                }
            }
        }
    )
    with patch.object(
        browser_surface, "_resolve_media_url", side_effect=_resolve_passthrough
    ):
        evidence = browser_surface.build_visual_evidence(call)

    assert evidence is not None
    breakdown = evidence["aesthetic_verdict"]["breakdown"]
    assert breakdown["composition"] == 0.9
    assert breakdown["nested_list"] == [{"score": 0.8}]
    assert breakdown["nested_tuple"] == ({"score": 0.7},)
    serialized = str(breakdown)
    for leaked in (
        "gs://secret",
        "SECRET_SOL",
        "SECRET_TRUTH",
        "SECRET_EXP",
        "SECRET_GOLD",
        "SECRET_ANS",
        "SECRET_PROOF",
        "SECRET_MS",
    ):
        assert leaked not in serialized


# --- which stored objects a call detail links to ---------------------------------------

_ORGANIZATION = "11111111-1111-4111-8111-111111111111"
_OTHER_ORGANIZATION = "22222222-2222-4222-8222-222222222222"
_DIGEST = "a" * 64
_OWN_MEDIA = f"harness-trial-media/{_ORGANIZATION}/job-1/{_DIGEST}"
_NOT_OWN_MEDIA = (
    f"harness-trial-media/{_OTHER_ORGANIZATION}/job-1/{_DIGEST}",
    f"harness-trial-media/{_ORGANIZATION}0/job-1/{_DIGEST}",
    f"harness-trial-media/{_ORGANIZATION}/../{_OTHER_ORGANIZATION}/{_DIGEST}",
    f"harness-trial-media/{_ORGANIZATION}//{_DIGEST}",
    f"harness-releases/system/suite/{_DIGEST}.tar.gz",
    f"harness-sources/{_ORGANIZATION}/{_DIGEST}.tar.gz",
)


def _call_of(organization_id: str | None, metadata: dict[str, object]) -> object:
    return SimpleNamespace(
        call_metadata=metadata,
        test_execution=SimpleNamespace(
            run_test=SimpleNamespace(organization_id=organization_id)
        ),
    )


def _evidence_and_signed(call: object) -> tuple[dict | None, list[str]]:
    with patch(
        "simulate.services.hosted_harness_ingestion.artifact_read_url",
        side_effect=lambda key: f"https://signed.example.com/{key}",
    ) as sign:
        evidence = browser_surface.build_visual_evidence(call)
    return evidence, [one.args[0] for one in sign.call_args_list]


@pytest.mark.parametrize("source", ["world_state", "timeline"])
@pytest.mark.parametrize(
    "key", [f"harness-releases/system/suite/{_DIGEST}.tar.gz", _OWN_MEDIA]
)
@pytest.mark.parametrize(
    ("panel", "payload"),
    [
        ("geo_replay", lambda key: {"minimap": {"object_key": key}}),
        ("geo_replay", lambda key: {"minimap_object_key": key}),
        ("aesthetic_verdict", lambda key: {"render_ref": {"object_key": key}}),
        ("aesthetic_verdict", lambda key: {"render_object_key": key}),
    ],
    ids=["minimap", "minimap_object_key", "render_ref", "render_object_key"],
)
def test_a_panel_links_no_stored_object(source, key, panel, payload) -> None:
    panels = {panel: payload(key)}
    metadata = (
        {"world_state": {"episode": panels}}
        if source == "world_state"
        else {"alk_visual_artifacts": {"timeline": {"steps": [], **panels}}}
    )

    evidence, signed = _evidence_and_signed(_call_of(_ORGANIZATION, metadata))

    assert signed == []
    assert evidence is not None
    if panel == "geo_replay":
        assert not (evidence["geo_replay"]["minimap"] or {}).get("url")
    else:
        assert evidence["aesthetic_verdict"]["render_url"] is None
    assert key not in str(evidence["geo_replay"])
    assert key not in str(evidence["aesthetic_verdict"])


def test_a_panel_shows_its_picture_by_its_url() -> None:
    episode = {
        "geo_replay": {
            "minimap": {"url": "https://cdn.example.com/map.png", "object_key": "k"}
        },
        "aesthetic_verdict": {
            "render_ref": {"url": "https://cdn.example.com/art.png", "object_key": "k"}
        },
    }

    evidence, signed = _evidence_and_signed(
        _call_of(_ORGANIZATION, {"world_state": {"episode": episode}})
    )

    assert evidence is not None
    assert evidence["geo_replay"]["minimap"]["url"] == "https://cdn.example.com/map.png"
    assert (
        evidence["aesthetic_verdict"]["render_url"] == "https://cdn.example.com/art.png"
    )
    assert signed == []


_STORED_MEDIA = [
    ("video_url", lambda key: {"recording_video": {"object_key": key}}),
    ("screenshots", lambda key: {"screenshots": [{"index": 0, "object_key": key}]}),
    ("rlds_trajectory", lambda key: {"rlds_trajectory": {"object_key": key}}),
    ("final_render_url", lambda key: {"final_render": {"object_key": key}}),
    ("final_render_url", lambda key: {"final_render_object_key": key}),
]


def _link(evidence: dict | None, field: str) -> str | None:
    value = (evidence or {}).get(field)
    if field == "screenshots":
        value = value[0] if value else None
    return value.get("url") if isinstance(value, dict) else value


@pytest.mark.parametrize(("field", "stored"), _STORED_MEDIA)
def test_a_calls_own_stored_media_is_signed(field, stored) -> None:
    metadata = {"alk_visual_artifacts": {"surface": "browser", **stored(_OWN_MEDIA)}}

    evidence, signed = _evidence_and_signed(_call_of(_ORGANIZATION, metadata))

    assert _link(evidence, field) == f"https://signed.example.com/{_OWN_MEDIA}"
    assert signed == [_OWN_MEDIA]


@pytest.mark.parametrize("key", _NOT_OWN_MEDIA)
@pytest.mark.parametrize(("field", "stored"), _STORED_MEDIA)
def test_only_the_calls_own_trial_media_is_signed(field, stored, key) -> None:
    metadata = {"alk_visual_artifacts": {"surface": "browser", **stored(key)}}

    evidence, signed = _evidence_and_signed(_call_of(_ORGANIZATION, metadata))

    assert _link(evidence, field) is None
    assert signed == []


@pytest.mark.parametrize("organization_id", [None, ""])
def test_no_stored_media_is_signed_without_the_calls_organization(
    organization_id,
) -> None:
    metadata = {
        "alk_visual_artifacts": {
            "surface": "browser",
            "recording_video": {"object_key": _OWN_MEDIA},
        }
    }

    evidence, signed = _evidence_and_signed(_call_of(organization_id, metadata))

    assert evidence is not None
    assert evidence["video_url"] is None
    assert signed == []


def test_media_stored_with_its_link_keeps_it() -> None:
    link = "https://storage.example.com/uploads/alk-harness/org/job/video"
    metadata = {
        "alk_recording_artifacts": {
            "recording_video": {
                "object_key": "alk-harness/org/job/video",
                "recording_url": link,
            }
        }
    }

    evidence, signed = _evidence_and_signed(_call_of(_ORGANIZATION, metadata))

    assert evidence is not None
    assert evidence["video_url"] == link
    assert signed == []
