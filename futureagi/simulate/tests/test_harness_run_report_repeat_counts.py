from simulate.services.harness_run_report import differing_fields


def test_comparison_distinguishes_repeat_counts_for_the_same_scenarios():
    def manifest(trials):
        return {"selection": {"scenario_keys": ["returns"], "trials": trials}}

    assert differing_fields(manifest(5), manifest(1)) == ["selection.trials"]
    assert differing_fields(manifest(5), manifest(5)) == []
