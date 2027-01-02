"""Shared HTTP, Harness, and A2A serializer primitives for Experiments V2."""

from rest_framework import serializers

from model_hub.services.http_experiment_source import (
    REDACTED_CREDENTIAL,
    VARIABLE,
    holds_literal_credential,
    path_tokens,
)
from tfc.utils.serializer_fields import JsonValueField


class _HttpStrictSerializer(serializers.Serializer):
    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = set(data) - set(self.fields)
            if unknown:
                raise serializers.ValidationError(
                    dict.fromkeys(sorted(unknown), "Unknown HTTP source field.")
                )
        return super().to_internal_value(data)


class HttpExperimentHeaderSerializer(_HttpStrictSerializer):
    name = serializers.RegexField(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$", max_length=255)
    value = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=False, max_length=16384
    )
    secret = serializers.CharField(required=False, allow_blank=True, max_length=255)
    secret_ref = serializers.CharField(required=False, allow_blank=True, max_length=255)
    scheme = serializers.ChoiceField(
        choices=["bearer"],
        required=False,
        help_text="bearer sends the secret's value as 'Bearer <value>'. Needs a secret reference.",
    )

    def validate(self, data):
        refs = [data[key] for key in ("secret", "secret_ref") if data.get(key)]
        if refs and data.get("value") == REDACTED_CREDENTIAL:
            # The secret picked for this header replaces its hidden value.
            data.pop("value")
        if len(set(refs)) > 1 or (refs and data.get("value")):
            raise serializers.ValidationError(
                "Choose one header value or secret reference."
            )
        if data.get("scheme") and not refs:
            raise serializers.ValidationError(
                "A bearer header takes its token from a workspace secret. Pick the secret."
            )
        if any(char in data.get("value", "") for char in ("\r", "\n", "\0")):
            raise serializers.ValidationError(
                "Header values cannot contain control characters."
            )
        if data["name"].lower() in {
            "host",
            "content-length",
            "transfer-encoding",
            "connection",
            "proxy-authorization",
            "proxy-connection",
            "accept-encoding",
        }:
            raise serializers.ValidationError(
                "This header is managed by the HTTP transport."
            )
        if holds_literal_credential({"http": {"headers": [data]}}):
            raise serializers.ValidationError(
                "This header carries a credential. Pick a workspace secret for it."
            )
        return data


class HttpExperimentSettingsSerializer(_HttpStrictSerializer):
    # Required unless protocol is "voice" (a voice agent has no URL).
    url = serializers.CharField(max_length=4096, required=False)
    method = serializers.ChoiceField(
        choices=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        default="POST",
    )
    headers = HttpExperimentHeaderSerializer(  # type: ignore[call-arg]
        many=True, required=False, default=list, max_length=64
    )
    body_template = serializers.CharField(
        required=False,
        default="",
        allow_blank=True,
        trim_whitespace=False,
        max_length=2 * 1024 * 1024,
    )
    output_path = serializers.CharField(
        required=False, default="$.reply", allow_blank=True
    )
    streaming = serializers.BooleanField(required=False, default=False)
    audio = serializers.ChoiceField(choices=["text"], required=False, default="text")
    timeout_seconds = serializers.IntegerField(
        required=False, min_value=1, max_value=30
    )
    # Absent on plain HTTP sources (no default), so their stored settings and
    # readback do not change. "a2a": an A2A agent saved from its agent card.
    # "mcp_tool": an MCP Streamable HTTP server tool (tools/call).
    protocol = serializers.ChoiceField(
        choices=["a2a", "voice", "mcp_tool"],
        required=False,
        help_text=(
            "a2a: each row sends one A2A JSON-RPC message/send; the reply's text is the output. "
            "mcp_tool: each row sends one MCP JSON-RPC tools/call; the tool result is the output. "
            "voice: each row starts one simulated call to the voice agent; the transcript is the output."
        ),
    )
    mcp_tool = serializers.DictField(
        child=JsonValueField(),
        required=False,
        help_text="mcp_tool only: tool name and argument bindings for MCP tools/call.",
    )
    agent_definition_id = serializers.UUIDField(
        required=False,
        help_text="voice only: the voice agent definition each row's call goes to.",
    )
    scenario_id = serializers.UUIDField(
        required=False,
        help_text="voice only: the scenario the simulated caller follows.",
    )

    def validate(self, data):
        if data.get("protocol") == "voice":
            if "mcp_tool" in data:
                raise serializers.ValidationError(
                    {"mcp_tool": "Only an MCP tool source takes this setting."}
                )
            if "agent_definition_id" not in data:
                raise serializers.ValidationError(
                    {"agent_definition_id": "Pick the voice agent to call."}
                )
            if data.get("url"):
                raise serializers.ValidationError(
                    {
                        "url": "A voice agent is called through its agent definition, not a URL."
                    }
                )
            # Stored as JSON on the source: keep the ids as text.
            return {
                **data,
                **{
                    name: str(data[name])
                    for name in ("agent_definition_id", "scenario_id")
                    if name in data
                },
            }
        for name in ("agent_definition_id", "scenario_id"):
            if name in data:
                raise serializers.ValidationError(
                    {name: "Only a voice agent takes this setting."}
                )
        if data.get("protocol") != "mcp_tool" and "mcp_tool" in data:
            raise serializers.ValidationError(
                {"mcp_tool": "Only an MCP tool source takes this setting."}
            )
        if not data.get("url"):
            raise serializers.ValidationError({"url": "This field is required."})
        if data.get("protocol") == "a2a" and data.get("method", "POST") != "POST":
            raise serializers.ValidationError(
                {"method": "A2A agents take POST requests."}
            )
        if data.get("protocol") == "mcp_tool":
            if data.get("method", "POST") != "POST":
                raise serializers.ValidationError(
                    {"method": "MCP tool servers take POST requests."}
                )
            mcp = data.get("mcp_tool")
            if (
                not isinstance(mcp, dict)
                or not isinstance(mcp.get("tool"), str)
                or not mcp["tool"].strip()
                or not isinstance(mcp.get("arguments"), dict)
            ):
                raise serializers.ValidationError(
                    {"mcp_tool": "Pick an MCP tool and valid argument bindings."}
                )
        return data

    def validate_url(self, value):
        from urllib.parse import urlsplit

        try:
            parsed = urlsplit(value)
            valid = (
                parsed.scheme in ("http", "https")
                and parsed.hostname
                and parsed.port != 0
                and parsed.username is None
                and parsed.password is None
                and not parsed.fragment
                and "{" not in parsed.netloc
                and "}" not in parsed.netloc
                and not any(
                    char.isspace() or ord(char) < 32
                    for char in VARIABLE.sub("value", value)
                )
            )
        except ValueError:
            valid = False
        if not valid:
            raise serializers.ValidationError(
                "Use a public HTTP(S) URL with a fixed host and no embedded credentials."
            )
        if holds_literal_credential({"http": {"url": value}}):
            raise serializers.ValidationError(
                "Remove the credential from the URL query. "
                "Send it in a header that uses a workspace secret.",
                code="credential_query",
            )
        return value

    def validate_output_path(self, value):

        if value:
            if not value.startswith("$"):
                raise serializers.ValidationError(
                    "Use an output path beginning with $."
                )
            try:
                path_tokens(value)
            except (ValueError, SyntaxError) as exc:
                raise serializers.ValidationError(str(exc)) from exc
        return value

    def validate_streaming(self, value):
        if value:
            raise serializers.ValidationError(
                "HTTP experiment runs currently require a non-streaming JSON response."
            )
        return value

    def validate_headers(self, value):
        names = [header["name"].lower() for header in value]
        if len(names) != len(set(names)):
            raise serializers.ValidationError("Header names must be unique.")
        return value


