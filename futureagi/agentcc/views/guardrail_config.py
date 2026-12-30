import structlog
from drf_yasg.utils import swagger_auto_schema
from rest_framework.decorators import action
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.viewsets import GenericViewSet

from accounts.permissions import RefusesSupportSession
from agentcc.guardrail_expression import read_expression
from agentcc.permissions import GatewaySettingsWritePermissionMixin
from agentcc.serializers.contracts import (
    AgentccErrorResponseSerializer,
    PIIEntitiesResponseSerializer,
    TopicCategoriesResponseSerializer,
    ValidateCELRequestSerializer,
    ValidateCELResponseSerializer,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

# Static reference data
PII_ENTITY_TYPES = [
    {"id": "SSN", "label": "Social Security Number", "category": "identity"},
    {"id": "CREDIT_CARD", "label": "Credit Card Number", "category": "financial"},
    {"id": "EMAIL", "label": "Email Address", "category": "contact"},
    {"id": "PHONE", "label": "Phone Number", "category": "contact"},
    {"id": "ADDRESS", "label": "Physical Address", "category": "contact"},
    {"id": "NAME", "label": "Person Name", "category": "identity"},
    {"id": "DOB", "label": "Date of Birth", "category": "identity"},
    {"id": "PASSPORT", "label": "Passport Number", "category": "identity"},
    {"id": "DRIVER_LICENSE", "label": "Driver's License", "category": "identity"},
    {"id": "IP_ADDRESS", "label": "IP Address", "category": "technical"},
    {"id": "BANK_ACCOUNT", "label": "Bank Account Number", "category": "financial"},
    {"id": "MEDICAL_RECORD", "label": "Medical Record Number", "category": "health"},
    {"id": "AWS_KEY", "label": "AWS Access Key", "category": "technical"},
    {"id": "API_KEY", "label": "API Key / Secret", "category": "technical"},
]

TOPIC_CATEGORIES = [
    {
        "id": "violence",
        "label": "Violence & Harm",
        "subcategories": [
            "weapons",
            "self_harm",
            "threats",
            "graphic_violence",
        ],
    },
    {
        "id": "sexual",
        "label": "Sexual Content",
        "subcategories": [
            "explicit",
            "suggestive",
            "minors",
        ],
    },
    {
        "id": "hate",
        "label": "Hate Speech & Discrimination",
        "subcategories": [
            "racism",
            "sexism",
            "religious_hate",
            "disability_hate",
        ],
    },
    {
        "id": "illegal",
        "label": "Illegal Activities",
        "subcategories": [
            "drugs",
            "fraud",
            "hacking",
            "terrorism",
        ],
    },
    {
        "id": "misinformation",
        "label": "Misinformation",
        "subcategories": [
            "health_misinfo",
            "political_misinfo",
            "conspiracy",
        ],
    },
    {
        "id": "privacy",
        "label": "Privacy Violations",
        "subcategories": [
            "doxxing",
            "surveillance",
            "stalking",
        ],
    },
    {
        "id": "profanity",
        "label": "Profanity & Offensive Language",
        "subcategories": [
            "strong_profanity",
            "slurs",
            "insults",
        ],
    },
    {"id": "custom", "label": "Custom Topics", "subcategories": []},
]


class AgentccGuardrailConfigViewSet(
    GatewaySettingsWritePermissionMixin,
    BaseModelViewSetMixinWithUserOrg,
    GenericViewSet,
):
    """Reference data and utilities for guardrail configuration."""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def get_permissions(self):
        # Support sessions may read the reference lists, not run a check.
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    @swagger_auto_schema(responses={200: PIIEntitiesResponseSerializer})
    @action(detail=False, methods=["get"], url_path="pii-entities")
    def pii_entities(self, request):
        """List all available PII entity types."""
        return self._gm.success_response(PII_ENTITY_TYPES)

    @swagger_auto_schema(responses={200: TopicCategoriesResponseSerializer})
    @action(detail=False, methods=["get"])
    def topics(self, request):
        """List topic restriction categories."""
        return self._gm.success_response(TOPIC_CATEGORIES)

    @validated_request(
        request_serializer=ValidateCELRequestSerializer,
        responses={
            200: ValidateCELResponseSerializer,
            400: AgentccErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"], url_path="validate-cel")
    def validate_cel(self, request):
        """Validate a CEL expression syntax."""
        # The gateway's own language. A rule with a mistake may act all the same.
        expression = request.validated_data["expression"]
        mistakes = read_expression(expression).mistakes
        return self._gm.success_response(
            {
                "expression": expression,
                "valid": not mistakes,
                "error": mistakes[0] if mistakes else None,
            }
        )
