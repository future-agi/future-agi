"""Length bounds and linear-time scanning for the validate-cel endpoint."""

import time
import uuid

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.services.workspace_membership import create_workspace_membership
from agentcc.serializers.contracts import (
    MAX_CEL_EXPRESSION_LENGTH,
    ValidateCELRequestSerializer,
)
from agentcc.views.guardrail_config import _scan_cel_syntax, _validate_cel_syntax
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

VALIDATE_CEL_URL = "/agentcc/guardrail-configs/validate-cel/"


@pytest.mark.unit
class TestValidateCELBoundsAndLinearScan:
    """Serializer and syntax-scanner bounds for CEL validation."""

    def test_serializer_accepts_max_length_expression(self) -> None:
        serializer = ValidateCELRequestSerializer(
            data={"expression": "a" * MAX_CEL_EXPRESSION_LENGTH}
        )
        assert serializer.is_valid(), serializer.errors

    @pytest.mark.parametrize(
        "expression",
        [
            pytest.param("a" * (MAX_CEL_EXPRESSION_LENGTH + 1), id="one-over-limit"),
            pytest.param(
                " " * (MAX_CEL_EXPRESSION_LENGTH + 1) + "1 == 1",
                id="whitespace-padded-over-limit",
            ),
        ],
    )
    def test_serializer_rejects_oversized_expression(self, expression: str) -> None:
        serializer = ValidateCELRequestSerializer(data={"expression": expression})

        assert not serializer.is_valid()
        assert "expression" in serializer.errors
        assert str(MAX_CEL_EXPRESSION_LENGTH) in str(serializer.errors["expression"])

    @pytest.mark.parametrize(
        ("expression", "expected_valid", "expected_error"),
        [
            pytest.param("1 == 1", True, None, id="comparison"),
            pytest.param("request.model == 'gpt-4'", True, None, id="field-equality"),
            pytest.param("foo()", True, None, id="empty-arg-call"),
            pytest.param("foo(bar)", True, None, id="function-call"),
            pytest.param("request.text.contains('ok')", True, None, id="method-call"),
            pytest.param(
                "()", False, "Empty parentheses without function call", id="bare-parens"
            ),
            pytest.param(
                "() && a",
                False,
                "Empty parentheses without function call",
                id="empty-parens-with-ident",
            ),
            pytest.param(
                "(a == 1",
                False,
                "Unbalanced parentheses: missing ')'",
                id="missing-close-paren",
            ),
            pytest.param(
                "a == 1)",
                False,
                "Unbalanced parentheses: unexpected ')'",
                id="unexpected-close-paren",
            ),
            pytest.param(
                "a &&& b", False, "Invalid operator sequence", id="triple-and"
            ),
            pytest.param("a ||| b", False, "Invalid operator sequence", id="triple-or"),
            pytest.param(
                "123",
                False,
                "Expression must contain at least one comparison, function call, "
                "or identifier",
                id="bare-number",
            ),
            pytest.param(
                "   ", False, "Expression must be a non-empty string", id="blank"
            ),
            pytest.param(
                None, False, "Expression must be a non-empty string", id="none"
            ),
            pytest.param(
                "a" * (MAX_CEL_EXPRESSION_LENGTH + 1),
                False,
                f"Expression must be at most {MAX_CEL_EXPRESSION_LENGTH} characters",
                id="over-limit",
            ),
        ],
    )
    def test_validate_cel_syntax_rules(
        self,
        expression: object,
        expected_valid: bool,
        expected_error: str | None,
    ) -> None:
        valid, error = _validate_cel_syntax(expression)
        assert (valid, error) == (expected_valid, expected_error)

    @pytest.mark.parametrize(
        ("expr", "expected_valid", "expected_error"),
        [
            pytest.param("a" * 50_000, True, None, id="long-word-run-no-paren"),
            pytest.param(
                "()" + "a" * 49_998,
                False,
                "Empty parentheses without function call",
                id="empty-parens-followed-by-long-word-run",
            ),
        ],
    )
    def test_scan_cel_syntax_runs_in_linear_time(
        self,
        expr: str,
        expected_valid: bool,
        expected_error: str | None,
    ) -> None:
        started = time.perf_counter()
        valid, error = _scan_cel_syntax(expr)
        elapsed = time.perf_counter() - started

        assert (valid, error) == (expected_valid, expected_error)
        assert elapsed < 1.0, f"CEL scan took {elapsed:.3f}s on {len(expr)} chars"


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestValidateCELEndpointBounds:
    """API-level enforcement of CEL expression bounds and linear scanning."""

    @pytest.fixture
    def member_client(self, organization, workspace):
        member = User.objects.create_user(
            email=f"cel-member-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="CEL Member",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        org_membership = OrganizationMembership.no_workspace_objects.create(
            user=member,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        create_workspace_membership(
            workspace=workspace,
            user=member,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=org_membership,
            is_active=True,
        )
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=member)
        client.set_workspace(workspace)
        try:
            yield client
        finally:
            client.stop_workspace_injection()

    @pytest.mark.parametrize(
        "expression",
        [
            pytest.param("a" * (MAX_CEL_EXPRESSION_LENGTH + 1), id="one-over-limit"),
            pytest.param(
                " " * (MAX_CEL_EXPRESSION_LENGTH + 1) + "1 == 1",
                id="whitespace-padded-over-limit",
            ),
        ],
    )
    def test_validate_cel_rejects_oversized_input_with_400(
        self, member_client, expression: str
    ) -> None:
        response = member_client.post(
            VALIDATE_CEL_URL, {"expression": expression}, format="json"
        )

        assert response.status_code == 400, response.content
        body = response.json()
        details = body.get("details", body)
        assert "expression" in details, body
        assert str(MAX_CEL_EXPRESSION_LENGTH) in str(details["expression"])

    @pytest.mark.parametrize(
        ("expression", "expected_valid"),
        [
            pytest.param("a" * MAX_CEL_EXPRESSION_LENGTH, True, id="max-word-run"),
            pytest.param(
                "()" + "a" * (MAX_CEL_EXPRESSION_LENGTH - 2),
                False,
                id="max-empty-parens-word-run",
            ),
        ],
    )
    def test_validate_cel_handles_large_input_within_limit_in_linear_time(
        self, member_client, expression: str, expected_valid: bool
    ) -> None:
        started = time.perf_counter()
        response = member_client.post(
            VALIDATE_CEL_URL, {"expression": expression}, format="json"
        )
        elapsed = time.perf_counter() - started

        assert response.status_code == 200, response.content
        assert response.json()["result"]["valid"] is expected_valid
        assert elapsed < 2.0, f"validate-cel took {elapsed:.3f}s on max-length input"
