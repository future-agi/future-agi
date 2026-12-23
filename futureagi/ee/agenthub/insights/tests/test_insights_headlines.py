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


def _write(monkeypatch, reply):
    asked = []

    def fixed(system, user, **kwargs):
        asked.append(user)
        return reply

    monkeypatch.setattr(summary, "chat_json", fixed)
    out = summary.write_summary(
        question="Where is the agent failing?",
        unit="sessions",
        agent_description="",
        result=RESULT,
        units_by_category={},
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
