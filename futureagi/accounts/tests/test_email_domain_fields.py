import pytest
from django.core.exceptions import ValidationError
from rest_framework.exceptions import ValidationError as APIValidationError
from rest_framework.validators import UniqueValidator

from accounts.models import User
from accounts.serializers.contracts import (
    AWSMarketplaceSignupRequestSerializer,
    GCPMarketplaceSignupRequestSerializer,
    LoginRequestSerializer,
    SignupRequestSerializer,
    WorkspaceCreateRequestSerializer,
)
from accounts.serializers.user import CreateMemberSerializer, UserSignupSerializer
from accounts.serializers.workspace import WorkspaceInviteSerializer
from tracer.serializers.shared_link import AddAccessSerializer


@pytest.mark.parametrize(
    ("serializer_class", "key", "is_list"),
    [
        (SignupRequestSerializer, "email", False),
        (AWSMarketplaceSignupRequestSerializer, "email", False),
        (GCPMarketplaceSignupRequestSerializer, "email", False),
        (CreateMemberSerializer, "email", False),
        (LoginRequestSerializer, "email", False),
        (WorkspaceCreateRequestSerializer, "emails", True),
        (WorkspaceInviteSerializer, "emails", True),
        (AddAccessSerializer, "emails", True),
    ],
)
def test_email_domain_is_only_encoded_for_syntax(serializer_class, key, is_list):
    field = serializer_class().fields[key]
    for address in (
        "User@𠀀.Example.Test",
        "User@xn--j50i.Example.Test",
        "owner@acme\N{IDEOGRAPHIC FULL STOP}invalid",
    ):
        value = [address] if is_list else address
        assert field.run_validation(value) == value
    with pytest.raises(APIValidationError):
        field.run_validation(
            ["user@-bad-.example"] if is_list else "user@-bad-.example"
        )


def test_signup_keeps_model_field_constraints():
    email = UserSignupSerializer().fields["email"]
    assert email.max_length == User._meta.get_field("email").max_length
    assert any(isinstance(v, UniqueValidator) for v in email.validators)


def test_user_email_form_and_model_keep_spelling():
    model_field = User._meta.get_field("email")
    form_field = model_field.formfield()
    for address in (
        "User@𠀀.Example.Test",
        "User@xn--j50i.Example.Test",
        "owner@acme\N{IDEOGRAPHIC FULL STOP}invalid",
    ):
        assert model_field.clean(address, User()) == address
        assert form_field.clean(address) == address
    with pytest.raises(ValidationError):
        model_field.clean("user@-bad-.example", User())
