"""Tests for bounded subprocess Jinja2 prompt rendering and immutable sandbox."""

from __future__ import annotations

import datetime
import decimal
import uuid

import pytest
from jinja2.sandbox import SecurityError

from model_hub.utils.bounded_template_render import render_jinja_bounded
from model_hub.utils.prompt_sandbox import PromptRenderLimitError, PromptSandbox
from model_hub.views import run_prompt


def test_immutable_sandbox_drops_lipsum() -> None:
    env = PromptSandbox()
    assert "lipsum" not in env.globals


def test_lipsum_global_is_unavailable() -> None:
    with pytest.raises(PromptRenderLimitError):
        run_prompt.render_template("{{ lipsum(5) }}", {})


@pytest.mark.parametrize(
    "template",
    [
        pytest.param(
            "{% set xs = [] %}{{ xs.append(1) }}",
            id="list-append",
        ),
        pytest.param(
            "{% set xs = [] %}{{ xs.extend([1, 2]) }}",
            id="list-extend",
        ),
        pytest.param(
            "{% set d = {} %}{{ d.update({'a': 1}) }}",
            id="dict-update",
        ),
    ],
)
def test_immutable_sandbox_refuses_in_place_mutations(template: str) -> None:
    with pytest.raises(SecurityError) as exc_info:
        run_prompt.render_template(template, {})
    assert "not permitted" in str(exc_info.value)


