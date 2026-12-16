"""BigQuery and Snowflake schedule destinations, with fake HTTP sessions only.

No test reaches a cloud endpoint: every request goes to a recording session.
"""

import base64
import hashlib
import json
import re
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.utils import timezone

from tracer.models.project import Project

pytestmark = pytest.mark.django_db

RUN_ID = "0f6b1e8a-2c55-4c43-9d9a-5b0d2a6f3c11"
PATH = f"observe-exports/org/project/{RUN_ID}.parquet"


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None):
        self.status_code = status_code
        self.headers = headers or {}
        self.content = json.dumps(body if body is not None else {}).encode()
        self.text = self.content.decode()

    def json(self):
        return json.loads(self.content)


class FakeSession:
    """Records every request; `responder(method, url, kwargs)` answers it."""

    def __init__(self, responder):
        self.responder = responder
        self.calls = []

    def request(self, method, url, **kwargs):
        # Record query parameters the way they go on the wire.
        params = kwargs.pop("params", None)
        if params:
            url = f"{url}?{urlencode(params)}"
        data = kwargs.get("data")
        if hasattr(data, "read"):
            kwargs = {**kwargs, "data": data.read()}
        self.calls.append((method, url, kwargs))
        result = self.responder(method, url, kwargs)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(
        "tracer.services.export_destination._sleep", lambda seconds: None
    )


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def private_pem(rsa_key):
    return rsa_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


@pytest.fixture
def service_account(private_pem):
    return {
        "type": "service_account",
        "project_id": "acme-analytics",
        "private_key_id": "key-1",
        "private_key": private_pem,
        "client_email": "exporter@acme-analytics.iam.gserviceaccount.com",
        "token_uri": "https://oauth2.googleapis.com/token",
    }


def parquet_bytes(rows, fields):
    schema = pa.schema([(key, pa.string()) for key in fields])
    buffer = BytesIO()
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), buffer)
    return buffer.getvalue()


ROWS = [
    {"trace_id": "t1", "Trace Name": "first", "eval.score": '{"a":1}'},
    {"trace_id": "t2", "Trace Name": None, "eval.score": None},
]
FIELDS = ["trace_id", "Trace Name", "eval.score"]


def test_warehouse_columns_are_safe_unique_and_never_shadow_the_run_key():
    from tracer.services.export_destination import (
        WAREHOUSE_RUN_COLUMN,
        warehouse_columns,
    )

    assert WAREHOUSE_RUN_COLUMN == "_fi_run_id"
    assert warehouse_columns(
        ["trace_id", "Trace Name", "eval.score", "1st", "trace-id", "_fi_run_id", ""]
    ) == [
        "trace_id",
        "trace_name",
        "eval_score",
        "f_1st",
        "trace_id_2",
        "f_fi_run_id",
        "f_",
    ]


# --- BigQuery -------------------------------------------------------------


def bigquery_responder(*, init=None, job_states=("RUNNING", "DONE"), error_result=None):
    """Token, resumable init, upload and job polling, like the REST API."""
    states = list(job_states)
    init = list(
        init
        or [
            FakeResponse(
                200,
                {},
                {"Location": "https://bigquery.googleapis.com/upload/session-1"},
            )
        ]
    )

    def respond(method, url, kwargs):
        if url == "https://oauth2.googleapis.com/token":
            return FakeResponse(
                200, {"access_token": "ya29.test-token", "expires_in": 3600}
            )
        if method == "POST" and url.startswith(
            "https://bigquery.googleapis.com/upload/bigquery/v2/projects/acme-analytics/jobs"
        ):
            return init.pop(0) if len(init) > 1 else init[0]
        if (
            method == "PUT"
            and url == "https://bigquery.googleapis.com/upload/session-1"
        ):
            return FakeResponse(200, {"status": {"state": "RUNNING"}})
        if method == "GET" and "/bigquery/v2/projects/acme-analytics/jobs/" in url:
            state = states.pop(0) if len(states) > 1 else states[0]
            status = {"state": state}
            if state == "DONE" and error_result:
                status["errorResult"] = error_result
            return FakeResponse(200, {"status": status})
        if method == "GET" and url.endswith("/datasets/warehouse_ds"):
            return FakeResponse(200, {"id": "acme-analytics:warehouse_ds"})
        raise AssertionError(f"unexpected request {method} {url}")

    return respond


def bigquery(service_account, session, **overrides):
    from tracer.services.export_destination import BigQueryExportDestination

    options = {
        "project_id": "acme-analytics",
        "dataset": "warehouse_ds",
        "table": "observe_rows",
        "location": "EU",
    }
    return BigQueryExportDestination(
        **{**options, **overrides},
        credentials={"service_account": service_account},
        session=session,
    )


