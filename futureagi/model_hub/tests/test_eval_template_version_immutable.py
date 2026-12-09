"""EvalTemplateVersion is an immutable snapshot.

Content fields never change on a saved row (a content edit is a new version);
bookkeeping fields (default flag, soft delete, timestamps) still do.
"""

import pytest
from django.utils import timezone

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    ImmutableEvalVersionError,
)

CONTENT_CHANGES = {
    "prompt_messages": [{"role": "system", "content": "changed"}],
    "config_snapshot": {"output": "changed"},
    "criteria": "changed criteria",
    "model": "another-model",
    "output_type_normalized": "percentage",
    "pass_threshold": 0.9,
    "choice_scores": {"a": 1},
    "error_localizer_enabled": True,
    "eval_tags": ["changed"],
    "version_number": 99,
}


@pytest.fixture
def template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="immutable-eval",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        eval_tags=["llm"],
        criteria="Check {{response}}",
        model="turing_large",
        visible_ui=True,
    )


@pytest.fixture
def v1(template, user, organization, workspace):
    return EvalTemplateVersion.objects.create_version(
        eval_template=template,
        prompt_messages=[{"role": "system", "content": "original"}],
        config_snapshot={"output": "Pass/Fail"},
        criteria="original criteria",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
    )


def _fresh(version):
    return EvalTemplateVersion.all_objects.get(pk=version.pk)


@pytest.mark.unit
@pytest.mark.django_db
class TestSaveGuard:
    @pytest.mark.parametrize("field", sorted(CONTENT_CHANGES))
    def test_save_refuses_content_change(self, v1, field):
        before = getattr(_fresh(v1), field)
        setattr(v1, field, CONTENT_CHANGES[field])
        with pytest.raises(ImmutableEvalVersionError):
            v1.save()
        assert getattr(_fresh(v1), field) == before

    @pytest.mark.parametrize("field", sorted(CONTENT_CHANGES))
    def test_save_update_fields_refuses_content_change(self, v1, field):
        before = getattr(_fresh(v1), field)
        setattr(v1, field, CONTENT_CHANGES[field])
        with pytest.raises(ImmutableEvalVersionError):
            v1.save(update_fields=[field])
        assert getattr(_fresh(v1), field) == before

    def test_save_with_unchanged_content_is_allowed(self, v1):
        v1.save()
        assert _fresh(v1).criteria == "original criteria"

    def test_set_default_keeps_working(self, template, v1, user):
        v2 = EvalTemplateVersion.objects.create_version(
            eval_template=template, criteria="second", user=user
        )
        assert _fresh(v1).is_default is False
        EvalTemplateVersion.objects.filter(
            eval_template=template, is_default=True
        ).update(is_default=False)
        v1.is_default = True
        v1.save(update_fields=["is_default"])
        assert _fresh(v1).is_default is True
        assert _fresh(v2).is_default is False

    def test_soft_delete_keeps_working(self, v1):
        v1.delete()
        row = _fresh(v1)
        assert row.deleted is True
        assert row.criteria == "original criteria"

    def test_new_row_save_is_allowed(self, template):
        row = EvalTemplateVersion(
            eval_template=template, version_number=7, criteria="fresh"
        )
        row.save()
        assert _fresh(row).criteria == "fresh"


@pytest.mark.unit
@pytest.mark.django_db
class TestQuerysetGuard:
    @pytest.mark.parametrize("field", sorted(CONTENT_CHANGES))
    @pytest.mark.parametrize(
        "manager", ["objects", "all_objects", "no_workspace_objects", "_base_manager"]
    )
    def test_queryset_update_refuses_content_change(self, v1, field, manager):
        mgr = getattr(EvalTemplateVersion, manager)
        before = getattr(_fresh(v1), field)
        with pytest.raises(ImmutableEvalVersionError):
            mgr.filter(pk=v1.pk).update(**{field: CONTENT_CHANGES[field]})
        assert getattr(_fresh(v1), field) == before

    def test_queryset_update_bookkeeping_is_allowed(self, template, v1):
        EvalTemplateVersion.objects.filter(pk=v1.pk).update(is_default=False)
        assert _fresh(v1).is_default is False
        EvalTemplateVersion.all_objects.filter(pk=v1.pk).update(
            deleted=True, deleted_at=timezone.now(), updated_at=timezone.now()
        )
        assert _fresh(v1).deleted is True

    def test_bulk_update_refuses_content_change(self, v1):
        v1.criteria = "changed criteria"
        with pytest.raises(ImmutableEvalVersionError):
            EvalTemplateVersion.objects.bulk_update([v1], ["criteria"])
        assert _fresh(v1).criteria == "original criteria"

    def test_bulk_update_bookkeeping_is_allowed(self, v1):
        v1.is_default = False
        EvalTemplateVersion.objects.bulk_update([v1], ["is_default"])
        assert _fresh(v1).is_default is False

    def test_create_version_still_flips_previous_default(self, template, v1, user):
        v2 = EvalTemplateVersion.objects.create_version(
            eval_template=template, criteria="second", user=user
        )
        assert v2.version_number == 2
        assert _fresh(v1).is_default is False
        assert _fresh(v2).is_default is True
