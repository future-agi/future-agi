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
  recent_calls: number;
  recent_failures: number;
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
        "add four providers in an organization of its own",
        "deliver eleven requests for each on the logs webhook: none, five and eight of them failed; for the fourth all failed and a fallback to another provider answered",
        "open Providers",
      ],
      backendChecks: [
        "the providers read answers healthy, degraded and unhealthy, the last one also for the provider that a fallback replaced",
        "each has its eleven requests, its own error rate and its failures of the last five minutes",
      ],
      browserChecks: [
        "the rows read Healthy, Degraded, Unhealthy and Unhealthy",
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
      { name: `e2e-replaced-${suffix}`, failed: 11, status: "unhealthy", label: "Unhealthy", rate: 100, answeredBy: `e2e-spare-${suffix}` },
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
          logs: cases.flatMap(({ name, failed, answeredBy }) =>
            Array.from({ length: 11 }, (_, index) => ({
              request_id: `${name}-${index}`,
              auth_key_id: key.result.gateway_key_id,
              model: "e2e-model",
              provider: answeredBy ?? name,
              status_code: index < failed && !answeredBy ? 502 : 200,
              is_error: index < failed && !answeredBy,
              ...(answeredBy && {
                fallback_used: true,
                attempts: [
                  { provider: name, kind: "primary", outcome: "error", error_class: "network", status_code: 502 },
                  { provider: answeredBy, kind: "model_fallback", outcome: "success", status_code: 200 },
                ].map((attempt, tried) => ({
                  attempt_id: `${name}-${index}.${tried + 1}`,
                  index: tried + 1,
                  model: "e2e-model",
                  latency_ms: 60,
                  ...attempt,
                })),
              }),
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
          return [
            row?.request_count,
            row?.error_rate,
            row?.status,
            row?.recent_calls,
            row?.recent_failures,
          ];
        });
      }, POLL.ASYNC_JOB)
      .toEqual(
        cases.map(({ rate, status, failed }) => [11, rate, status, 11, failed]),
      );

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
