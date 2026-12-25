"""A finding's headline leads with its number, as the design writes it:
"<n> of <N> (<p>%) · <what happened>", at most ten words. The built-in
summary asks the thinking model for that shape, and such a headline passes
the number check when n is a count in a category of N."""

from ee.agenthub.insights import llm, report, summary

RESULT = {
    "totals": {"count": 70, "users": 60, "sessions": 70},
    "population_size": 300,
    "sample_size": 70,
    "categories": [
        {
            "id": "refund",
            "name": "Refund status",
            "level": 1,
            "description": "Customers asking where their refund is.",
            "has_children": False,
            "stats": {
                "count": 24,
                "users": 20,
                "sessions": 24,
                "turns": 70,
                "share": 24 / 70,
                "failure_rate": 9 / 24,
                "unresolved_rate": 13 / 24,
                "error_rate": 0.0,
                "outcomes": {"unresolved": 10, "abandoned": 3, "resolved": 11},
            },
            "notable": [],
        }
    ],
}


def _write(monkeypatch, reply, *, result=RESULT, units_by_category=None):
    asked = []

    def fixed(system, user, **kwargs):
        asked.append(user)
        return reply

    monkeypatch.setattr(summary, "chat_json", fixed)
    out = summary.write_summary(
        question="Where is the agent failing?",
        unit="sessions",
        agent_description="",
        result=result,
        units_by_category=units_by_category or {},
        spend=llm.Spend(),
    )
    return out, asked


def test_the_model_is_asked_for_number_first_headlines(monkeypatch):
    _, asked = _write(monkeypatch, {"findings": []})
    assert len(asked) == 1
    assert summary.HEADLINE_RULE in asked[0]
    assert "'13 of 24 (54%) · ignored the request'" in summary.HEADLINE_RULE
    # The counts such a headline leads with are given beside the rates.
    assert "Of them: 13 unresolved or abandoned, 9 with an agent failure." in asked[0]
    # A fix goes with the example that calls for it (``statements``).
    assert '"answers": [the n of each cited example that calls for it]' in asked[0]
    # A quote holds no line breaks, so nothing can be said of them.
    assert "and nothing of line breaks or indentation" in asked[0]


# "All 11 involved an agent failure", of a report that holds only failures.
def test_a_count_that_is_everythings_is_not_given(monkeypatch):
    (category,) = RESULT["categories"]
    failures = {
        **RESULT,
        "totals": {**RESULT["totals"], "failure_rate": 1.0, "unresolved_rate": 0.2},
        "categories": [
            {**category, "stats": {**category["stats"], "failure_rate": 1.0}},
            {
                **category,
                "id": "late",
                "name": "Late refund",
                "level": 2,
                "parent_id": "refund",
                "stats": {**category["stats"], "count": 8, "failure_rate": 1.0},
            },
        ],
    }
    _, asked = _write(monkeypatch, {"findings": []}, result=failures)
    assert "with an agent failure" not in asked[0]
    # What tells one category from another is.
    assert "Refund status: 24 conversations (34%), 20 users. Of them: 13 " in asked[0]
    assert "Of them: 4 unresolved or abandoned." in asked[0]


def test_a_number_first_headline_from_a_categorys_counts_is_kept(monkeypatch):
    out, _ = _write(
        monkeypatch,
        {
            "findings": [
                # Unresolved and abandoned together: no one outcome's count.
                {
                    "headline": "13 of 24 (54%) · refund left unresolved",
                    "detail": "The agent says the refund is done.",
                    "action": "Check the refund tool's reply first.",
                    "severity": "high",
                    "category_ids": ["refund"],
                },
                # The units with an agent failure.
                {
                    "headline": "9 of 24 (38%) · claimed a refund it never made",
                    "detail": "",
                    "category_ids": ["refund"],
                },
                # A count no category holds is still refused.
                {
                    "headline": "15 of 24 (63%) · refund left unresolved",
                    "detail": "",
                    "category_ids": ["refund"],
                },
            ]
        },
    )
    assert [f["headline"] for f in out["findings"]] == [
        "13 of 24 (54%) · refund left unresolved",
        "9 of 24 (38%) · claimed a refund it never made",
    ]
    assert out["dropped_points"] == 1


