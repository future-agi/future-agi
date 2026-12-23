import { newBackendRequest } from "../../lib/backend-request";
import { test, expect } from "../../lib/fresh-actor";
import { POLL } from "../../lib/state-probe";
import { E2E } from "../../lib/env";
import { flowAnnotation } from "../../lib/flow-meta";

// agentcc/urls.py: the provider credentials, the gateway's provider list and the
// webhook the gateway delivers its request logs to.
const CREDENTIALS = "/agentcc/provider-credentials/";
const PROVIDERS = "/agentcc/gateways/default/providers/";
const LOGS_WEBHOOK = "/agentcc/webhook/logs/";
const WEBHOOK_SECRET =
  process.env.AGENTCC_WEBHOOK_SECRET || "e2e-agentcc-webhook-secret";
const UI_READY = 60_000;

interface ProviderStatus {
  name: string;
  status: string;
  request_count: number;
  error_rate: number;
}

test(
  "GW-E2E-087: a provider that fails many of the organization's requests does not read Healthy",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "GW-E2E-087",
      area: "gateway",
      userGoal:
        "A platform engineer sees on Providers which provider fails the organization's requests",
      steps: [
        "add three providers in an organization of its own",
        "deliver eleven requests for each on the logs webhook: none, five and eight of them failed",
        "open Providers",
      ],
      backendChecks: [
        "the providers read answers healthy, degraded and unhealthy for the three",
        "each has its eleven requests and its own error rate",
      ],
      browserChecks: [
        "the three rows read Healthy, Degraded and Unhealthy",
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(300_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const cases = [
      { name: `e2e-steady-${suffix}`, failed: 0, status: "healthy", label: "Healthy", rate: 0 },
      { name: `e2e-shaky-${suffix}`, failed: 5, status: "degraded", label: "Degraded", rate: 45.45 },
      { name: `e2e-broken-${suffix}`, failed: 8, status: "unhealthy", label: "Unhealthy", rate: 72.73 },
    ];
    for (const { name } of cases) {
      // A name that never resolves: nothing leaves the stack.
      await actor.api.post(CREDENTIALS, {
        provider_name: name,
        credentials: { api_key: `e2e-key-${suffix}` },
        base_url: `https://${name}.invalid`,
        api_format: "openai",
        models_list: ["e2e-model"],
      });
    }
    const key = await actor.api.post<{ result: { gateway_key_id: string } }>(
      "/agentcc/api-keys/",
      { name: `e2e-status-${suffix}` },
    );

    const req = await newBackendRequest();
    try {
      const res = await req.post(`${E2E.apiUrl}${LOGS_WEBHOOK}`, {
        headers: { "X-Webhook-Secret": WEBHOOK_SECRET },
        data: {
          logs: cases.flatMap(({ name, failed }) =>
            Array.from({ length: 11 }, (_, index) => ({
              request_id: `${name}-${index}`,
              auth_key_id: key.result.gateway_key_id,
              model: "e2e-model",
              provider: name,
              status_code: index < failed ? 502 : 200,
              is_error: index < failed,
              latency_ms: 120,
              total_tokens: 42,
              cost: "0.000420",
              timestamp: new Date(Date.now() - index * 1000).toISOString(),
              metadata: { org_id: actor.organizationId },
            })),
          ),
        },
      });
      expect(res.status(), await res.text()).toBe(200);
    } finally {
      await req.dispose();
    }

    await expect
      .poll(async () => {
        const { result } = await actor.api.get<{
          result: { providers: ProviderStatus[] };
        }>(PROVIDERS);
        return cases.map(({ name }) => {
          const row = result.providers.find((p) => p.name === name);
          return [row?.request_count, row?.error_rate, row?.status];
        });
      }, POLL.ASYNC_JOB)
      .toEqual(cases.map(({ rate, status }) => [11, rate, status]));

    await page.goto("/dashboard/gateway/providers", {
      waitUntil: "domcontentloaded",
    });
    for (const { name, label } of cases) {
      await expect(
        page
          .getByRole("row")
          .filter({ hasText: name })
          .getByText(label, { exact: true }),
      ).toBeVisible({ timeout: UI_READY });
    }
  },
);
