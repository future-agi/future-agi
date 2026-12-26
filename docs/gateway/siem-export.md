# SIEM export

> **Status:** SIEM destinations can be managed through the API, and exports of
> MCP tool calls are queued while `AGENTCC_SIEM_EXPORT_ENABLED` is on. **Nothing
> sends them by itself yet:** an operator has to run
> `python manage.py agentcc_siem_deliver` regularly, as a one-off process with
> `SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator NO_STARTUP_DB_MUTATIONS=false`
> in its environment. An ordinary backend process refuses the command.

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
on self-hosted deployments when Off).

Setting `AGENTCC_SIEM_EXPORT_ENABLED=true` queues exports for the saved
destinations (`agentcc.services.siem_delivery`) but does not send them. The
command `agentcc_siem_deliver` sends what is due, and no schedule runs it.

Organization Owners and Admins manage destinations. Members and Viewers can read
them; the API gives them a destination's URL without its path.

A saved HEC token or OTLP/HTTP auth header value is only sent to the URL it was
saved for. To change the URL of such a destination, send the token or value
again in the same request; a URL on its own is refused with 400
`secret_required`. A webhook keeps its signing secret when its URL changes.