class HttpExperimentEntrySerializer(_HttpStrictSerializer):
    id = serializers.UUIDField(required=False, allow_null=True)
    name = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    target_type = serializers.ChoiceField(choices=["http"])
    http = HttpExperimentSettingsSerializer()
    variable_mapping = serializers.DictField(
        child=JsonValueField(), required=False, default=dict
    )

    def validate_variable_mapping(self, value):
        from uuid import UUID

        for name, binding in value.items():
            if not name.strip() or name != name.strip():
                raise serializers.ValidationError(
                    "Mapping names must be non-empty and trimmed."
                )
            if isinstance(binding, str) and binding:
                column, separator, path = binding.partition("::")
                try:
                    UUID(column)
                    if separator:
                        path_tokens(path)
                except (ValueError, SyntaxError) as exc:
                    raise serializers.ValidationError(
                        "Map to a column UUID with an optional key/index path."
                    ) from exc
            elif (
                isinstance(binding, dict)
                and binding.get("kind") == "empty"
                and set(binding) == {"kind"}
            ):
                continue
            elif (
                isinstance(binding, dict)
                and binding.get("kind") == "constant"
                and set(binding) <= {"kind", "value"}
                and isinstance(binding.get("value", ""), str)
            ):
                continue
            else:
                raise serializers.ValidationError(
                    "Use a column reference, a text constant, or an explicit empty value."
                )
        return value

    def validate(self, data):
        # The URL and headers are checked on their own; a constant needs both
        # the mapping and the URL that sends it.
        if data.get("http") and holds_literal_credential(data):
            raise serializers.ValidationError(
                {
                    "variable_mapping": (
                        "A text constant cannot fill a credential in the URL query. "
                        "Send it in a header that uses a workspace secret."
                    )
                }
            )
        return data


class HarnessLimitsSerializer(_HttpStrictSerializer):
    max_turns = serializers.IntegerField(required=False, min_value=1, max_value=10000)
    timeout_s = serializers.IntegerField(required=False, min_value=1, max_value=86400)
    max_cost_usd = serializers.FloatField(required=False, min_value=0, max_value=100000)