@pytest.mark.parametrize(
    "template",
    [
        pytest.param("{{ ''.ljust(999999999) | length }}", id="str-ljust"),
        pytest.param("{{ ''.rjust(999999999) | length }}", id="str-rjust"),
        pytest.param("{{ ''.center(999999999) | length }}", id="str-center"),
        pytest.param("{{ ''.zfill(999999999) | length }}", id="str-zfill"),
        pytest.param("{{ '\\t'.expandtabs(999999999) | length }}", id="str-expandtabs"),
        pytest.param(
            "{% set ns = namespace(s='a') %}"
            "{% for _ in range(35) %}{% set ns.s = ns.s.replace('a', 'aa') %}{% endfor %}"
            "{{ ns.s | length }}",
            id="loop-str-replace",
        ),
        pytest.param(
            "{% set a = 'x' * 50 %}"
            "{% set b = [a,a,a,a,a,a,a,a,a,a] %}"
            "{% set c = [b,b,b,b,b,b,b,b,b,b] %}"
            "{% set d = [c,c,c,c,c,c,c,c,c,c] %}"
            "{% set e = [d,d,d,d,d,d,d,d,d,d] %}"
            "{% set f = [e,e,e,e,e,e,e,e,e,e] %}"
            "{% set g = [f,f,f,f,f,f,f,f,f,f] %}"
            "{% set h = [g,g,g,g,g,g,g,g,g,g] %}"
            "{{ (h | string) | length }}",
            id="nested-literal-string",
        ),
        pytest.param(
            "{% set a = 'x' * 50 %}"
            "{% set b = [a,a,a,a,a,a,a,a,a,a] %}"
            "{% set c = [b,b,b,b,b,b,b,b,b,b] %}"
            "{% set d = [c,c,c,c,c,c,c,c,c,c] %}"
            "{% set e = [d,d,d,d,d,d,d,d,d,d] %}"
            "{% set f = [e,e,e,e,e,e,e,e,e,e] %}"
            "{% set g = [f,f,f,f,f,f,f,f,f,f] %}"
            "{% set h = [g,g,g,g,g,g,g,g,g,g] %}"
            "{{ ('%s' % h) | length }}",
            id="nested-literal-percent",
        ),
        pytest.param(
            "{% set a = 'x' * 50 %}"
            "{% set b = [a,a,a,a,a,a,a,a,a,a] %}"
            "{% set c = [b,b,b,b,b,b,b,b,b,b] %}"
            "{% set d = [c,c,c,c,c,c,c,c,c,c] %}"
            "{% set e = [d,d,d,d,d,d,d,d,d,d] %}"
            "{% set f = [e,e,e,e,e,e,e,e,e,e] %}"
            "{% set g = [f,f,f,f,f,f,f,f,f,f] %}"
            "{% set h = [g,g,g,g,g,g,g,g,g,g] %}"
            "{{ ('{}'.format(h)) | length }}",
            id="nested-literal-format",
        ),
        pytest.param(
            "{% set a = 'x' * 50 %}"
            "{% set b = [a,a,a,a,a,a,a,a,a,a] %}"
            "{% set c = [b,b,b,b,b,b,b,b,b,b] %}"
            "{% set d = [c,c,c,c,c,c,c,c,c,c] %}"
            "{% set e = [d,d,d,d,d,d,d,d,d,d] %}"
            "{% set f = [e,e,e,e,e,e,e,e,e,e] %}"
            "{% set g = [f,f,f,f,f,f,f,f,f,f] %}"
            "{% set h = [g,g,g,g,g,g,g,g,g,g] %}"
            "{{ (h | tojson) | length }}",
            id="nested-literal-tojson",
        ),
        pytest.param(
            "{% set a = 'x' * 50 %}"
            "{% set b = [a,a,a,a,a,a,a,a,a,a] %}"
            "{% set c = [b,b,b,b,b,b,b,b,b,b] %}"
            "{% set d = [c,c,c,c,c,c,c,c,c,c] %}"
            "{% set e = [d,d,d,d,d,d,d,d,d,d] %}"
            "{% set f = [e,e,e,e,e,e,e,e,e,e] %}"
            "{% set g = [f,f,f,f,f,f,f,f,f,f] %}"
            "{% set h = [g,g,g,g,g,g,g,g,g,g] %}"
            "{{ (h | pprint) | length }}",
            id="nested-literal-pprint",
        ),
        pytest.param(
            "{% set ns = namespace(s='%' * 500) %}"
            "{% for _ in range(50000) %}{% set ns.s = ns.s | urlencode %}{% endfor %}"
            "{{ ns.s | length }}",
            id="iterated-urlencode",
        ),
        pytest.param(
            "{% set ns = namespace(s='\\\\') %}"
            "{% for _ in range(30) %}{% set ns.s = ns.s | tojson %}{% endfor %}"
            "{{ ns.s | length }}",
            id="iterated-tojson",
        ),
        pytest.param(
            "{% set ns = namespace(s='&' * 500) %}"
            "{% for _ in range(50000) %}{% set ns.s = ns.s | forceescape %}{% endfor %}"
            "{{ ns.s | length }}",
            id="iterated-forceescape",
        ),
        pytest.param(
            "{{ (([1] | batch(999999999, 'x')) | list) | length }}",
            id="batch-fill-with",
        ),
        pytest.param(
            "{{ ([[1] * 1000] * 100000 | sum(start=[])) | length }}",
            id="sum-start-list",
        ),
        pytest.param(
            "{{ ('a'.encode() * 2000000) | length }}",
            id="bytes-repeat",
        ),
        pytest.param(
            "{{ (9 ** 9 ** 9) | length }}",
            id="int-power-cpu",
        ),
    ],
)
def test_bounded_worker_stops_memory_and_cpu_abuse(template: str) -> None:
    secret_marker = "SECRET_MARKER_VALUE_999"
    with pytest.raises(PromptRenderLimitError) as exc_info:
        render_jinja_bounded(
            template,
            {"marker": secret_marker},
            max_render_chars=10_000,
            timeout_seconds=1.5,
            max_memory_bytes=128 * 1024 * 1024,
        )
    assert secret_marker not in str(exc_info.value)


def test_bounded_worker_recovers_and_normalizes_prod_types() -> None:
    uid = uuid.uuid4()
    now = datetime.datetime(2026, 12, 14, 1, 2, 3, tzinfo=datetime.UTC)
    amount = decimal.Decimal("12.50")
    rendered = run_prompt.render_template(
        "{{ uid }}|{{ when }}|{{ amount }}|{{ pair[0] }}-{{ pair[1] }}",
        {"uid": uid, "when": now, "amount": amount, "pair": ("a", "b")},
    )
    assert rendered == f"{uid}|{now.isoformat()}|12.5|a-b"


def test_json_str_stays_in_bounded_subprocess() -> None:
    cell = run_prompt.JsonStr({"a": 1}, '  {"a": 1}  ')
    assert (
        run_prompt.render_template("{{ cell }}|{{ cell.a }}", {"cell": cell})
        == '  {"a": 1}  |1'
    )
    with pytest.raises(PromptRenderLimitError):
        run_prompt.render_template(
            "{{ cell.a }}{{ ''.ljust(999999999) | length }}",
            {"cell": cell},
        )


def test_large_payload_multiplexed_over_nonblocking_pipes() -> None:
    big = "x" * 150_000
    rendered = run_prompt.render_template("len={{ big | length }}", {"big": big})
    assert rendered == "len=150000"
