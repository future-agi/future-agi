import json
from unittest.mock import Mock

import pytest
import requests
import structlog
from structlog.testing import LogCapture
from urllib3.exceptions import (
    MaxRetryError,
    NewConnectionError,
    ProtocolError,
    ReadTimeoutError,
)

from agentic_eval.core_evals.fi_loaders.loader import Loader
from agentic_eval.core_evals.fi_utils.exceptions import CustomException
from agentic_eval.core_evals.fi_utils.fi_interfaces import FiFilters, FiInference
from agentic_eval.core_evals.keys.fi_api_key import FiApiKey
from agentic_eval.core_evals.llm_services import fi_api_service
from agentic_eval.core_evals.llm_services.fi_api_service import (
    DEFAULT_TIMEOUT,
    FiApiService,
)

INFERENCE = {
    "id": "run-1",
    "prompt_slug": "greeting",
    "language_model_id": "gpt-4o",
    "user_query": "hello",
    "context": {"source": "docs"},
    "prompt_response": "hi",
    "expected_response": None,
}
SUCCESS_BODY = {"data": {"inferences": [], "dataset": {}, "dataset_rows": []}}
ERROR_BODY = {"error": "Server Error", "details": {"message": "try later"}}
REPORT = dict.fromkeys(
    [
        "true_positives",
        "false_positives",
        "true_negatives",
        "false_negatives",
        "accuracy",
        "precision",
        "recall",
        "f1_score",
        "runtime",
        "dataset_size",
    ],
    1,
)
EXPERIMENT = dict.fromkeys(
    [
        "experiment_name",
        "experiment_description",
        "language_model_provider",
        "language_model_id",
        "prompt_template",
        "dataset_name",
    ],
    "value",
)

LOG_USAGE = pytest.param(
    lambda: FiApiService.log_usage(eval_name="Regex", run_type="batch"),
    id="log_usage",
)
RAISING_CALLS = [
    pytest.param(
        lambda: FiApiService.fetch_inferences(filters=None, limit=10),
        id="fetch_inferences",
    ),
    pytest.param(lambda: FiApiService.log_eval_results([]), id="log_eval_results"),
    pytest.param(lambda: FiApiService.create_dataset({}), id="create_dataset"),
    pytest.param(
        lambda: FiApiService.fetch_dataset_rows("dataset-1"),
        id="fetch_dataset_rows",
    ),
    pytest.param(
        lambda: FiApiService.add_dataset_rows("dataset-1", []),
        id="add_dataset_rows",
    ),
    pytest.param(
        lambda: FiApiService.create_eval_request({}),
        id="create_eval_request",
    ),
    pytest.param(
        lambda: FiApiService().log_eval_performance_report("request-1", REPORT),
        id="log_eval_performance_report",
    ),
    pytest.param(
        lambda: FiApiService.log_experiment("request-1", EXPERIMENT),
        id="log_experiment",
    ),
    pytest.param(
        lambda: FiApiService.log_eval_results_with_config({}),
        id="log_eval_results_with_config",
    ),
]


def _response(status_code, body):
    response = requests.Response()
    response.status_code = status_code
    response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return response


@pytest.fixture(autouse=True)
def log_capture(monkeypatch):
    """Capture service log events with positional args already rendered.

    PositionalArgumentsFormatter is part of the backend logging chain. It raises
    TypeError when a message has fewer placeholders than arguments.
    """
    previous = structlog.get_config()
    cap = LogCapture()
    structlog.configure(
        processors=[structlog.stdlib.PositionalArgumentsFormatter(), cap],
        cache_logger_on_first_use=False,
    )
    monkeypatch.setattr(
        fi_api_service, "logger", structlog.get_logger(fi_api_service.__name__)
    )
    yield cap
    structlog.configure(**previous)


@pytest.fixture(autouse=True)
def post(monkeypatch):
    mock = Mock(return_value=_response(200, SUCCESS_BODY))
    monkeypatch.setattr(fi_api_service.requests, "post", mock)
    monkeypatch.setattr(FiApiKey, "_fi_api_key", "test-key")
    monkeypatch.setattr("retrying.time.sleep", Mock())
    return mock


def _events(log_capture, level):
    return [e["event"] for e in log_capture.entries if e["log_level"] == level]


def test_default_timeout_is_a_finite_connect_and_read_pair():
    connect_timeout, read_timeout = DEFAULT_TIMEOUT

    assert connect_timeout > 0
    assert read_timeout > 0


@pytest.mark.parametrize("call", [LOG_USAGE, *RAISING_CALLS])
def test_every_endpoint_supplies_the_timeout(post, call):
    call()

    post.assert_called_once()
    assert post.call_args.kwargs["timeout"] == DEFAULT_TIMEOUT


@pytest.mark.parametrize("call", RAISING_CALLS)
def test_timeout_reaches_the_caller_unchanged(post, call):
    error = requests.ReadTimeout("read timed out")
    post.side_effect = error

    with pytest.raises(requests.ReadTimeout) as exc_info:
        call()

    assert exc_info.value is error