# 13 of 104 read "12%" in a finding and "13%" in the table beside it.
def test_a_half_is_rounded_up_in_the_words_as_it_is_on_the_page(monkeypatch):
    assert summary.whole_pct(13 / 104) == 13
    assert summary.as_shown("13 of 104 (12%) · cut off") == "13 of 104 (13%) · cut off"
    assert summary.as_shown("1,300 of 10,400 (12%)") == "1,300 of 10,400 (13%)"
    # A percent that isn't that share's stays, for the number check to refuse.
    for text in ("13 of 104 (14%)", "13 of 24 (54%)", "0 of 0 (0%)", "13 of 104"):
        assert summary.as_shown(text) == text

    finding = {"detail": "", "category_ids": ["refund"], "severity": "high"}
    # 9 of 24 is 37.5%: written down, it was refused as no number of the report.
    written, _ = _write(
        monkeypatch,
        {"findings": [{**finding, "headline": "9 of 24 (37%) · agent failed"}]},
    )
    assert written["dropped_points"] == 0
    assert written["findings"][0]["headline"] == "9 of 24 (38%) · agent failed"
    # 3 of 24 is 12.5%, from the Insights agent.
    out = report.from_agent(
        {"findings": [{**finding, "headline": "3 of 24 (12%) · gave up"}]},
        RESULT,
        [],
        {},
    )
    assert [f["headline"] for f in out["findings"]] == ["3 of 24 (13%) · gave up"]


# The two findings a report left out were of its largest group and its fourth:
# one named "ChatGPT 3.5", the other a "300-400 characters" limit, each in the
# sentence that cited the conversation saying so.
def test_a_number_of_the_example_a_sentence_cites_is_no_statistic(monkeypatch):
    unit = {
        "key": "7",
        "unit_id": "sess-7",
        "summary": "Asked for 300-400 characters and got 620, called 'under 400'.",
        "facets": {
            "sentiment": 2,
            "evidence": [{"quote": "It is 1,200 letters!", "supports": "failure"}],
        },
    }
    finding = {
        "headline": "13 of 24 (54%) · missed the length asked for",
        "action": "Count before replying.",
        "severity": "high",
        "category_ids": ["refund"],
    }

    def kept(**changed):
        return _write(
            monkeypatch,
            {"findings": [{**finding, **changed}]},
            units_by_category={"refund": [unit]},
        )[0]

    told = "The limit is not checked. In #1 it was 300-400 characters, not 1,200."
    out = kept(detail=told)
    assert (out["dropped_points"], len(out["findings"])) == (0, 1)
    assert out["findings"][0]["detail"] == told
    assert out["findings"][0]["refs"] == [{"ref": 1, "unit_id": "sess-7"}]
    # Not where the sentence cites no example, nor in the headline or the fix,
    # which speak for the category.
    for changed in (
        {"detail": "It missed 300-400 characters. #1 shows it."},
        {"detail": "", "headline": "620 of 24 · missed the length (#1)"},
        {"detail": "As in #1.", "action": "Keep to 400 characters (#1)."},
        # A number the example does not hold.
        {"detail": "In #1 it was 350 characters."},
    ):
        assert kept(**changed)["dropped_points"] == 1, changed


def test_a_category_whose_finding_is_left_out_keeps_its_count(monkeypatch):
    late = {
        **RESULT["categories"][0],
        "id": "late",
        "name": "Late Parcels",
        "description": "Parcels that came after 99 days.",
        "stats": {**RESULT["categories"][0]["stats"], "count": 35, "share": 0.5},
    }
    result = {**RESULT, "categories": [*RESULT["categories"], late]}
    refused = {"detail": "It took 99 days.", "action": "Ask the carrier."}
    out, _ = _write(
        monkeypatch,
        {
            "findings": [
                {
                    **refused,
                    "headline": "35 of 70 (50%) · parcel came late",
                    "severity": "high",
                    "category_ids": ["late"],
                },
                {
                    "headline": "13 of 24 (54%) · refund left unresolved",
                    "detail": "",
                    "category_ids": ["refund"],
                },
                # Another finding tells of this category already.
                {
                    **refused,
                    "headline": "9 of 24 (38%) · asked twice",
                    "category_ids": ["refund"],
                },
                {**refused, "headline": "5 of 70 · no category"},
            ]
        },
        result=result,
    )
    assert out["dropped_points"] == 3
    assert [f["headline"] for f in out["findings"]] == [
        "35 of 70 (50%) · Late Parcels",
        "13 of 24 (54%) · refund left unresolved",
    ]
    counted = out["findings"][0]
    # Its description holds a number that is no statistic, so it is left out.
    assert (counted["detail"], counted["action"], counted["severity"]) == (
        "",
        "",
        "high",
    )
    assert (counted["category_ids"], counted["refs"]) == (["late"], [])
    assert [p["text"] for p in out["key_points"]] == [
        f["headline"] for f in out["findings"]
    ]
