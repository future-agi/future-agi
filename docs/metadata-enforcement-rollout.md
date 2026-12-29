# Required request metadata

Deploy the gateway containing this change before deploying the platform backend.
The new admin key field (`metadata_enforcement`) and organization config field
(`metadata_schema`) are rejected by older gateways that disallow unknown fields.
Keep the new gateway in place while rolling back the platform; roll back the
platform before rolling back the gateway. This PR does not deploy either service.

Keys default to `off`. `log_only` records violations and allows the request;
`reject` returns `400 metadata_required` before inference, caching or billing.
Only organization-wide custom properties are enforced. Project-specific properties
are excluded because the gateway cannot reliably establish the request's project.

Enforcement covers inference submissions: chat, completions, responses, messages,
embeddings, image generation, audio, rerank, video creation, scheduled inference,
Gemini generation/embedding operations, decisions (`/v1/decisions` and
`/v1/systemone`), OCR, search, assistant run creation (both `/v1/threads/runs`
and `/v1/threads/{thread_id}/runs`), and realtime connections. File/vector-store
management, thread/run updates, cancellation, token counting, catalogs, MCP and
A2A are excluded.
Scheduled submissions validate `request.metadata`; the job's top-level `metadata`
is labeling, not inference evidence. A metadata rejection during scheduled replay
is permanent and is not retried.

IP access controls run before metadata validation. License-authorized platform
calls retain their existing separate authentication path: they have no API-key
principal or per-key enforcement policy. This setting governs API-key calls.

Missing synced organization schemas preserve availability, including in `reject`
mode, but add `metadata_error` to the request log and the
`x-agentcc-metadata-error` response header. A warning is emitted once per missing
organization schema. Operators can query request logs with `metadata_error=true`
to find these bypasses as well as validation warnings/rejections. An explicitly
synced empty schema is valid and is different from a missing schema.

The metadata validation endpoint and gateway use the same validation fixtures.
Whitespace-only required strings count as missing; enum errors say the property
must match an allowed value. Clients should use structured validation outcomes,
not depend on the exact English error text.