def test_bigquery_signs_a_service_account_assertion_for_google_only(
    service_account, rsa_key
):
    session = FakeSession(bigquery_responder())
    # A tampered token_uri can never redirect the signed assertion.
    destination = bigquery(
        {**service_account, "token_uri": "https://attacker.invalid/token"}, session
    )
    destination.write(PATH, parquet_bytes(ROWS, FIELDS))
    method, url, kwargs = session.calls[0]
    assert (method, url) == ("POST", "https://oauth2.googleapis.com/token")
    body = parse_qs(
        kwargs["data"] if isinstance(kwargs["data"], str) else kwargs["data"].decode()
    )
    assert body["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
    claims = jwt.decode(
        body["assertion"][0],
        rsa_key.public_key(),
        algorithms=["RS256"],
        audience="https://oauth2.googleapis.com/token",
    )
    assert claims["iss"] == service_account["client_email"]
    assert claims["scope"] == "https://www.googleapis.com/auth/bigquery"
    for _, _, kwargs in session.calls[1:]:
        assert kwargs["headers"]["Authorization"] == "Bearer ya29.test-token"
        assert kwargs["timeout"][0] <= 10 and kwargs["timeout"][1] <= 120


def test_bigquery_load_job_shape_creates_table_and_appends_parquet(service_account):
    from tracer.services.export_destination import warehouse_job_id

    session = FakeSession(bigquery_responder())
    bigquery(service_account, session).write(PATH, BytesIO(parquet_bytes(ROWS, FIELDS)))
    init = [
        call for call in session.calls if call[0] == "POST" and "/upload/" in call[1]
    ]
    assert len(init) == 1
    _, url, kwargs = init[0]
    assert parse_qs(urlsplit(url).query)["uploadType"] == ["resumable"]
    job = kwargs["json"]
    assert job["jobReference"] == {
        "projectId": "acme-analytics",
        "jobId": warehouse_job_id(RUN_ID),
        "location": "EU",
    }
    load = job["configuration"]["load"]
    assert load["sourceFormat"] == "PARQUET"
    assert load["writeDisposition"] == "WRITE_APPEND"
    assert load["createDisposition"] == "CREATE_IF_NEEDED"
    assert load["schemaUpdateOptions"] == ["ALLOW_FIELD_ADDITION"]
    assert load["destinationTable"] == {
        "projectId": "acme-analytics",
        "datasetId": "warehouse_ds",
        "tableId": "observe_rows",
    }
    assert load["schema"]["fields"] == [
        {"name": name, "type": "STRING", "mode": "NULLABLE"}
        for name in ["_fi_run_id", "trace_id", "trace_name", "eval_score"]
    ]
    upload = [call for call in session.calls if call[0] == "PUT"]
    assert len(upload) == 1
    table = pq.read_table(BytesIO(upload[0][2]["data"]))
    assert table.column_names == ["_fi_run_id", "trace_id", "trace_name", "eval_score"]
    assert table.to_pylist() == [
        {
            "_fi_run_id": RUN_ID,
            "trace_id": "t1",
            "trace_name": "first",
            "eval_score": '{"a":1}',
        },
        {
            "_fi_run_id": RUN_ID,
            "trace_id": "t2",
            "trace_name": None,
            "eval_score": None,
        },
    ]
    # Polled to completion.
    poll_url = [call for call in session.calls if call[0] == "GET"][-1][1]
    assert poll_url.endswith(f"/jobs/{warehouse_job_id(RUN_ID)}?location=EU")


def test_bigquery_rerun_of_a_loaded_run_is_idempotent(service_account):
    session = FakeSession(
        bigquery_responder(
            init=[FakeResponse(409, {"error": {"status": "ALREADY_EXISTS"}})],
            job_states=("DONE",),
        )
    )
    bigquery(service_account, session).write(PATH, parquet_bytes(ROWS, FIELDS))
    assert not [call for call in session.calls if call[0] == "PUT"]


def test_bigquery_retries_transient_failures_then_succeeds(service_account):
    from requests.exceptions import ConnectionError as RequestsConnectionError

    session = FakeSession(
        bigquery_responder(
            init=[
                FakeResponse(503),
                RequestsConnectionError("reset"),
                FakeResponse(
                    200,
                    {},
                    {"Location": "https://bigquery.googleapis.com/upload/session-1"},
                ),
            ]
        )
    )
    bigquery(service_account, session).write(PATH, parquet_bytes(ROWS, FIELDS))
    assert (
        len(
            [
                call
                for call in session.calls
                if call[0] == "POST" and "/upload/" in call[1]
            ]
        )
        == 3
    )


def test_bigquery_gives_up_after_bounded_retries_without_leaking_secrets(
    service_account,
):
    from tracer.services.export_destination import ExportConfigurationError

    session = FakeSession(
        bigquery_responder(
            init=[FakeResponse(503, {"error": {"message": "backend secret detail"}})]
        )
    )
    with pytest.raises(Exception) as raised:
        bigquery(service_account, session).write(PATH, parquet_bytes(ROWS, FIELDS))
    assert (
        len(
            [
                call
                for call in session.calls
                if call[0] == "POST" and "/upload/" in call[1]
            ]
        )
        == 3
    )
    assert "PRIVATE KEY" not in str(
        raised.value
    ) and "backend secret detail" not in str(raised.value)
    failed = FakeSession(
        bigquery_responder(
            job_states=("DONE",),
            error_result={"message": "row 1 bad", "reason": "invalid"},
        )
    )
    with pytest.raises(ExportConfigurationError) as load_error:
        bigquery(service_account, failed).write(PATH, parquet_bytes(ROWS, FIELDS))
    assert "row 1 bad" not in str(load_error.value)


def test_bigquery_connection_test_reads_the_dataset(service_account):
    from tracer.services.export_destination import ExportConfigurationError

    session = FakeSession(bigquery_responder())
    bigquery(service_account, session).test_connection()
    assert (
        session.calls[-1][1]
        == "https://bigquery.googleapis.com/bigquery/v2/projects/acme-analytics/datasets/warehouse_ds"
    )
    denied = FakeSession(
        lambda method, url, kwargs: (
            FakeResponse(200, {"access_token": "t", "expires_in": 3600})
            if "oauth2" in url
            else FakeResponse(403, {"error": {"message": "secret"}})
        )
    )
    with pytest.raises(ExportConfigurationError, match="permission"):
        bigquery(service_account, denied).test_connection()


def test_bigquery_rejects_non_parquet_files(service_account):
    from tracer.services.export_destination import ExportConfigurationError

    with pytest.raises(ExportConfigurationError, match="Parquet"):
        bigquery(service_account, FakeSession(bigquery_responder())).write(
            PATH.replace(".parquet", ".csv"), b"a,b"
        )


# --- Snowflake ------------------------------------------------------------


def snowflake_responder(*, fail_first=0, pending=0):
    failures = {"left": fail_first}
    polls = {"left": pending}

    def respond(method, url, kwargs):
        assert urlsplit(url).netloc == "acme-xy12345.snowflakecomputing.com"
        if method == "GET":
            if polls["left"]:
                polls["left"] -= 1
                return FakeResponse(202, {"statementHandle": "h-1"})
            return FakeResponse(200, {"statementHandle": "h-1", "data": []})
        if failures["left"]:
            failures["left"] -= 1
            return FakeResponse(503)
        if (
            pending
            and "INSERT INTO ANALYTICS.PUBLIC.OBSERVE_ROWS"
            in kwargs["json"]["statement"]
        ):
            return FakeResponse(202, {"statementHandle": "h-1"})
        return FakeResponse(200, {"statementHandle": "h-0", "data": [["1"]]})

    return respond


def snowflake(private_pem, session, passphrase=None):
    from tracer.services.export_destination import SnowflakeExportDestination

    credentials = {"private_key": private_pem}
    if passphrase:
        credentials["private_key_passphrase"] = passphrase
    return SnowflakeExportDestination(
        account="acme-xy12345",
        user="EXPORTER",
        warehouse="EXPORT_WH",
        database="ANALYTICS",
        schema="PUBLIC",
        table="OBSERVE_ROWS",
        role="EXPORTER_ROLE",
        credentials=credentials,
        session=session,
    )


def statements(session):
    return [call[2]["json"]["statement"] for call in session.calls if call[0] == "POST"]


def test_snowflake_key_pair_jwt_and_headers(private_pem, rsa_key):
    session = FakeSession(snowflake_responder())
    snowflake(private_pem, session).test_connection()
    method, url, kwargs = session.calls[0]
    assert method == "POST" and urlsplit(url).path == "/api/v2/statements"
    headers = kwargs["headers"]
    assert headers["X-Snowflake-Authorization-Token-Type"] == "KEYPAIR_JWT"
    token = headers["Authorization"].removeprefix("Bearer ")
    claims = jwt.decode(token, rsa_key.public_key(), algorithms=["RS256"])
    der = rsa_key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    fingerprint = base64.b64encode(hashlib.sha256(der).digest()).decode()
    assert claims["sub"] == "ACME-XY12345.EXPORTER"
    assert claims["iss"] == f"ACME-XY12345.EXPORTER.SHA256:{fingerprint}"
    assert claims["exp"] - claims["iat"] <= 3600
    body = kwargs["json"]
    assert body["warehouse"] == "EXPORT_WH" and body["role"] == "EXPORTER_ROLE"
    assert body["database"] == "ANALYTICS" and body["schema"] == "PUBLIC"
    assert body["statement"] == "SELECT 1"
    assert kwargs["timeout"][0] <= 10 and kwargs["timeout"][1] <= 120


def test_snowflake_creates_table_stages_rows_and_copies_once(private_pem):
    session = FakeSession(snowflake_responder())
    snowflake(private_pem, session).write(PATH, parquet_bytes(ROWS, FIELDS))
    sql = statements(session)
    assert sql[0] == (
        'CREATE TABLE IF NOT EXISTS ANALYTICS.PUBLIC.OBSERVE_ROWS ("_fi_run_id" VARCHAR, '
        '"trace_id" VARCHAR, "trace_name" VARCHAR, "eval_score" VARCHAR)'
    )
    assert sql[1] == (
        'ALTER TABLE ANALYTICS.PUBLIC.OBSERVE_ROWS ADD COLUMN IF NOT EXISTS "_fi_run_id" VARCHAR, '
        '"trace_id" VARCHAR, "trace_name" VARCHAR, "eval_score" VARCHAR'
    )
    # sql[2] sweeps stage tables a crashed run left behind
    assert "INFORMATION_SCHEMA" in sql[2]
    # The stage is named by a per-write nonce, not by the run key.
    stage = sql[3].split()[5]
    assert re.fullmatch(r"ANALYTICS\.PUBLIC\.OBSERVE_ROWS_FI_STAGE_[0-9A-F]{32}", stage)
    assert RUN_ID.replace("-", "").upper() not in stage
    assert (
        sql[3]
        == f'CREATE OR REPLACE TRANSIENT TABLE {stage} ("_fi_run_id" VARCHAR, "trace_id" VARCHAR, "trace_name" VARCHAR, "eval_score" VARCHAR)'
    )
    assert (
        sql[4]
        == f'INSERT INTO {stage} ("_fi_run_id", "trace_id", "trace_name", "eval_score") VALUES (?, ?, ?, ?)'
    )
    insert = [call for call in session.calls if call[0] == "POST"][4][2]["json"]
    assert insert["bindings"] == {
        "1": {"type": "TEXT", "value": [RUN_ID, RUN_ID]},
        "2": {"type": "TEXT", "value": ["t1", "t2"]},
        "3": {"type": "TEXT", "value": ["first", None]},
        "4": {"type": "TEXT", "value": ['{"a":1}', None]},
    }
    columns = '"_fi_run_id", "trace_id", "trace_name", "eval_score"'
    # The run's rows are replaced by key in one transaction (r3).
    assert sql[5] == (
        "BEGIN; "
        f"DELETE FROM ANALYTICS.PUBLIC.OBSERVE_ROWS WHERE \"_fi_run_id\" = '{RUN_ID}'; "
        f"INSERT INTO ANALYTICS.PUBLIC.OBSERVE_ROWS ({columns}) SELECT {columns} FROM {stage}; "
        "COMMIT;"
    )
    assert sql[6] == f"DROP TABLE IF EXISTS {stage}"
    assert len(sql) == 7


def test_snowflake_requests_are_idempotent_and_retried(private_pem):
    first = FakeSession(snowflake_responder())
    snowflake(private_pem, first).write(PATH, parquet_bytes(ROWS, FIELDS))
    flaky = FakeSession(snowflake_responder(fail_first=2, pending=2))
    snowflake(private_pem, flaky).write(PATH, parquet_bytes(ROWS, FIELDS))
    posts = [call for call in flaky.calls if call[0] == "POST"]
    # Two 503s on the first statement, then the same requestId with retry=true.
    queries = [parse_qs(urlsplit(url).query) for _, url, _ in posts[:3]]
    assert queries[0]["requestId"] == queries[1]["requestId"] == queries[2]["requestId"]
    assert "retry" not in queries[0] and queries[1]["retry"] == ["true"]

    # A later write of the same run never reuses a request id: Snowflake
    # would answer it with the earlier write's result (r3).
    def ids(session):
        return [
            parse_qs(urlsplit(url).query)["requestId"][0]
            for method, url, _ in session.calls
            if method == "POST"
        ]

    assert set(ids(flaky)).isdisjoint(ids(first))
    # The pending final copy was polled by statement handle.
    assert any(
        method == "GET" and url.endswith("/api/v2/statements/h-1")
        for method, url, _ in flaky.calls
    )


def test_snowflake_errors_do_not_echo_vendor_messages(private_pem):
    session = FakeSession(
        lambda method, url, kwargs: FakeResponse(
            422, {"message": "SQL compilation error: secret object"}
        )
    )
    with pytest.raises(Exception) as raised:
        snowflake(private_pem, session).write(PATH, parquet_bytes(ROWS, FIELDS))
    assert "secret object" not in str(raised.value)
    assert "PRIVATE KEY" not in str(raised.value)


# --- Serializers and API --------------------------------------------------


@pytest.fixture
def encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


@pytest.fixture
def export_project(organization, workspace):
    return Project.objects.create(
        name="Warehouse exports",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
    )


def bigquery_payload(project, service_account, **overrides):
    return {
        "project_id": str(project.id),
        "row_type": "traces",
        "filters": {"filters": []},
        "format": "parquet",
        "interval": "daily",
        "destination": {
            "type": "bigquery",
            "project_id": "acme-analytics",
            "dataset": "warehouse_ds",
            "table": "observe_rows",
        },
        "credentials": {"service_account_json": json.dumps(service_account)},
        **overrides,
    }


def snowflake_payload(project, private_pem, **overrides):
    return {
        "project_id": str(project.id),
        "row_type": "spans",
        "filters": {"filters": []},
        "format": "parquet",
        "interval": "hourly",
        "destination": {
            "type": "snowflake",
            "account": "acme-xy12345",
            "user": "EXPORTER",
            "warehouse": "EXPORT_WH",
            "database": "ANALYTICS",
            "schema": "PUBLIC",
            "table": "OBSERVE_ROWS",
        },
        "credentials": {"private_key": private_pem},
        **overrides,
    }


@pytest.mark.parametrize("kind", ["bigquery", "snowflake"])
def test_warehouse_schedule_secrets_are_write_only(
    auth_client, export_project, encryption_key, service_account, private_pem, kind
):
    from integrations.services.credentials import CredentialManager
    from tracer.models.export_schedule import ExportSchedule

    payload = (
        bigquery_payload(export_project, service_account)
        if kind == "bigquery"
        else snowflake_payload(export_project, private_pem)
    )
    response = auth_client.post("/tracer/export-schedules/", payload, format="json")
    assert response.status_code == 201, response.data
    assert response.data["destination"]["type"] == kind
    item = ExportSchedule.objects.get(pk=response.data["id"])
    assert item.destination["type"] == kind
    stored = CredentialManager.decrypt(bytes(item.encrypted_credentials))
    if kind == "bigquery":
        assert stored == {"service_account": service_account}
        assert response.data["destination"]["dataset"] == "warehouse_ds"
    else:
        assert stored == {"private_key": private_pem}
        assert response.data["destination"]["account"] == "acme-xy12345"
    assert b"PRIVATE KEY" not in bytes(item.encrypted_credentials)
    detail = auth_client.get(f"/tracer/export-schedules/{item.id}/")
    listing = auth_client.get(
        "/tracer/export-schedules/", {"project_id": str(export_project.id)}
    )
    for result in (response, detail, listing):
        text = json.dumps(result.data, default=str)
        assert "PRIVATE KEY" not in text and "service_account_json" not in text
        assert "credentials" not in text and "private_key" not in text


@pytest.mark.parametrize(
    "change",
    [
        {"format": "csv"},
        {"compression": "gzip"},
        {"credentials": {"service_account_json": "not json"}},
        {
            "credentials": {
                "service_account_json": json.dumps({"type": "authorized_user"})
            }
        },
        {
            "destination": {
                "type": "bigquery",
                "project_id": "acme-analytics",
                "dataset": "bad-dataset!",
                "table": "t",
            }
        },
        {
            "destination": {
                "type": "bigquery",
                "project_id": "acme-analytics",
                "dataset": "d",
                "table": "t",
                "bucket": "x",
            }
        },
        {
            "destination": {
                "type": "warehouse",
                "project_id": "acme-analytics",
                "dataset": "d",
                "table": "t",
            }
        },
        {"credentials": {"aws_access_key_id": "a", "aws_secret_access_key": "b"}},
    ],
)
def test_invalid_bigquery_schedules_are_rejected(
    auth_client, export_project, encryption_key, service_account, change
):
    response = auth_client.post(
        "/tracer/export-schedules/",
        bigquery_payload(export_project, service_account, **change),
        format="json",
    )
    assert response.status_code == 400
    assert "PRIVATE KEY" not in json.dumps(response.data, default=str)


def test_bigquery_service_account_must_use_googles_token_endpoint(
    auth_client, export_project, encryption_key, service_account
):
    tampered = {**service_account, "token_uri": "https://attacker.invalid/token"}
    response = auth_client.post(
        "/tracer/export-schedules/",
        bigquery_payload(export_project, tampered),
        format="json",
    )
    assert response.status_code == 400


@pytest.mark.parametrize(
    "change",
    [
        {
            "credentials": {
                "private_key": "-----BEGIN PRIVATE KEY-----\nnot-a-key\n-----END PRIVATE KEY-----"
            }
        },
        {
            "destination": {
                "type": "snowflake",
                "account": "acme.evil.com/x",
                "user": "U",
                "warehouse": "W",
                "database": "D",
                "schema": "S",
                "table": "T",
            }
        },
        {
            "destination": {
                "type": "snowflake",
                "account": "acme",
                "user": "U",
                "warehouse": "W",
                "database": "D",
                "schema": "S",
                "table": "T; DROP TABLE X",
            }
        },
    ],
)
def test_invalid_snowflake_schedules_are_rejected(
    auth_client, export_project, encryption_key, private_pem, change
):
    response = auth_client.post(
        "/tracer/export-schedules/",
        snowflake_payload(export_project, private_pem, **change),
        format="json",
    )
    assert response.status_code == 400
    assert "not-a-key" not in json.dumps(response.data, default=str)


def test_changing_destination_type_requires_new_credentials(
    auth_client, export_project, encryption_key, service_account, private_pem
):
    created = auth_client.post(
        "/tracer/export-schedules/",
        bigquery_payload(export_project, service_account),
        format="json",
    )
    url = f"/tracer/export-schedules/{created.data['id']}/"
    destination = snowflake_payload(export_project, private_pem)["destination"]
    assert (
        auth_client.patch(url, {"destination": destination}, format="json").status_code
        == 400
    )
    switched = auth_client.patch(
        url,
        {"destination": destination, "credentials": {"private_key": private_pem}},
        format="json",
    )
    assert switched.status_code == 200, switched.data
    assert switched.data["destination"]["type"] == "snowflake"


def test_scheduled_bigquery_run_completes_without_download_url(
    auth_client,
    user,
    export_project,
    encryption_key,
    service_account,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    from integrations.services.credentials import CredentialManager
    from tracer.models.bulk_export import BulkExportJob
    from tracer.models.export_schedule import ExportSchedule
    from tracer.services.bulk_export import ExportPage, run_export
    from tracer.services.export_destination import (
        BigQueryExportDestination,
        get_export_destination,
    )
    from tracer.services.export_schedule import dispatch_due_exports

    schedule = ExportSchedule.objects.create(
        project=export_project,
        created_by=user,
        row_type="traces",
        format="parquet",
        filters={"filters": []},
        interval="hourly",
        destination={
            "type": "bigquery",
            "project_id": "acme-analytics",
            "dataset": "warehouse_ds",
            "table": "observe_rows",
        },
        encrypted_credentials=CredentialManager.encrypt(
            {"service_account": service_account}
        ),
    )
    ExportSchedule.objects.filter(pk=schedule.pk).update(
        created_at=timezone.now() - timedelta(hours=2)
    )
    session = FakeSession(bigquery_responder())
    monkeypatch.setattr(
        "tracer.services.export_destination._http_session", lambda: session
    )
    with patch("tracer.tasks.bulk_export.process_bulk_export.delay"):
        with django_capture_on_commit_callbacks(execute=True):
            job_id = dispatch_due_exports()[0]
    job = BulkExportJob.objects.get(pk=job_id)
    assert isinstance(get_export_destination(job), BigQueryExportDestination)
    run_export(job_id, read_page=lambda *_: ExportPage(rows=[{"trace_id": "t1"}]))
    job.refresh_from_db()
    assert job.status == "completed", job.error
    schedule.refresh_from_db()
    assert schedule.last_run_at is not None
    upload = [call for call in session.calls if call[0] == "PUT"][0]
    assert pq.read_table(BytesIO(upload[2]["data"])).to_pylist() == [
        {"_fi_run_id": str(job.id), "trace_id": "t1"}
    ]
    status = auth_client.get(f"/tracer/bulk-exports/{job.id}/")
    assert status.status_code == 200
    assert status.data["download_url"] is None


def test_legacy_s3_destination_is_still_selected(user, export_project, encryption_key):
    from integrations.services.credentials import CredentialManager
    from tracer.models.bulk_export import BulkExportJob
    from tracer.services.export_destination import (
        S3ExportDestination,
        get_export_destination,
    )

    job = BulkExportJob(
        project=export_project,
        created_by=user,
        row_type="traces",
        format="csv",
        destination={"bucket": "export-test", "prefix": "", "region": "us-east-1"},
        encrypted_credentials=CredentialManager.encrypt(
            {"aws_access_key_id": "a", "aws_secret_access_key": "b"}
        ),
    )
    with patch("boto3.client"):
        assert isinstance(get_export_destination(job), S3ExportDestination)


def test_connection_test_endpoint_reports_safe_results(
    auth_client, export_project, service_account, monkeypatch
):
    from tracer.services.export_destination import ExportConfigurationError

    url = "/tracer/export-schedules/test-connection/"
    payload = bigquery_payload(export_project, service_account)
    body = {key: payload[key] for key in ("project_id", "destination", "credentials")}
    with patch(
        "tracer.services.export_destination.BigQueryExportDestination.test_connection"
    ) as check:
        ok = auth_client.post(url, body, format="json")
    assert ok.status_code == 200 and ok.data == {"ok": True, "error": None}
    assert check.call_count == 1
    with patch(
        "tracer.services.export_destination.BigQueryExportDestination.test_connection",
        side_effect=ExportConfigurationError(
            "BigQuery denied permission to the dataset."
        ),
    ):
        denied = auth_client.post(url, body, format="json")
    assert denied.data == {
        "ok": False,
        "error": "BigQuery denied permission to the dataset.",
    }
    with patch(
        "tracer.services.export_destination.BigQueryExportDestination.test_connection",
        side_effect=RuntimeError("vendor secret"),
    ):
        broken = auth_client.post(url, body, format="json")
    assert broken.data["ok"] is False and "vendor secret" not in broken.data["error"]
    for result in (ok, denied, broken):
        assert "PRIVATE KEY" not in json.dumps(result.data)
    other = Project.no_workspace_objects.create(
        name="Other",
        organization=__import__(
            "accounts.models", fromlist=["Organization"]
        ).Organization.objects.create(name="Other org"),
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    assert (
        auth_client.post(
            url, {**body, "project_id": str(other.id)}, format="json"
        ).status_code
        == 404
    )


# --- exactly-once windows, stage cleanup, budgets, credentials ---------------


def _scheduled_bigquery(user, export_project, service_account):
    from integrations.services.credentials import CredentialManager
    from tracer.models.export_schedule import ExportSchedule

    schedule = ExportSchedule.objects.create(
        project=export_project,
        created_by=user,
        row_type="traces",
        format="parquet",
        filters={"filters": []},
        interval="hourly",
        destination={
            "type": "bigquery",
            "project_id": "acme-analytics",
            "dataset": "warehouse_ds",
            "table": "observe_rows",
        },
        encrypted_credentials=CredentialManager.encrypt(
            {"service_account": service_account}
        ),
    )
    ExportSchedule.objects.filter(pk=schedule.pk).update(
        created_at=timezone.now() - timedelta(hours=2)
    )
    return schedule


class KeyedWarehouse:
    """Rows land under the run key; a key already present is adopted."""

    def __init__(self, fail_after_landing=False):
        self.landed = {}
        self.attempts = []
        self.fail_after_landing = fail_after_landing

    def write(self, path, content):
        from tracer.services.export_destination import warehouse_run_id

        key = warehouse_run_id(path)
        self.attempts.append(key)
        if key not in self.landed:
            self.landed[key] = pq.read_table(content).to_pylist()
        if self.fail_after_landing:
            raise RuntimeError("worker died before the job was completed")

    def url(self, path):
        return None


def test_a_retried_window_reuses_the_failed_windows_run_key(
    user,
    export_project,
    encryption_key,
    service_account,
    django_capture_on_commit_callbacks,
):
    from tracer.models.bulk_export import BulkExportJob
    from tracer.services.bulk_export import ExportPage, run_export
    from tracer.services.export_schedule import dispatch_due_exports

    _scheduled_bigquery(user, export_project, service_account)
    warehouse = KeyedWarehouse(fail_after_landing=True)

    def page(*_):
        return ExportPage(rows=[{"trace_id": "t1"}])

    with patch("tracer.tasks.bulk_export.process_bulk_export.delay"):
        with django_capture_on_commit_callbacks(execute=True):
            first = dispatch_due_exports()[0]
        run_export(first, destination=warehouse, read_page=page)
        assert BulkExportJob.objects.get(pk=first).status == "failed"
        with django_capture_on_commit_callbacks(execute=True):
            second = dispatch_due_exports(now=timezone.now() + timedelta(minutes=10))[0]
        warehouse.fail_after_landing = False
        run_export(second, destination=warehouse, read_page=page)

    one, two = (BulkExportJob.objects.get(pk=pk) for pk in (first, second))
    assert two.status == "completed", two.error
    assert two.window_end == one.window_end
    assert two.filters == one.filters
    assert warehouse.attempts[0] == warehouse.attempts[1]
    assert len(warehouse.landed) == 1


def test_a_window_after_a_completed_one_gets_a_new_key(
    user,
    export_project,
    encryption_key,
    service_account,
    django_capture_on_commit_callbacks,
):
    from tracer.models.bulk_export import BulkExportJob
    from tracer.services.bulk_export import ExportPage, run_export
    from tracer.services.export_schedule import dispatch_due_exports

    _scheduled_bigquery(user, export_project, service_account)
    warehouse = KeyedWarehouse()
    with patch("tracer.tasks.bulk_export.process_bulk_export.delay"):
        with django_capture_on_commit_callbacks(execute=True):
            first = dispatch_due_exports()[0]
        run_export(
            first,
            destination=warehouse,
            read_page=lambda *_: ExportPage(rows=[{"trace_id": "t1"}]),
        )
        assert BulkExportJob.objects.get(pk=first).status == "completed"
        with django_capture_on_commit_callbacks(execute=True):
            second = dispatch_due_exports(now=timezone.now() + timedelta(hours=2))[0]
        run_export(
            second,
            destination=warehouse,
            read_page=lambda *_: ExportPage(rows=[{"trace_id": "t2"}]),
        )
    assert len(set(warehouse.attempts)) == 2


def test_a_job_past_its_deadline_stops_inside_the_destination_write(
    service_account,
):
    from tracer.services.export_destination import WarehouseExportError

    session = FakeSession(bigquery_responder())
    destination = bigquery(service_account, session)
    destination.deadline = 1.0  # long past
    with pytest.raises(WarehouseExportError):
        destination.write(PATH, parquet_bytes(ROWS, FIELDS))
    assert not [call for call in session.calls if call[0] == "PUT"]


def test_bigquery_resubmits_under_a_new_job_id_after_a_failed_load(service_account):
    from tracer.services.export_destination import warehouse_job_id

    base = warehouse_job_id(RUN_ID)
    posted = []

    def respond(method, url, kwargs):
        if url == "https://oauth2.googleapis.com/token":
            return FakeResponse(200, {"access_token": "t", "expires_in": 3600})
        if method == "POST":
            posted.append(kwargs["json"]["jobReference"]["jobId"])
            if len(posted) == 1:
                return FakeResponse(409)
            return FakeResponse(
                200,
                {},
                {"Location": "https://bigquery.googleapis.com/upload/session-1"},
            )
        if method == "PUT":
            return FakeResponse(200, {"status": {"state": "RUNNING"}})
        if method == "GET" and f"/jobs/{base}_r1" in url:
            return FakeResponse(200, {"status": {"state": "DONE"}})
        if method == "GET" and f"/jobs/{base}" in url:
            return FakeResponse(
                200, {"status": {"state": "DONE", "errorResult": {"reason": "invalid"}}}
            )
        raise AssertionError(f"unexpected request {method} {url}")

    session = FakeSession(respond)
    bigquery(service_account, session).write(PATH, parquet_bytes(ROWS, FIELDS))

    assert posted == [base, f"{base}_r1"]
    assert len([call for call in session.calls if call[0] == "PUT"]) == 1


def _stage_responder(fail_on=None, stale=()):
    def respond(method, url, kwargs):
        if method == "GET":
            return FakeResponse(200, {"statementHandle": "h-1", "data": []})
        statement = kwargs["json"]["statement"]
        if fail_on and fail_on in statement:
            return FakeResponse(422, {"message": "SQL compilation error"})
        if "INFORMATION_SCHEMA" in statement:
            return FakeResponse(200, {"data": [[name] for name in stale]})
        return FakeResponse(200, {"statementHandle": "h-0", "data": []})

    return respond


def test_snowflake_drops_the_stage_when_a_batch_fails(private_pem):
    from tracer.services.export_destination import WarehouseExportError

    session = FakeSession(
        _stage_responder(fail_on="INSERT INTO ANALYTICS.PUBLIC.OBSERVE_ROWS_FI_STAGE")
    )
    with pytest.raises(WarehouseExportError):
        snowflake(private_pem, session).write(PATH, parquet_bytes(ROWS, FIELDS))
    sql = statements(session)
    assert any(s.startswith("DROP TABLE IF EXISTS") and "_FI_STAGE_" in s for s in sql)


def test_snowflake_sweeps_stale_stage_tables_at_the_start_of_a_run(private_pem):
    session = FakeSession(
        _stage_responder(
            stale=["OBSERVE_ROWS_FI_STAGE_" + "A" * 32, "OBSERVE_ROWS_KEEP_THIS"]
        )
    )
    snowflake(private_pem, session).write(PATH, parquet_bytes(ROWS, FIELDS))
    sql = statements(session)
    sweep = next(i for i, s in enumerate(sql) if "INFORMATION_SCHEMA" in s)
    assert "_FI_STAGE_" in sql[sweep]
    drop = next(
        i for i, s in enumerate(sql) if "DROP TABLE IF EXISTS" in s and "A" * 32 in s
    )
    assert (
        sweep
        < drop
        < next(i for i, s in enumerate(sql) if s.startswith("CREATE OR REPLACE"))
    )
    assert not any("KEEP_THIS" in s for s in sql if s.startswith("DROP"))


def test_snowflake_batches_are_cut_on_a_byte_budget(private_pem):
    from tracer.services.export_destination import SNOWFLAKE_BATCH_BYTES

    big = "x" * (5 * 1024 * 1024)
    rows = [
        {"trace_id": f"t{i}", "Trace Name": big, "eval.score": None} for i in range(6)
    ]
    session = FakeSession(_stage_responder())
    snowflake(private_pem, session).write(PATH, parquet_bytes(rows, FIELDS))
    inserts = [
        call[2]["json"]
        for call in session.calls
        if call[0] == "POST" and "bindings" in call[2]["json"]
    ]
    assert len(inserts) >= 2
    for body in inserts:
        size = sum(len(str(v)) for b in body["bindings"].values() for v in b["value"])
        assert size <= SNOWFLAKE_BATCH_BYTES + 6 * 1024 * 1024


def test_snowflake_connection_test_has_its_own_short_budget(private_pem, monkeypatch):
    from tracer.services.export_destination import WarehouseExportError

    slept = []
    monkeypatch.setattr("tracer.services.export_destination._sleep", slept.append)

    down = FakeSession(lambda *_: FakeResponse(503))
    with pytest.raises(WarehouseExportError):
        snowflake(private_pem, down).test_connection()
    assert len([c for c in down.calls if c[0] == "POST"]) == 1
    assert down.calls[0][2]["timeout"] == (5, 15)

    pending = FakeSession(lambda *_: FakeResponse(202, {"statementHandle": "h-1"}))
    with pytest.raises(WarehouseExportError):
        snowflake(private_pem, pending).test_connection()
    assert sum(slept) <= 20


def test_bigquery_connection_test_makes_one_short_attempt(service_account):
    from tracer.services.export_destination import WarehouseExportError

    def respond(method, url, kwargs):
        if url == "https://oauth2.googleapis.com/token":
            return FakeResponse(200, {"access_token": "t", "expires_in": 3600})
        return FakeResponse(503)

    session = FakeSession(respond)
    with pytest.raises(WarehouseExportError):
        bigquery(service_account, session).test_connection()
    gets = [c for c in session.calls if c[0] == "GET"]
    assert len(gets) == 1 and gets[0][2]["timeout"] == (5, 15)


def test_the_connection_test_endpoint_is_throttled_per_user(
    auth_client, export_project, service_account
):
    url = "/tracer/export-schedules/test-connection/"
    payload = bigquery_payload(export_project, service_account)
    body = {key: payload[key] for key in ("project_id", "destination", "credentials")}
    with patch(
        "tracer.services.export_destination.BigQueryExportDestination.test_connection"
    ):
        codes = [
            auth_client.post(url, body, format="json").status_code for _ in range(40)
        ]
    assert 429 in codes
    assert codes[0] == 200


@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_a_terminal_warehouse_job_no_longer_holds_the_credentials(
    outcome,
    user,
    export_project,
    encryption_key,
    service_account,
    django_capture_on_commit_callbacks,
):
    from tracer.models.bulk_export import BulkExportJob
    from tracer.services.bulk_export import ExportPage, run_export
    from tracer.services.export_schedule import dispatch_due_exports

    _scheduled_bigquery(user, export_project, service_account)
    with patch("tracer.tasks.bulk_export.process_bulk_export.delay"):
        with django_capture_on_commit_callbacks(execute=True):
            job_id = dispatch_due_exports()[0]
    assert bytes(BulkExportJob.objects.get(pk=job_id).encrypted_credentials)
    run_export(
        job_id,
        destination=KeyedWarehouse(fail_after_landing=outcome == "failed"),
        read_page=lambda *_: ExportPage(rows=[{"trace_id": "t1"}]),
    )
    job = BulkExportJob.objects.get(pk=job_id)
    assert job.status == outcome
    assert not job.encrypted_credentials


def test_a_domain_scoped_bigquery_project_is_accepted(
    auth_client, export_project, encryption_key, service_account
):
    payload = bigquery_payload(export_project, service_account)
    payload["destination"]["project_id"] = "example.com:acme-analytics"
    response = auth_client.post("/tracer/export-schedules/", payload, format="json")
    assert response.status_code == 201, response.data


# --- r3: request ids per write, retargeted windows, dataset location ---------


@pytest.fixture(autouse=True)
def no_real_warehouse(monkeypatch):
    """A destination built without a fake session must never reach a network."""

    class Refusing:
        def request(self, *args, **kwargs):
            raise AssertionError("a warehouse test reached for a real HTTP session")

    monkeypatch.setattr(
        "tracer.services.export_destination._http_session", lambda: Refusing()
    )


class StatefulSnowflake:
    """A Snowflake that remembers request ids like the SQL API: a statement
    resent under a known requestId is not executed again, its first result is
    returned. Tables are lists of rows; failures are injected by insert count."""

    def __init__(self, fail_on_inserts=None):
        self.stages = {}
        self.table = []
        self.results = {}
        self.inserts = 0
        self.fail_on_inserts = fail_on_inserts or {}
        self.request_ids = []
        self.insert_index = {}

    def respond(self, method, url, kwargs):
        if method == "GET":
            return FakeResponse(200, {"statementHandle": "h", "data": []})
        request_id = parse_qs(urlsplit(url).query)["requestId"][0]
        self.request_ids.append(request_id)
        if request_id in self.results:
            return self.results[request_id]
        body = kwargs["json"]
        statement = body["statement"]
        if "INFORMATION_SCHEMA" in statement:
            return FakeResponse(200, {"data": []})
        if statement.startswith("INSERT INTO") and "bindings" in body:
            stage = statement.split()[2]
            # A resend of one statement keeps its position in this write.
            if request_id not in self.insert_index:
                self.inserts += 1
                self.insert_index[request_id] = self.inserts
            position = self.insert_index[request_id]
            failures = self.fail_on_inserts.get(position, 0)
            if failures:
                self.fail_on_inserts[position] = failures - 1
                return FakeResponse(503)
            columns = [
                body["bindings"][str(i)]["value"]
                for i in range(1, len(body["bindings"]) + 1)
            ]
            self.stages.setdefault(stage, []).extend(zip(*columns, strict=True))
        elif "DELETE FROM" in statement:
            stage = next(
                part for part in statement.split() if "_FI_STAGE_" in part
            ).rstrip(";")
            run_key = statement.split("= '")[1].split("'")[0]
            self.table = [row for row in self.table if row[0] != run_key]
            self.table.extend(self.stages.get(stage, []))
        elif statement.startswith("INSERT INTO") and "SELECT" in statement:
            stage = statement.split(" FROM ")[1].split()[0]
            run_key = (
                statement.split("= '")[1].split("'")[0] if "= '" in statement else None
            )
            if not (run_key and any(row[0] == run_key for row in self.table)):
                self.table.extend(self.stages.get(stage, []))
        elif statement.startswith("CREATE OR REPLACE"):
            self.stages[statement.split()[5]] = []
        elif statement.startswith("DROP TABLE"):
            self.stages.pop(statement.split()[-1], None)
        response = FakeResponse(200, {"statementHandle": "h", "data": []})
        self.results[request_id] = response
        return response


def test_a_retried_snowflake_window_lands_every_row_exactly_once(
    private_pem, monkeypatch
):
    from tracer.services import export_destination as module

    monkeypatch.setattr(module, "SNOWFLAKE_BATCH_ROWS", 1)
    rows = [
        {"trace_id": f"t{i}", "Trace Name": f"n{i}", "eval.score": None}
        for i in range(6)
    ]
    content = parquet_bytes(rows, FIELDS)
    # Run 1 dies on insert 5 (three 503s); run 2 gets one 503 on insert 4.
    warehouse = StatefulSnowflake(fail_on_inserts={5: 3})
    first = FakeSession(warehouse.respond)
    with pytest.raises(module.WarehouseExportError):
        snowflake(private_pem, first).write(PATH, content)
    warehouse.inserts = 0
    warehouse.insert_index = {}
    warehouse.fail_on_inserts = {4: 1}
    second = FakeSession(warehouse.respond)
    snowflake(private_pem, second).write(PATH, content)

    assert sorted(row[1] for row in warehouse.table) == [f"t{i}" for i in range(6)]


def test_snowflake_request_ids_are_new_for_every_write(private_pem):
    def ids(session):
        return {
            parse_qs(urlsplit(url).query)["requestId"][0]
            for method, url, _ in session.calls
            if method == "POST"
        }

    one = FakeSession(snowflake_responder())
    two = FakeSession(snowflake_responder())
    snowflake(private_pem, one).write(PATH, parquet_bytes(ROWS, FIELDS))
    snowflake(private_pem, two).write(PATH, parquet_bytes(ROWS, FIELDS))
    assert ids(one).isdisjoint(ids(two))


def test_the_snowflake_copy_replaces_the_runs_rows_in_one_transaction(private_pem):
    session = FakeSession(snowflake_responder())
    snowflake(private_pem, session).write(PATH, parquet_bytes(ROWS, FIELDS))
    copies = [
        call[2]["json"]
        for call in session.calls
        if call[0] == "POST" and "DELETE FROM" in call[2]["json"]["statement"]
    ]
    assert len(copies) == 1
    statement = copies[0]["statement"]
    assert statement.index("DELETE FROM") < statement.index("INSERT INTO")
    assert statement.lstrip().upper().startswith("BEGIN")
    assert statement.rstrip().rstrip(";").upper().endswith("COMMIT")
    assert copies[0]["parameters"]["MULTI_STATEMENT_COUNT"] == 4
    assert "NOT EXISTS" not in statement


def test_a_stage_drop_after_the_deadline_still_runs(private_pem):
    session = FakeSession(
        _stage_responder(fail_on="INSERT INTO ANALYTICS.PUBLIC.OBSERVE_ROWS_FI_STAGE")
    )
    destination = snowflake(private_pem, session)
    destination.deadline = None
    import time

    original = destination._execute

    def late(statement, request_id, **kwargs):
        if statement.startswith("INSERT INTO ANALYTICS.PUBLIC.OBSERVE_ROWS_FI_STAGE"):
            destination.deadline = time.time() - 1  # the deadline passes here
        return original(statement, request_id, **kwargs)

    destination._execute = late
    with pytest.raises(Exception):  # noqa: B017 - any refusal ends the write
        destination.write(PATH, parquet_bytes(ROWS, FIELDS))
    assert any(
        s.startswith("DROP TABLE IF EXISTS") and "_FI_STAGE_" in s
        for s in statements(session)
    )


def test_a_failing_stage_sweep_does_not_fail_the_load(private_pem):
    def respond(method, url, kwargs):
        if method == "POST" and "INFORMATION_SCHEMA" in kwargs["json"]["statement"]:
            return FakeResponse(422)
        return FakeResponse(200, {"statementHandle": "h-0", "data": []})

    session = FakeSession(respond)
    snowflake(private_pem, session).write(PATH, parquet_bytes(ROWS, FIELDS))
    assert any("DELETE FROM" in s for s in statements(session))


def test_snowflake_batches_weigh_utf8_bytes_not_characters(private_pem):
    from tracer.services.export_destination import SNOWFLAKE_BATCH_BYTES

    # 3 bytes per character: 2.5M characters is 7.5 MB, so two rows pass 8 MB.
    wide = "字" * 2_500_000
    rows = [
        {"trace_id": f"t{i}", "Trace Name": wide, "eval.score": None} for i in range(3)
    ]
    session = FakeSession(_stage_responder())
    snowflake(private_pem, session).write(PATH, parquet_bytes(rows, FIELDS))
    inserts = [
        call[2]["json"]
        for call in session.calls
        if call[0] == "POST" and "bindings" in call[2]["json"]
    ]
    assert len(inserts) == 3
    for body in inserts:
        size = sum(
            len(str(v).encode()) for b in body["bindings"].values() for v in b["value"]
        )
        assert size <= SNOWFLAKE_BATCH_BYTES + 8 * 1024 * 1024


def test_bigquery_adoption_reads_the_dataset_location_first(service_account):
    from tracer.services.export_destination import warehouse_job_id

    base = warehouse_job_id(RUN_ID)
    seen = []

    def respond(method, url, kwargs):
        if url == "https://oauth2.googleapis.com/token":
            return FakeResponse(200, {"access_token": "t", "expires_in": 3600})
        if method == "POST":
            return FakeResponse(409)
        if method == "GET" and url.endswith("/datasets/warehouse_ds"):
            return FakeResponse(200, {"location": "asia-south1"})
        if method == "GET" and f"/jobs/{base}" in url:
            seen.append(url)
            if "location=asia-south1" not in url:
                return FakeResponse(404)
            return FakeResponse(200, {"status": {"state": "DONE"}})
        raise AssertionError(f"unexpected request {method} {url}")

    session = FakeSession(respond)
    destination = bigquery(service_account, session, location=None)
    destination.write(PATH, parquet_bytes(ROWS, FIELDS))
    assert seen and all("location=asia-south1" in url for url in seen)


def _failed_bigquery_window(user, export_project, service_account, **destination):
    """A schedule whose first window failed; returns (schedule, failed job)."""
    from tracer.models.bulk_export import BulkExportJob
    from tracer.services.bulk_export import fail_export
    from tracer.services.export_schedule import dispatch_due_exports

    schedule = _scheduled_bigquery(user, export_project, service_account)
    with patch("tracer.tasks.bulk_export.process_bulk_export.delay"):
        job_id = dispatch_due_exports()[0]
    BulkExportJob.objects.filter(pk=job_id).update(status="running")
    fail_export(job_id)
    return schedule, BulkExportJob.objects.get(pk=job_id)


def test_a_destination_patch_after_a_failure_exports_to_the_new_target(
    user,
    export_project,
    encryption_key,
    service_account,
    django_capture_on_commit_callbacks,
):
    from tracer.models.bulk_export import BulkExportJob
    from tracer.services.export_schedule import dispatch_due_exports

    schedule, failed = _failed_bigquery_window(user, export_project, service_account)
    schedule.destination = {**schedule.destination, "table": "moved_rows"}
    schedule.save(update_fields=["destination"])
    with patch("tracer.tasks.bulk_export.process_bulk_export.delay"):
        with django_capture_on_commit_callbacks(execute=True):
            retry = BulkExportJob.objects.get(
                pk=dispatch_due_exports(now=timezone.now() + timedelta(minutes=10))[0]
            )
    assert retry.destination["table"] == "moved_rows"
    assert retry.destination["run_key"] != failed.destination["run_key"]


def test_an_unchanged_target_keeps_the_failed_windows_run_key_and_takes_new_settings(
    user,
    export_project,
    encryption_key,
    service_account,
    django_capture_on_commit_callbacks,
):
    from tracer.models.bulk_export import BulkExportJob
    from tracer.services.export_schedule import dispatch_due_exports

    schedule, failed = _failed_bigquery_window(user, export_project, service_account)
    schedule.destination = {**schedule.destination, "location": "EU"}
    schedule.save(update_fields=["destination"])
    with patch("tracer.tasks.bulk_export.process_bulk_export.delay"):
        with django_capture_on_commit_callbacks(execute=True):
            retry = BulkExportJob.objects.get(
                pk=dispatch_due_exports(now=timezone.now() + timedelta(minutes=10))[0]
            )
    assert retry.destination["run_key"] == failed.destination["run_key"]
    assert retry.destination["location"] == "EU"
    assert retry.window_end == failed.window_end


def test_a_window_whose_bigquery_ids_are_spent_opens_a_fresh_run_key(
    user,
    export_project,
    encryption_key,
    service_account,
    django_capture_on_commit_callbacks,
):
    from tracer.models.bulk_export import BulkExportJob
    from tracer.services.bulk_export import fail_export
    from tracer.services.export_destination import BIGQUERY_RESUBMITS
    from tracer.services.export_schedule import dispatch_due_exports

    _schedule, failed = _failed_bigquery_window(user, export_project, service_account)
    key = failed.destination["run_key"]
    latest = failed
    for attempt in range(BIGQUERY_RESUBMITS - 1):
        with patch("tracer.tasks.bulk_export.process_bulk_export.delay"):
            with django_capture_on_commit_callbacks(execute=True):
                pk = dispatch_due_exports(
                    now=timezone.now() + timedelta(minutes=10 * (attempt + 1))
                )[0]
        BulkExportJob.objects.filter(pk=pk).update(status="running")
        fail_export(pk)
        latest = BulkExportJob.objects.get(pk=pk)
    with patch("tracer.tasks.bulk_export.process_bulk_export.delay"):
        with django_capture_on_commit_callbacks(execute=True):
            fresh = BulkExportJob.objects.get(
                pk=dispatch_due_exports(now=timezone.now() + timedelta(hours=3))[0]
            )
    assert latest.destination["run_key"] == key
    assert fresh.destination["run_key"] != key
