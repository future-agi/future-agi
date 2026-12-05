from uuid import UUID

from simulate.models import HostedHarnessJob
from simulate.services import harness_verify


def test_singleton_additions_fill_holdout_without_hiding_visible_cases(monkeypatch):
    environment = HostedHarnessJob(id=UUID(int=100))
    keys = []
    monkeypatch.setattr(harness_verify, "_suite_keys", lambda _: list(keys))
    chosen = None
    visible = set()
    for version in range(1, 13):
        keys.append(f"case-{version}")
        environment.suite_version_id = UUID(int=version)
        chosen = harness_verify._carried(environment, chosen)
        assert visible.isdisjoint(chosen.scenario_keys)
        visible.update(chosen.seen_keys)

    assert len(chosen.scenario_keys) == 4
    assert visible | set(chosen.scenario_keys) == set(keys)
