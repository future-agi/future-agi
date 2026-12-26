# SIEM export

> **Status on `dev`:** MCP tool calls can be exported to an organization's own
> HTTPS webhook, OTLP/HTTP collector or Splunk HEC endpoint, once the operator
> switches the export on and runs the delivery command (see below).

## What is available today

- **Gateway audit logs:** The gateway emits structured JSON-line audit events
  (request, budget, and guardrail) to stdout so your log collector can forward
  them to a SIEM.
- **Filtered MCP tool-call export:** Operators can download filtered MCP tool
  calls from the platform as CSV or NDJSON using the metadata-only
  `agentcc.siem.v1` schema (`futureagi/agentcc/services/mcp_tool_call_export.py`
  and `siem_payloads.py`), with organization privacy redaction
  (`siem_redactor.py`) and export auditing.

## Deployment switch and Console state

The platform defines one deployment switch, `AGENTCC_SIEM_EXPORT_ENABLED`
(`futureagi/agentcc/services/siem_settings.py`), which is **off** by default. A
missing, empty, or malformed value is off, and an organization config push
cannot turn it on.

In the Console, Settings > General includes a **SIEM export** card that reads
`mcp-status` `features.siem_export` and displays **Checking...**, **On**,
**Off**, or **Could not be checked** (naming `AGENTCC_SIEM_EXPORT_ENABLED=true`
on self-hosted deployments when Off, and the delivery command when On). The
**SIEM export** button under Connectors & MCP > Analytics & tool calls is always
there. With the switch off, its drawer says so and points to the card. With the
switch on, it names the delivery command while a delivery is pending.

With the switch on, each new MCP tool call is queued for the enabled
destinations of its organization. No schedule sends the queue: setting
`AGENTCC_SIEM_EXPORT_ENABLED=true` alone delivers nothing until the operator
runs `python manage.py agentcc_siem_deliver` regularly. It writes the state of
each delivery, so it needs the operator settings. With Docker Compose (`app` is
`backend` on Distributed):

```bash
docker compose exec -T -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator \
  -e NO_STARTUP_DB_MUTATIONS=false app python manage.py agentcc_siem_deliver
```
