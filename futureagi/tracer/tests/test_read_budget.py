
from tracer.services.read_deadlines import ReadDeadlineExceeded
from tracer.services.trajectdb.errors import is_read_budget_error


















def test_request_owned_deadline_is_a_budget_error() -> None:
    assert is_read_budget_error(ReadDeadlineExceeded("private timeout detail"))


def test_arbitrary_builtin_timeout_is_not_a_clickhouse_budget_error() -> None:
    assert not is_read_budget_error(TimeoutError("private unrelated timeout"))


