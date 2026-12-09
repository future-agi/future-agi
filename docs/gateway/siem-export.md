# SIEM export

The gateway can send audit events to your SIEM (Splunk HEC and similar
receivers). Export is controlled by one deployment switch and is **off** by
default.

## Turn it on

Set `AGENTCC_SIEM_EXPORT_ENABLED=true` for the platform (Django) and restart
it. A missing, empty or malformed value is off. An organization config push
cannot turn it on.

While the switch is off you can still add and inspect destinations, but they
stay disabled and nothing is queued or sent. With it on, enable MCP and a
destination, then run `agentcc_siem_deliver` to send the exports that are due.

## See the state in the Console

Settings > General shows a **SIEM export** card that reads **Checking...**,
**On**, **Off** or **Could not be checked**. It reads `mcp-status`
`features.siem_export`, the same deployment flag the MCP Management page uses
alongside MCP enablement to show or hide its SIEM export action. On self-hosted
deployments when the card reads Off, it names the switch above.