def test_fetch_inferences_returns_inferences(post):
    post.return_value = _response(200, {"data": {"inferences": [INFERENCE]}})

    result = FiApiService.fetch_inferences(
        filters=FiFilters(prompt_slug="greeting"), limit=5
    )

    assert result == [FiInference(**INFERENCE)]
    assert post.call_args.kwargs["json"] == {"limit": 5, "prompt_slug": "greeting"}


def test_fetch_inferences_returns_empty_list_only_for_an_empty_result():
    assert FiApiService.fetch_inferences(filters=None, limit=5) == []


@pytest.mark.parametrize(
    ("status_code", "message"),
    [(401, "check your Fi api key"), (500, "try later")],
    ids=["unauthorized", "server_error"],
)
def test_fetch_inferences_raises_on_error_status(
    post, log_capture, status_code, message
):
    post.return_value = _response(status_code, ERROR_BODY)

    with pytest.raises(CustomException, match=message) as exc_info:
        FiApiService.fetch_inferences(filters=None, limit=5)

    assert _events(log_capture, "error") == [
        f"Exception fetching inferences: {exc_info.value}"
    ]


@pytest.mark.parametrize("status_code", [200, 502])
def test_fetch_inferences_raises_on_a_body_that_is_not_json(post, status_code):
    post.return_value = _response(status_code, b"<html>Bad Gateway</html>")

    with pytest.raises(requests.JSONDecodeError):
        FiApiService.fetch_inferences(filters=None, limit=5)


def test_loader_reports_a_failed_fetch_instead_of_an_empty_dataset(post):
    post.side_effect = requests.ConnectTimeout("connect timed out")
    loader = Loader()

    with pytest.raises(requests.ConnectTimeout):
        loader.load("fi")

    assert loader.processed_dataset == []


@pytest.mark.parametrize(
    "error",
    [requests.ReadTimeout("test-key"), ValueError("test-key")],
    ids=["timeout", "unexpected"],
)
def test_log_usage_logs_a_failure_without_raising(post, log_capture, error):
    post.side_effect = error

    assert FiApiService.log_usage(eval_name="Regex", run_type="batch") is None

    post.assert_called_once()
    assert _events(log_capture, "warning") == [
        f"Fi usage logging failed: {type(error).__name__}"
    ]


def test_log_usage_logs_an_error_status_without_raising(post, log_capture):
    post.return_value = _response(500, ERROR_BODY)

    assert FiApiService.log_usage(eval_name="Regex", run_type="batch") is None

    assert _events(log_capture, "warning") == ["Fi usage logging returned status 500"]


def test_log_usage_sends_nothing_without_an_api_key(post, monkeypatch):
    monkeypatch.setattr(FiApiKey, "_fi_api_key", None)

    FiApiService.log_usage(eval_name="Regex", run_type="batch")

    post.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectTimeout("connect timed out"),
        requests.ConnectionError(
            MaxRetryError(None, "", NewConnectionError(None, "connection refused"))
        ),
    ],
    ids=["connect_timeout", "connection_refused"],
)
def test_log_eval_results_retries_a_failed_connection(post, log_capture, error):
    post.side_effect = error

    with pytest.raises(type(error)) as exc_info:
        FiApiService.log_eval_results([{"eval_request_id": "request-1"}])

    assert exc_info.value is error
    assert [c.kwargs["timeout"] for c in post.call_args_list] == [DEFAULT_TIMEOUT] * 3
    message = f"An error occurred while posting eval results: {error}"
    assert _events(log_capture, "error") == [message] * 3


@pytest.mark.parametrize(
    "error",
    [
        requests.ReadTimeout("read timed out"),
        requests.ConnectionError(ReadTimeoutError(None, "", "read timed out")),
        requests.ConnectionError(ProtocolError("Connection aborted.")),
        requests.ConnectionError(),
    ],
    ids=["read_timeout", "body_read_timeout", "connection_aborted", "unknown_cause"],
)
def test_log_eval_results_is_sent_once_when_it_may_be_stored(post, log_capture, error):
    post.side_effect = error

    with pytest.raises(type(error)) as exc_info:
        FiApiService.log_eval_results([{"eval_request_id": "request-1"}])

    assert exc_info.value is error
    post.assert_called_once()
    assert len(_events(log_capture, "error")) == 1


@pytest.mark.parametrize("status_code", [401, 422, 500, 503])
def test_log_eval_results_is_sent_once_on_an_error_status(post, status_code):
    post.return_value = _response(status_code, ERROR_BODY)

    with pytest.raises(CustomException):
        FiApiService.log_eval_results([])

    post.assert_called_once()


def test_log_eval_results_returns_the_response_of_a_successful_retry(post):
    post.side_effect = [
        requests.ConnectTimeout("connect timed out"),
        _response(201, {"data": "stored"}),
    ]

    assert FiApiService.log_eval_results([]) == {"data": "stored"}
    assert post.call_count == 2
