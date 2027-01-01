"""Read-only decision catalog using execution's scoped credential resolver."""

from uuid import UUID

from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager

from model_hub.services.gateway_provider_keys import get_gateway_provider_summaries

from evaluations.decision_models import CONNECTION_LABELS, model_groups
from evaluations.types import DecisionModelGroup


def get_decision_catalog(
    *,
    organization_id: UUID | str | None,
    workspace_id: UUID | str | None,
    search: str = "",
) -> list[DecisionModelGroup]:
    if organization_id is None:
        return []
    manager = LiteLLMModelManager("")
    workspace_id = workspace_id or manager._resolve_default_workspace_id(
        organization_id
    )
    configured = set()
    # Keys saved in AI Gateway > Providers, which a run falls back to. Decision
    # calls only reach the provider's own address, so one saved with a custom
    # base URL does not count.
    gateway_summaries = get_gateway_provider_summaries(organization_id, workspace_id)
    gateway = {
        provider
        for provider, summary in gateway_summaries.items()
        if summary["plain_key"]
    }
    typesafe_custom_url = False
    # Four fixed connections, not one query per model. Only presence is exposed.
    for provider in CONNECTION_LABELS:
        entry = manager._find_api_key_entry(organization_id, workspace_id, provider)
        if entry is None and provider in gateway:
            configured.add(provider)
        elif (
            entry is not None
            and isinstance(entry.actual_key, str)
            and entry.actual_key.strip()
        ):
            configured.add(provider)
        elif provider == "typesafe" and (
            entry is not None
            or (
                provider in gateway_summaries
                and not gateway_summaries[provider]["plain_key"]
            )
        ):
            # A custom-base-URL TypeSafe key fails closed at runtime and never
            # falls back to Future AGI credits; mirror that in availability.
            typesafe_custom_url = True

    managed: frozenset[str] = frozenset()
    if "typesafe" not in configured and not typesafe_custom_url:
        try:
            from ee.jev.routing import managed_jev_models_for_org
        except ImportError:
            managed = frozenset()
        else:
            managed = managed_jev_models_for_org(organization_id, workspace_id)

    groups = model_groups(configured, managed_models=managed)
    search = search.strip().lower()
    if search:
        groups = [
            group
            for group in groups
            if search
            in " ".join(
                [
                    group["model_name"],
                    group["label"],
                    group["author"],
                    *(connection["label"] for connection in group["connections"]),
                ]
            ).lower()
        ]
    # Models the caller can run now come first. Otherwise keep the catalog's
    # curated order (established decision families before newer or niche
    # ones); sorted() is stable, so only readiness moves a group.
    return sorted(
        groups,
        key=lambda group: (
            not any(connection["is_available"] for connection in group["connections"])
        ),
    )
