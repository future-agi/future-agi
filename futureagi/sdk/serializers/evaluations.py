import ast

from django.db.models import Q
from rest_framework import serializers

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.code_eval_inputs import code_eval_entry
from model_hub.utils.eval_template_visibility import visible_eval_template_q
from model_hub.utils.function_eval_params import normalize_eval_runtime_config


def _code_eval_parameters(code: str) -> tuple[list[str], bool]:
    """Return ``(parameter_names, accepts_any)`` for a custom code eval body.

    Returns ``([], True)`` when the entry function accepts ``**kwargs`` or
    cannot be statically parsed, so valid SDK inputs are never wrongly refused.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return [], True

    entry = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            if node.name == "evaluate":
                entry = node
                break
            if entry is None:
                entry = node
    if entry is None:
        return [], True
    if entry.args.kwarg is not None:
        return [], True

    params = [
        arg.arg
        for arg in (*entry.args.posonlyargs, *entry.args.args, *entry.args.kwonlyargs)
    ]
    return params, False


def _composite_accepted_keys(
    eval_template: EvalTemplate,
) -> tuple[bool, list[str], list[str], bool]:
    """Union of accepted input keys across active children of a composite eval.

    Returns ``(has_children, accepted, named, accepts_any)``. When any active
    user-owned ``CustomCodeEval`` child accepts ``**kwargs`` or cannot be
    parsed statically, ``accepts_any`` is True so callers can pass any keys.
    """
    from model_hub.models.evals_metric import CompositeEvalChild

    links = list(
        CompositeEvalChild.objects.filter(parent_id=eval_template.id, deleted=False)
        .select_related("child")
        .order_by("order")
    )
    if not links:
        return False, [], [], False

    accepted: list[str] = []
    named: list[str] = []
    for link in links:
        child = link.child
        child_config = child.config or {}
        child_declared = list(child_config.get("required_keys") or [])
        child_optional = list(child_config.get("optional_keys") or [])
        child_keys = [*child_declared, *child_optional]
        child_named = [
            key for key in child_keys if isinstance(key, str) and key.strip()
        ]
        child_code = child_config.get("code")
        if (
            child_config.get("eval_type_id") == "CustomCodeEval"
            and child.owner == OwnerChoices.USER.value
            and isinstance(child_code, str)
            and child_code.strip()
        ):
            try:
                from evaluations.utils.code_eval_entry import code_eval_entry

                child_entry = code_eval_entry(child_code)
            except ImportError:
                child_entry = None
            if child_entry is not None:
                code_params = list(child_entry.parameters)
                accepts_any = False
            else:
                code_params, accepts_any = _code_eval_parameters(child_code)
            if accepts_any:
                return True, [], [], True
            child_keys = [*code_params, *child_keys]
            child_named = [*code_params, *child_named]
        accepted.extend(child_keys)
        named.extend(child_named)

    return (
        True,
        list(dict.fromkeys(accepted)),
        list(dict.fromkeys(named)),
        False,
    )


def unexpected_input_keys_message(eval_template, inputs, *, empty_inputs_allowed=True):
    """Why ``inputs`` holds keys ``eval_template`` does not take, or None.

    A template takes the keys its required_keys declare. A user's code eval
    with code also takes the parameters of its code's entry function, as the
    app's variable-mapping form offers them next to the declared keys
    (frontend/src/utils/codeEvalParams.js), or any key when that function
    takes **kwargs or cannot be read. Other templates, the built-in code evals
    included, take only the keys they declare.
    ``empty_inputs_allowed`` is False on a route that needs at least one input.
    """
    config = eval_template.config or {}
    declared = list(config.get("required_keys") or [])
    # "{{ }}" in instructions declares a blank key: still accepted, never named.
    declared_names = [key for key in declared if isinstance(key, str) and key.strip()]
    accepted = declared
    named = declared_names
    is_code_eval = config.get("eval_type_id") == "CustomCodeEval"
    code = config.get("code")
    entry = None
    if (
        is_code_eval
        and eval_template.owner == OwnerChoices.USER.value
        and isinstance(code, str)
        and code.strip()
    ):
        entry = code_eval_entry(code)
        if entry is None:
            return None
        accepted = list(dict.fromkeys([*entry.parameters, *declared]))
        named = list(dict.fromkeys([*entry.parameters, *declared_names]))

    unexpected = sorted(set(inputs) - set(accepted))
    if not unexpected:
        return None
    provided = f"Unexpected keys provided: {', '.join(unexpected)}."
    if entry is not None and declared_names:
        return (
            f"{provided} Code eval '{eval_template.name}' accepts the "
            f"parameters of its {entry.name}() function and the keys it "
            f"declares: {', '.join(named)}. Send inputs with these keys, or "
            f"add **kwargs to {entry.name}() to accept any key."
        )
    if entry is not None and named:
        return (
            f"{provided} Code eval '{eval_template.name}' reads only the "
            f"parameters of its {entry.name}() function: {', '.join(named)}. "
            f"Send inputs with these keys, or add **kwargs to {entry.name}() to "
            "accept any key."
        )
    if entry is not None:
        return (
            f"{provided} Code eval '{eval_template.name}' reads no inputs: its "
            f"{entry.name}() function takes no parameters. Add the keys you send "
            f"as parameters of {entry.name}(), or add **kwargs to accept any key."
        )
    if named:
        return f"{provided} Accepted keys are: {', '.join(named)}"

    fixes = []
    if empty_inputs_allowed:
        fixes.append("send an empty inputs object")
    if eval_template.owner != OwnerChoices.SYSTEM.value:
        if is_code_eval:
            fixes.append("add code with an evaluate() function that takes these keys")
        else:
            fixes.append(
                "add the keys to the template as variables, for example "
                f"{{{{{unexpected[0]}}}}} in its instructions"
            )
    declares = (
        f"{provided} Evaluation template '{eval_template.name}' declares no input keys"
    )
    if not fixes:
        return (
            f"{declares}, and this endpoint needs at least one input, so the "
            "template cannot run here."
        )
    advice = ", or ".join(fixes)
    return f"{declares}. {advice[0].upper()}{advice[1:]}."


class ConfigureEvaluationsSerializer(serializers.Serializer):
    eval_templates = serializers.CharField()
    inputs = serializers.DictField()
    model_name = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    config = serializers.DictField(required=False, default={})

    def validate(self, data):
        eval_templates = data.get("eval_templates")
        model_name = data.get("model_name")
        inputs = data.get("inputs")

        # Get organization and workspace from context: the ones authentication
        # resolved. Both callers (StandaloneEvalView_v2 and
        # ConfigureEvaluationsView) authenticate only with APIKeyAuthentication,
        # which sets request.organization on every request it lets through
        # outside /accounts/. The legacy User.organization FK is not read: it
        # can name an organization the user does not work in.
        request = self.context.get("request")
        organization = getattr(request, "organization", None)
        if organization is None:
            raise serializers.ValidationError("No organization for this request.")
        workspace = getattr(request, "workspace", None)

        # A caller that already resolved the template (new-eval) passes it in
        # the context so both use the same row and organization scope.
        eval_template = self.context.get("eval_template")
        if eval_template is None:
            org_id = getattr(organization, "id", None)
            scope_q = visible_eval_template_q(org_id, workspace)
            if workspace is None and org_id is not None:
                scope_q |= Q(organization_id=org_id, workspace__isnull=True)
            try:
                eval_template = EvalTemplate.no_workspace_objects.get(
                    scope_q,
                    name=eval_templates,
                    deleted=False,
                )
            except EvalTemplate.DoesNotExist:
                raise serializers.ValidationError(  # noqa: B904
                    f"Evaluation template with name :{eval_templates} not found."
                )
            except EvalTemplate.MultipleObjectsReturned:
                # Other callers (configure-evaluations) get a 400, not a 500.
                raise serializers.ValidationError(  # noqa: B904
                    f"More than one evaluation template matches name :{eval_templates}."
                )

        # The exact row validated here; callers use it, not a second lookup.
        self.eval_template = eval_template

        if eval_template.owner == OwnerChoices.SYSTEM.value:
            if "models" in eval_template.config:
                if not model_name:
                    raise serializers.ValidationError(
                        {"model_name": "Model is required for system evals"}
                    )

                valid_models = eval_template.config.get("models", [])
                if model_name not in valid_models:
                    raise serializers.ValidationError(
                        {
                            "model_name": f"Model name {model_name} is invalid please use one of the following models: {', '.join(valid_models)}"
                        }
                    )

        if not isinstance(inputs, dict):
            raise serializers.ValidationError(
                {"inputs": "Inputs must be a dictionary."}
            )

        if getattr(eval_template, "template_type", None) == "composite":
            has_children, accepted, named, accepts_any = _composite_accepted_keys(
                eval_template
            )
            if not has_children:
                raise serializers.ValidationError(
                    {"inputs": "Composite eval has no children."}
                )
            if not accepts_any:
                unexpected_keys = sorted(set(inputs.keys()) - set(accepted))
                if unexpected_keys:
                    provided = (
                        f"Unexpected keys provided: {', '.join(unexpected_keys)}."
                    )
                    if named:
                        msg = f"{provided} Accepted keys are: {', '.join(named)}"
                    else:
                        msg = (
                            f"{provided} Composite evaluation '{eval_template.name}' "
                            "declares no input keys."
                        )
                    raise serializers.ValidationError({"inputs": msg})
        else:
            required_keys = eval_template.config.get("required_keys", [])
            optional_keys = eval_template.config.get("optional_keys", [])
            compulsory_keys = set(required_keys) - set(optional_keys)
            is_user_custom_eval = bool(eval_template.config.get("custom_eval", False))

            unexpected_keys = unexpected_input_keys_message(eval_template, inputs)
            if unexpected_keys:
                raise serializers.ValidationError({"inputs": unexpected_keys})

            # System evals: every required key must be present in the SDK
            # payload. User-built custom evals get the partial-input rule —
            # missing keys flow through and the shared validator at execute
            # time decides whether to fail (all-empty) or run with a warning.
            if not is_user_custom_eval:
                missing_keys = [key for key in compulsory_keys if key not in inputs]
                if missing_keys:
                    raise serializers.ValidationError(
                        {"inputs": f"Missing required keys: {', '.join(missing_keys)}"}
                    )

        if inputs:
            input_values = list(inputs.values())

            def is_list_of_strings(val):
                return isinstance(val, list) and all(isinstance(s, str) for s in val)

            def is_list_of_list_of_strings(val):
                return isinstance(val, list) and all(
                    isinstance(s, list) and all(isinstance(x, str) for x in s)
                    for s in val
                )

            # Check if each individual value is valid
            for val in input_values:
                is_string = isinstance(val, str)
                is_list_of_strings_val = is_list_of_strings(val)
                is_list_of_list_of_strings_val = is_list_of_list_of_strings(val)

                if not (
                    is_string
                    or is_list_of_strings_val
                    or is_list_of_list_of_strings_val
                ):
                    raise serializers.ValidationError(
                        {
                            "inputs": "All input values must be either strings, lists of strings, or lists of lists of strings."
                        }
                    )

            # Check if all list values have the same length (only for lists of strings)
            list_of_strings_values = [v for v in input_values if is_list_of_strings(v)]
            if list_of_strings_values and len(list_of_strings_values) > 1:
                list_len = len(list_of_strings_values[0])

                if not all(len(v) == list_len for v in list_of_strings_values):
                    raise serializers.ValidationError(
                        {"inputs": "All input lists must have the same length."}
                    )

                if list_len > 3:
                    raise serializers.ValidationError(
                        {
                            "inputs": f"Input lists cannot have more than 3 items, but found length {list_len}."
                        }
                    )

        try:
            data["config"] = normalize_eval_runtime_config(
                eval_template.config, data.get("config", {})
            )
        except ValueError as e:
            raise serializers.ValidationError({"config": str(e)})  # noqa: B904

        from model_hub.services.knowledge_base_scope import (
            KnowledgeBaseUnavailable,
            validate_scoped_knowledge_bases,
        )

        eval_type_id = (eval_template.config or {}).get("eval_type_id")
        try:
            validate_scoped_knowledge_bases(
                data["config"],
                organization_id=organization,
                workspace_id=workspace,
                inputs=inputs,
                detect_uuid_inputs=eval_type_id == "DeterministicEvaluator",
                # The first input decides whether the call is a batch, as in
                # the new-eval view.
                batched_inputs=isinstance(next(iter(inputs.values()), None), list),
                require_workspace=True,
            )
        except KnowledgeBaseUnavailable as e:
            raise serializers.ValidationError({"config": str(e)}) from e

        return data
