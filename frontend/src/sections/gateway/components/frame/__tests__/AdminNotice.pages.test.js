import { describe, expect, it } from "vitest";

import budgets from "../../../budgets/BudgetRBACSection.jsx?raw";
import connectors from "../../../connectors/IntegrationsSection.jsx?raw";
import customProperties from "../../../custom-properties/CustomPropertySection.jsx?raw";
import fallbacks from "../../../fallbacks/FallbacksSection.jsx?raw";
import guardrails from "../../../guardrails/GuardrailManagementSection.jsx?raw";
import keys from "../../../keys/KeyManagementSection.jsx?raw";
import mcp from "../../../mcp/MCPManagementSection.jsx?raw";
import alerts from "../../../monitoring/AlertsSection.jsx?raw";
import providers from "../../../providers/ProviderManagementSection.jsx?raw";
import settings from "../../../settings/GatewaySettingsSection.jsx?raw";
import webhooks from "../../../webhooks/WebhookManagementSection.jsx?raw";
import autoRouting from "../../../models/auto/AutoRoutingPage.jsx?raw";
import logs from "../../../logs/RequestExplorerSection.jsx?raw";
import sessions from "../../../sessions/SessionExplorerSection.jsx?raw";
import runs from "../../../runs/RunsSection.jsx?raw";
import analytics from "../../../analytics/AnalyticsDashboardSection.jsx?raw";
import monitoring from "../../../monitoring/MonitoringSection.jsx?raw";

const frames = (source) => source.match(/<GatewayPageFrame\b[^>]*?>/gs) || [];

// Every gateway config page, whose writes are Owner or Admin only, asks its
// frame for the reason line on each of its frames; a read-only page or one a
// Member writes to does not. API keys is one of the latter: a Member creates
// and revokes their own personal keys there.
describe("Pages that show the Owner or Admin reason line", () => {
  it.each([
    ["Budgets", budgets],
    ["Connectors", connectors],
    ["Custom properties", customProperties],
    ["Fallbacks", fallbacks],
    ["Guardrails", guardrails],
    ["MCP tools", mcp],
    ["Alerts", alerts],
    ["Providers", providers],
    ["Gateway settings", settings],
    ["Webhooks", webhooks],
    ["Auto routing", autoRouting],
  ])("%s asks for it on every frame", (_page, source) => {
    const found = frames(source);
    expect(found.length).toBeGreaterThan(0);
    found.forEach((frame) => expect(frame).toMatch(/\badminNotice\b/));
  });

  it.each([
    ["API keys", keys],
    ["Logs", logs],
    ["Sessions", sessions],
    ["Runs", runs],
    ["Analytics", analytics],
    ["Monitoring", monitoring],
  ])("%s does not", (_page, source) => {
    expect(source).not.toMatch(/\badminNotice\b/);
  });
});
