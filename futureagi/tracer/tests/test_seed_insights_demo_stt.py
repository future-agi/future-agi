"""The demo seed's speech-to-text story (SPEC-v8-why F): English calls all
on nova-3, most Spanish calls on nova-3-medical, which mishears them. Asked
as Spanish vs English, the model's mix explains the gap, so the group
comparison names the model as its cause."""

import random
from datetime import UTC, datetime

from tracer.management.commands import seed_insights_demo as seed
from tracer.services.why import explain, groups, lanes

DAY = datetime(2026, 11, 25, tzinfo=UTC)
SPLIT = {"key": "attr:language", "a": "Spanish", "b": "English"}
STT = "stt_model"


def _calls(count=6000):
    """``count`` voice calls as the seed stamps them: a language drawn
    78/22, about 5% misheard, the story putting most misheard calls on
    Spanish, then the speech-to-text model."""
    rng = random.Random(25)
    calls = []
    for i in range(count):
        language = "Spanish" if rng.random() < 0.22 else "English"
        short = "misheard" if rng.random() < 0.05 else ""
        attrs = seed.story_attrs("voice", i, short, {"language": language})
        attrs = seed.stt_model_attrs("voice", i, short, attrs)
        calls.append((attrs, short == "misheard"))
    return calls


def _cells(calls):
    """``{model: [n0, s0, q0, n1, s1, q1]}``, English side 0 and Spanish
    side 1, each misheard call reading 100, as ``groups.lane_cells`` does."""
    cells: dict = {}
    for attrs, misheard in calls:
        cell = cells.setdefault(attrs[STT], [0, 0.0, 0.0, 0, 0.0, 0.0])
        at = 3 if attrs["language"] == "Spanish" else 0
        reading = 100.0 if misheard else 0.0
        cell[at] += 1
        cell[at + 1] += reading
        cell[at + 2] += reading * reading
    return cells


def _rate(calls, **match):
    chosen = [
        misheard
        for attrs, misheard in calls
        if all(attrs.get(key) == value for key, value in match.items())
    ]
    return 100 * sum(chosen) / len(chosen), len(chosen)


def test_english_calls_all_run_nova_3_and_most_spanish_ones_nova_3_medical():
    calls = _calls()
    english = [attrs[STT] for attrs, _ in calls if attrs["language"] == "English"]
    spanish = [attrs[STT] for attrs, _ in calls if attrs["language"] == "Spanish"]
    assert set(english) == {"nova-3"}
    assert 0.78 < spanish.count("nova-3-medical") / len(spanish) < 0.92
    # Nearly every misheard Spanish call ran the new model.
    misheard = [
        attrs[STT] for attrs, short in calls if short and attrs["language"] == "Spanish"
    ]
    assert misheard.count("nova-3-medical") / len(misheard) > 0.9
    # The same call always gets the same model, the input untouched, and
    # another project's calls get none. The LLM's own ``model`` is left be,
    # so no cheaper route ever names a speech-to-text model.
    attrs = {"language": "Spanish", "model": "gpt-5.1-mini"}
    first = seed.stt_model_attrs("voice", 7, "misheard", attrs)
    assert seed.stt_model_attrs("voice", 7, "misheard", attrs) == first
    assert first["model"] == "gpt-5.1-mini"
    assert attrs == {"language": "Spanish", "model": "gpt-5.1-mini"}
    assert seed.stt_model_attrs("support", 7, "", attrs) == attrs


def test_spanish_vs_english_names_the_speech_to_text_model_as_the_cause():
    calls = _calls()
    spanish, n_spanish = _rate(calls, language="Spanish")
    english, n_english = _rate(calls, language="English")
    still_old, _ = _rate(calls, language="Spanish", stt_model="nova-3")
    moved, _ = _rate(calls, language="Spanish", stt_model="nova-3-medical")
    # Spanish calls still on nova-3 are misheard far less than those moved.
    assert moved > 3 * still_old
    change = groups.read(
        [{"t": DAY, "value": spanish, "n": n_spanish}],
        [{"t": DAY, "value": english, "n": n_english}],
        SPLIT,
        unit="%",
    )
    assert change["is_noise"] is False
    split = groups.lane_split(_cells(calls), rate=True)
    assert split["shared"] is True
    # The group comparison reads the attribute on the Model & provider lane.
    lane = next(row for row in groups.LANE_KEYS if row[0] == STT)
    key, lane_name, word = lane
    assert lane_name == "model"
    read_lanes = [{"key": key, "lane": lane_name, "word": word, "split": split}]
    assert groups.pick_lane(read_lanes) is read_lanes[0]
    decomposed = {
        "segment_key": f"attr:{STT}",
        "split": {**split, "unit": "%"},
        "lanes": [{"lane": "model", "mix": split["mix_part"]}],
        "lane": "model",
        "word": word,
        "reason": None,
    }
    sources = lanes.source_states(dict.fromkeys(lanes.LANES, "from fixtures"))
    result = groups.decide(
        change, decomposed, sources, [], metric="misheard", unit="%", units="calls"
    )
    assert result["verdict"]["kind"] == explain.CAUSE
    assert result["verdict"]["headline"].startswith(
        "Spanish on Speech-to-text model nova-3-medical · "
    )
    steps = result["waterfall"]
    assert [step["label"] for step in steps] == [
        "English",
        "Speech-to-text model nova-3-medical",
        "Not explained",
        "Spanish",
    ]
    assert steps[1]["source"] == "model"
    # The model's mix carries most of the gap.
    assert abs(steps[1]["d"]) > 0.8 * abs(change["onset"]["delta"])
