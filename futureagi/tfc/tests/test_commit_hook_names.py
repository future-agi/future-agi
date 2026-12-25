"""A failing robust after-commit hook is logged and stops nothing else."""

from __future__ import annotations

import inspect
import json
import logging
from functools import partial

import pytest
from django.db import connections, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from sentry_sdk.integrations.logging import LoggingIntegration

from tfc.db import commit_hook_names
from tfc.tests.sentry_capture import sentry_capture

ARGUMENT = "argument-that-stays-out-of-the-log"


def _failing_step(argument):
    raise RuntimeError("the store is down")


class _FailingObject:
    def __call__(self, argument=None):
        raise RuntimeError("the store is down")


class _TakesNoAttribute:
    __slots__ = ("calls",)

    def __init__(self):
        self.calls = []

    def __call__(self):
        self.calls.append("ran")


class _NameRaises:
    def __getattribute__(self, name):
        if name == "__qualname__":
            raise RuntimeError("no name")
        return super().__getattribute__(name)

    def __call__(self):
        pass


@pytest.fixture
def records():
    """The records of Django's connection logger, whatever its handlers are."""
    seen: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record):
            seen.append(record)

    keep, logger = Keep(), logging.getLogger("django.db.backends.base")
    logger.addHandler(keep)
    yield seen
    logger.removeHandler(keep)


def _assert_logged(records, name):
    (record,) = records
    text = logging.Formatter().format(record)
    assert record.levelno == logging.ERROR
    assert f"Error calling {name} in on_commit()" in record.getMessage()
    assert record.exc_info and isinstance(record.exc_info[1], RuntimeError)
    assert ARGUMENT not in text


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("step", "name"),
    [(_failing_step, "_failing_step"), (_FailingObject(), "_FailingObject")],
)
def test_a_failing_hook_outside_a_transaction_is_logged(records, step, name):
    transaction.on_commit(partial(step, ARGUMENT), robust=True)

    _assert_logged(records, name)


@pytest.mark.django_db(transaction=True)
def test_a_failing_hook_does_not_stop_the_request_or_the_next_hook(records):
    ran = []
    with transaction.atomic():
        transaction.on_commit(partial(_failing_step, ARGUMENT), robust=True)
        transaction.on_commit(partial(ran.append, "robust"), robust=True)
        transaction.on_commit(partial(ran.append, "plain"))

    assert ran == ["robust", "plain"]
    _assert_logged(records, "_failing_step")


@pytest.mark.django_db
def test_a_failing_hook_does_not_break_a_test_that_captures_hooks(
    django_capture_on_commit_callbacks,
):
    ran = []
    with django_capture_on_commit_callbacks(execute=True):
        transaction.on_commit(partial(_failing_step, ARGUMENT), robust=True)
        transaction.on_commit(partial(ran.append, "next"), robust=True)

    assert ran == ["next"]


@pytest.mark.django_db(transaction=True)
def test_a_failing_hook_reaches_sentry_with_the_name_of_its_step():
    logging_events = LoggingIntegration(level=None, event_level=logging.ERROR)
    with sentry_capture(logging_events, include_local_variables=False) as wire:
        transaction.on_commit(partial(_failing_step, ARGUMENT), robust=True)

    (event,) = wire.events
    assert event["logger"] == "django.db.backends.base"
    assert "_failing_step" in event["logentry"]["message"]
    assert event["exception"]["values"][-1]["type"] == "RuntimeError"
    assert ARGUMENT not in json.dumps(event)


@pytest.mark.django_db
def test_the_registered_object_stays_in_the_list():
    hook = partial(_failing_step, ARGUMENT)
    connection = connections["default"]
    before = len(connection.run_on_commit)
    try:
        transaction.on_commit(hook, robust=True)
        _, registered, robust = connection.run_on_commit[-1]
    finally:
        del connection.run_on_commit[before:]

    assert registered is hook and robust is True
    assert hook.func is _failing_step and hook.args == (ARGUMENT,)


def test_a_hook_keeps_the_name_it_has():
    assert commit_hook_names.named_hook(_failing_step) is _failing_step
    assert _failing_step.__qualname__ == "_failing_step"


@pytest.mark.parametrize(
    ("hook", "name"),
    [
        (partial(partial(_failing_step), ARGUMENT), "_failing_step"),
        (partial([].append, ARGUMENT), "list.append"),
        (partial(_FailingObject(), ARGUMENT), "_FailingObject"),
        (_FailingObject(), "_FailingObject"),
        (partial(_NameRaises()), "_NameRaises"),
    ],
)
def test_a_hook_without_a_name_gets_the_name_of_its_step(hook, name):
    assert commit_hook_names.named_hook(hook) is hook
    assert hook.__qualname__ == name


@pytest.mark.parametrize("hook", [_TakesNoAttribute(), _NameRaises()])
def test_an_object_that_takes_no_attribute_is_wrapped(hook):
    named = commit_hook_names.named_hook(hook)

    assert named is not hook
    assert named.__qualname__ == type(hook).__qualname__
    named()
    if isinstance(hook, _TakesNoAttribute):
        assert hook.calls == ["ran"]


@pytest.mark.django_db
def test_a_hook_that_is_not_callable_is_still_refused():
    with pytest.raises(TypeError, match="must be a callable"):
        transaction.on_commit(None, robust=True)


def test_installed_at_startup_and_idempotent():
    installed = BaseDatabaseWrapper.on_commit
    assert getattr(installed, commit_hook_names._MARK, False)
    assert commit_hook_names.install_commit_hook_names() is True
    assert BaseDatabaseWrapper.on_commit is installed


def test_django_still_has_the_signature_that_is_wrapped():
    # The wrapper passes these arguments on by position: a Django release that
    # changes them needs a change of the wrapper too.
    django_method = inspect.unwrap(BaseDatabaseWrapper.on_commit)
    assert django_method.__module__ == "django.db.backends.base.base"
    assert str(inspect.signature(django_method)) == "(self, func, robust=False)"
