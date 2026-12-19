"""A finding's headline leads with its number, as the design writes it:
"<n> of <N> (<p>%) · <what happened>", at most ten words. The built-in
summary asks the thinking model for that shape, and such a headline passes
the number check when n is a count in a category of N."""

from ee.agenthub.insights import llm, summary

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
    assert (
        "Of them: 13 unresolved or abandoned, 9 with an agent failure." in asked[0]
    )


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