class HarnessConfigSerializer(_HttpStrictSerializer):
    """What the Agent harness card describes about the user's own harness.

    The harness runs outside Future AGI; this is the recipe it was given, kept
    with the experiment. Unknown keys are refused.
    """

    name = serializers.CharField(required=False, allow_blank=True, max_length=200)
    model = serializers.CharField(required=False, allow_blank=True, max_length=200)
    sandbox = serializers.DictField(
        child=JsonValueField(), required=False, allow_null=True
    )
    mcp_servers = serializers.ListField(
        child=serializers.DictField(child=JsonValueField()),
        required=False,
        max_length=64,
    )
    user_sim = serializers.DictField(
        child=JsonValueField(), required=False, allow_null=True
    )
    limits = HarnessLimitsSerializer(required=False)
    instructions = serializers.CharField(
        required=False, allow_blank=True, max_length=200000, trim_whitespace=False
    )
    secrets = serializers.ListField(
        child=serializers.DictField(child=JsonValueField()),
        required=False,
        max_length=64,
    )


class HarnessExperimentEntrySerializer(HttpExperimentEntrySerializer):
    """A harness variant: it runs elsewhere and uploads through an external run."""

    target_type = serializers.ChoiceField(choices=["harness"])
    harness_config = HarnessConfigSerializer()
    r4 = serializers.DictField(child=JsonValueField(), required=False)
    http = None  # type: ignore[assignment]


class HttpExperimentConfigOutputSerializer(HttpExperimentEntrySerializer):
    order = serializers.IntegerField(read_only=True)


def _is_jsonrpc_transport(value) -> bool:
    return (
        str(value or "")
        .strip()
        .replace("-", "")
        .replace("_", "")
        .replace(" ", "")
        .upper()
        == "JSONRPC"
    )


def _a2a_jsonrpc_target(card) -> tuple[str, str | None]:
    """Return ``(url, protocol_version)`` for a card's JSON-RPC endpoint.

    ``protocol_version`` is ``None`` for A2A 0.3 (``message/send``) and ``"1.0"``
    (or the declared ``1.x`` version) for A2A 1.0 (``SendMessage``).
    """
    if not isinstance(card, dict):
        raise serializers.ValidationError({"card": "Enter a valid A2A agent card."})
    top_url = card.get("url")
    if (
        _is_jsonrpc_transport(card.get("preferredTransport") or "JSONRPC")
        and isinstance(top_url, str)
        and top_url.strip()
    ):
        return top_url.strip(), None
    additional = card.get("additionalInterfaces")
    if isinstance(additional, list):
        for interface in additional:
            if not isinstance(interface, dict):
                continue
            url = interface.get("url")
            if (
                _is_jsonrpc_transport(
                    interface.get("protocolBinding") or interface.get("transport")
                )
                and isinstance(url, str)
                and url.strip()
            ):
                return url.strip(), None
    supported = card.get("supportedInterfaces")
    if isinstance(supported, list):
        for interface in supported:
            if not isinstance(interface, dict):
                continue
            url = interface.get("url")
            if (
                _is_jsonrpc_transport(
                    interface.get("protocolBinding") or interface.get("transport")
                )
                and isinstance(url, str)
                and url.strip()
            ):
                version = str(
                    interface.get("protocolVersion")
                    or card.get("protocolVersion")
                    or ""
                ).strip()
                protocol_version = (
                    (version or "1.0")
                    if (not version or version.startswith("1."))
                    else None
                )
                return url.strip(), protocol_version
    raise serializers.ValidationError(
        {
            "card": (
                "This agent card names no JSON-RPC URL. Future AGI sends A2A message/send over JSON-RPC: "
                "use an agent that offers it."
            )
        }
    )


def _a2a_jsonrpc_url(card):
    """The card's JSON-RPC URL: `url` when its preferred transport is JSON-RPC
    (A2A 0.3 default), else a JSONRPC entry of additionalInterfaces or A2A 1.0
    supportedInterfaces."""
    url, _ = _a2a_jsonrpc_target(card)
    return url


def _a2a_auth_headers(auth, *, target_label="A2A agents"):
    """Header settings for endpoint/A2A/MCP auth. Secret names only."""
    if not auth:
        return []
    if not isinstance(auth, dict):
        raise serializers.ValidationError("Choose an auth from the list.")
    kind, secret, header = (
        auth.get("kind"),
        str(auth.get("secret") or "").strip(),
        auth.get("header"),
    )
    if not kind:
        # The older {name, secret} pair: Authorization reads as Bearer, any other header as an API key.
        name = str(auth.get("name") or "").strip()
        if not secret:
            return []
        kind, header = (
            ("bearer", None)
            if not name or name.lower() == "authorization"
            else ("api_key", name)
        )
    if kind == "none":
        return []
    if kind in ("basic", "oauth2"):
        raise serializers.ValidationError(
            f"Basic and OAuth 2 sign-in for {target_label} aren't available in this release. "
            "Choose Bearer token, API key header or None."
        )
    if kind not in ("bearer", "api_key"):
        raise serializers.ValidationError("Choose an auth from the list.")
    if not secret:
        raise serializers.ValidationError("Pick the workspace secret this auth sends.")
    if kind == "bearer":
        return [{"name": "Authorization", "secret_ref": secret, "scheme": "bearer"}]
    return [{"name": str(header or "").strip() or "X-Api-Key", "secret_ref": secret}]
