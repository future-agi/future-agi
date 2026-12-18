import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";

// Browserless API boundary check for the MCP Inspector read-resource and
// get-prompt admin actions in AgentccGatewayViewSet (futureagi/agentcc/views/gateway.py).
// Uses actor.api.request (no raw Playwright request fixture).
const READ_PATH = "/agentcc/gateways/default/mcp-resources/read/";
const PROMPT_PATH = "/agentcc/gateways/default/mcp-prompts/get/";

test(
  "GW-E2E-054: MCP inspector resource read and prompt get endpoints enforce authentication and strict request validation",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-054",
      area: "gateway",
      userGoal:
        "MCP resource reads and prompt renders require an authenticated organization admin and reject blank or unknown-field payloads before reaching any upstream MCP server",
      steps: [
        "call POST /agentcc/gateways/default/mcp-resources/read/ and /mcp-prompts/get/ without credentials",
        "call both endpoints as the organization owner with blank uri and prompt name",
        "call both endpoints as the organization owner with undeclared request fields",
      ],
      backendChecks: [
        "unauthenticated calls are refused with HTTP 401 or 403",
        "blank uri and blank prompt name are refused with HTTP 400",
        "unknown payload fields are rejected with HTTP 400 by reject_unknown_fields=True",
      ],
    }),
  },
  async ({ actor }, testInfo) => {
    test.setTimeout(120_000);
    await testInfo.attach("org-scope", {
      contentType: "application/json",
      body: JSON.stringify({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
      }),
    });

    const noAuthHeaders = {
      Authorization: "",
      "X-Organization-Id": "",
      "X-Workspace-Id": "",
    };

    await test.step("refuse unauthenticated callers", async () => {
      const readReply = await actor.api.request("post", READ_PATH, {
        headers: noAuthHeaders,
        data: { uri: "file:///readme.md" },
      });
      expect([401, 403]).toContain(readReply.status);

      const promptReply = await actor.api.request("post", PROMPT_PATH, {
        headers: noAuthHeaders,
        data: { name: "greet", arguments: {} },
      });
      expect([401, 403]).toContain(promptReply.status);
    });

    await test.step("refuse blank uri and blank prompt name", async () => {
      const readReply = await actor.api.request("post", READ_PATH, {
        data: { uri: "   " },
      });
      expect(readReply.status).toBe(400);

      const promptReply = await actor.api.request("post", PROMPT_PATH, {
        data: { name: "   ", arguments: {} },
      });
      expect(promptReply.status).toBe(400);
    });

    await test.step("reject unknown fields on both payloads", async () => {
      const readReply = await actor.api.request("post", READ_PATH, {
        data: { uri: "file:///readme.md", unexpected_field: true },
      });
      expect(readReply.status).toBe(400);

      const promptReply = await actor.api.request("post", PROMPT_PATH, {
        data: { name: "greet", arguments: {}, unexpected_field: true },
      });
      expect(promptReply.status).toBe(400);
    });
  },
);
