# AgentCC Gateway Credential & Error Redaction Scope

This document defines the redaction boundaries enforced across `agentcc-gateway` client error writers, shadow/mirror logs, and MCP telemetry records.

## Client Error Writers

Every HTTP error response returned by the gateway scrubs embedded URL credentials (userinfo passwords and sensitive query/fragment parameters such as `api_key`, `key`, `token`, `access_token`, `auth`, `secret`, `password`, `sig`, `x-goog-api-key`, `x-amz-signature`) before serialization:

- **OpenAI-compatible error envelope (`internal/models/errors.go`)**: `models.WriteError` and `models.WriteErrorFromError` redact `Message`, `Type`, `Code`, `Param`, and recursively redact `Metadata` (including JSON-encoded custom `MarshalJSON`/`TextMarshaler` values, which always serialize from the decoded/redacted JSON tree so stateful marshalers cannot bypass redaction).
- **Anthropic error envelope (`internal/anthropicfmt/errors.go`)**: `anthropicfmt.WriteError` redacts `message` via `models.RedactCredentials`.
- **Google GenAI error envelope (`internal/genaifmt/errors.go`)**: `genaifmt.WriteError` redacts `message` via `models.RedactCredentials`.
- **Admin rotation & batch JSON writers (`internal/server/admin_rotation.go`, `internal/server/server.go`)**: error strings written via `writeJSON` or inline JSON encoders pass through `models.RedactCredentials`.

## Background & Shadow Paths

- **Traffic mirroring (`internal/routing/mirror.go`)**: Provider errors from async shadow/mirror requests are redacted via `models.RedactCredentials` before both `slog.Debug` emission and `ShadowStore` capture (`ShadowResult.ShadowError`).

## MCP Tool Calls & Refused Arguments

- **Tool-call records (`internal/mcp/hook_meter.go`)**: Error text is scrubbed by `privacy.RedactCredentials` followed by the org/global `privacy.Redactor`.
- **Refused call arguments (`internal/mcp/refused_arguments.go`)**: Calls refused before upstream dispatch never persist raw arguments; they store `{"withheld":"refused"}` (plus a keyed `hmac_sha256` digest only under `content_mode=full` when a gateway digest key is wired).
