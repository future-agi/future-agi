# SIEM export

> **Status:** MCP tool calls can be exported to an organization's own HTTPS
> webhook, OTLP/HTTP collector or Splunk HEC endpoint, once the operator switches
> the export on and runs the delivery command (see below). **Nothing sends them by
> itself yet.**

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
each delivery, so it needs the operator settings; an ordinary backend process
refuses the command. With Docker Compose (`app` is `backend` on Distributed):

```bash
docker compose exec --user 10001 -T -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator \
  -e NO_STARTUP_DB_MUTATIONS=false app python manage.py agentcc_siem_deliver
```

Organization Owners and Admins manage destinations. Members and Viewers can read
them; the API gives them a destination's URL without its path.

A saved HEC token or OTLP/HTTP auth header value is only sent to the URL it was
saved for. To change the URL of such a destination, send the token or value
again in the same request; a URL on its own is refused with 400
`secret_required`. A webhook keeps its signing secret when its URL changes.
