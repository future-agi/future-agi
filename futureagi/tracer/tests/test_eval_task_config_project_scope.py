"""Eval tasks materialize and run only evaluation configs of their own project."""

import importlib
from types import SimpleNamespace

from django.utils import timezone

from tracer.models.eval_task import RowType
from tracer.models.observation_span import EvalEntryStatus


def _entry_manager(filtered):
    manager = SimpleNamespace(filter=lambda **_kwargs: filtered)
    manager.using = lambda _alias: manager
    return manager


def _config_manager(query):
    manager = SimpleNamespace(select_related=lambda *_args: query)
    manager.using = lambda _alias: manager
    return manager


def _setup_run_entry(monkeypatch, *, config_project_id, task_project_id, landed=True):
    run_entry_module = importlib.import_module("tracer.services.eval_tasks.run_entry")

    fresh = SimpleNamespace(
        id="entry-1",
        custom_eval_config_id="config-1",
        eval_task_id="task-1",
        status=EvalEntryStatus.RUNNING,
        updated_at=timezone.now(),
    )
    config = SimpleNamespace(
        id="config-1",
        project_id=config_project_id,
        eval_template=SimpleNamespace(template_type="composite"),
    )
    filtered = SimpleNamespace(first=lambda: fresh, update=lambda **_kwargs: 1)
    monkeypatch.setattr(
        run_entry_module,
        "EvalLogger",
        SimpleNamespace(objects=_entry_manager(filtered)),
    )
    config_query = SimpleNamespace(get=lambda **_: config)
    monkeypatch.setattr(
        run_entry_module,
        "CustomEvalConfig",
        SimpleNamespace(objects=_config_manager(config_query)),
    )
    monkeypatch.setattr(
        run_entry_module,
        "EvalTask",
        SimpleNamespace(
            objects=SimpleNamespace(
                select_related=lambda *_: SimpleNamespace(
                    get=lambda **_: SimpleNamespace(
                        project=SimpleNamespace(id=task_project_id)
                    )
                )
            )
        ),
    )
    monkeypatch.setattr(run_entry_module, "resolved_config_hash", lambda _cfg: "hash")

    usage_calls = []
    monkeypatch.setattr(
        run_entry_module,
        "_usage_refusal",
        lambda *_args, **_kwargs: usage_calls.append(_args) or None,
    )
    eval_calls = []
    monkeypatch.setattr(
        run_entry_module,
        "_run_for_target",
        lambda *_args, **_kwargs: eval_calls.append((_args, _kwargs)),
    )
    terminal_writes = []

    def _mark_terminal(*args, **kwargs):
        terminal_writes.append((args, kwargs))
        return landed

    monkeypatch.setattr(run_entry_module, "mark_terminal", _mark_terminal)
    monkeypatch.setattr(
        run_entry_module, "_reseed_eval_clustering", lambda *_args, **_kwargs: None
    )
    return run_entry_module, usage_calls, eval_calls, terminal_writes


def test_run_entry_skips_config_from_other_project_without_evaluating(monkeypatch):
    run_entry_module, usage_calls, eval_calls, terminal_writes = _setup_run_entry(
        monkeypatch, config_project_id="project-b", task_project_id="project-a"
    )

    outcome = run_entry_module.run_entry(SimpleNamespace(id="entry-1"))

    assert outcome == EvalEntryStatus.SKIPPED
    assert usage_calls == []
    assert eval_calls == []
    assert len(terminal_writes) == 1
    args, kwargs = terminal_writes[0]
    assert args[1] == EvalEntryStatus.SKIPPED
    assert kwargs["error"] is False
    assert kwargs["skipped_reason"] == run_entry_module.CONFIG_PROJECT_MISMATCH_SKIP


def test_run_entry_returns_reclaimed_when_mismatch_skip_loses_claim(monkeypatch):
    run_entry_module, usage_calls, eval_calls, _ = _setup_run_entry(
        monkeypatch,
        config_project_id="project-b",
        task_project_id="project-a",
        landed=False,
    )

    outcome = run_entry_module.run_entry(SimpleNamespace(id="entry-1"))

    assert outcome == run_entry_module.RECLAIMED
    assert usage_calls == []
    assert eval_calls == []


def test_run_entry_runs_config_belonging_to_task_project(monkeypatch):
    run_entry_module, usage_calls, eval_calls, terminal_writes = _setup_run_entry(
        monkeypatch, config_project_id="project-a", task_project_id="project-a"
    )

    outcome = run_entry_module.run_entry(SimpleNamespace(id="entry-1"))

    assert outcome == EvalEntryStatus.COMPLETED
    assert len(usage_calls) == 1
    assert len(eval_calls) == 1
    assert terminal_writes[0][0][1] == EvalEntryStatus.COMPLETED


def test_materialize_pending_skips_configs_from_other_projects(monkeypatch):
    entries_module = importlib.import_module("tracer.services.eval_tasks.entries")

    own_cfg = SimpleNamespace(id="cfg-own", project_id="project-a")
    foreign_cfg = SimpleNamespace(id="cfg-foreign", project_id="project-b")
    task = SimpleNamespace(
        id="task-1",
        project_id="project-a",
        row_type=RowType.SPAN,
        evals=SimpleNamespace(all=lambda: [own_cfg, foreign_cfg]),
    )

    class _FakeReader:
        def close(self):
            pass

    monkeypatch.setattr(entries_module, "get_reader", lambda: _FakeReader())
    monkeypatch.setattr(
        entries_module, "resolved_config_hash", lambda cfg: f"hash-{cfg.id}"
    )
    monkeypatch.setattr(
        entries_module,
        "_resolve_entry_fks",
        lambda _reader, _row_type, batch, *, project_id: {
            identity: {"observation_span_id": identity} for identity in batch
        },
    )

    created = []
    monkeypatch.setattr(
        entries_module,
        "EvalLogger",
        type(
            "_FakeEvalLogger",
            (),
            {
                "objects": SimpleNamespace(
                    bulk_create=staticmethod(
                        lambda rows, **_kwargs: created.extend(rows)
                    )
                ),
                "__init__": lambda self, **kwargs: self.__dict__.update(kwargs),
            },
        ),
    )

    submitted = entries_module.materialize_pending(task, resolved_row_ids=["span-1"])

    assert submitted == 1
    assert len(created) == 1
    assert created[0].custom_eval_config is own_cfg


def test_materialize_pending_returns_zero_when_only_foreign_configs_exist(monkeypatch):
    entries_module = importlib.import_module("tracer.services.eval_tasks.entries")

    foreign_cfg = SimpleNamespace(id="cfg-foreign", project_id="project-b")
    task = SimpleNamespace(
        id="task-1",
        project_id="project-a",
        row_type=RowType.SPAN,
        evals=SimpleNamespace(all=lambda: [foreign_cfg]),
    )
    reader_opened = []
    monkeypatch.setattr(
        entries_module,
        "get_reader",
        lambda: reader_opened.append(True),
    )

    submitted = entries_module.materialize_pending(task, resolved_row_ids=["span-1"])

    assert submitted == 0
    assert reader_opened == []
