"""Email syntax checks for API inputs; identity and persistence use the original value."""

from typing import TYPE_CHECKING, Any

from django import forms
from django.core.validators import EmailValidator
from django.db import models
from rest_framework import serializers


class InternationalizedEmailValidator(EmailValidator):
    def validate_domain_part(self, domain_part: str) -> bool:
        if super().validate_domain_part(domain_part):
            return True
        if domain_part.isascii():
            return False
        try:
            # Validate DNS labels, without rewriting the local part or the address
            # passed to length, uniqueness, or application-specific validators.
            # Django 5.1 used Python's IDNA codec for this fallback.
            ascii_domain = domain_part.encode("idna").decode("ascii")
        except UnicodeError:
            return False
        return super().validate_domain_part(ascii_domain)


class IDNAEmailField(serializers.EmailField):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # Only the syntax validator should see an ASCII domain. In particular,
        # a model-derived UniqueValidator must still query the submitted value.
        self.validators = [
            InternationalizedEmailValidator(
                message=validator.message,
                code=validator.code,
                allowlist=validator.domain_allowlist,
            )
            if type(validator) is EmailValidator
            else validator
            for validator in self.validators
        ]


class IDNAFormEmailField(forms.EmailField):
    default_validators = [InternationalizedEmailValidator()]


if TYPE_CHECKING:
    _EmailField = models.EmailField[str, str]
else:
    _EmailField = models.EmailField


class AccountEmailField(_EmailField):
    """Apply the same syntax check during User model and admin form validation."""

    default_validators = [InternationalizedEmailValidator()]

    def formfield(
        self,
        form_class: type[forms.Field] | None = None,
        choices_form_class: type[forms.ChoiceField] | None = None,
        **kwargs: Any,
    ) -> forms.Field | None:
        if form_class is None:
            form_class = IDNAFormEmailField
        return super().formfield(
            form_class=form_class,
            choices_form_class=choices_form_class,
            **kwargs,
        )
