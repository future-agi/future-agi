# SIEM export

> **Status on `dev`:** Automated SIEM destination delivery (such as Splunk HEC
> delivery workers and destination management endpoints) is **not shipped in
> this branch yet**.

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
on self-hosted deployments when Off). The MCP Management page checks the same
flag alongside MCP enablement to show or hide its SIEM export action.

Because the backend SIEM destination API, delivery queue
(`agentcc.services.siem_delivery`), and delivery worker/command are not present
in this branch — and `mcp-status` does not yet advertise
`features.siem_export` — setting `AGENTCC_SIEM_EXPORT_ENABLED=true` alone does
not queue or deliver audit events to external SIEM receivers.
