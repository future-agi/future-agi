// What a settings card says before it knows anything: nothing. A failed reading
// used to look like an empty list, like zeros, or like a form without values,
// which could be saved over what is there.
import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { createAssertionMinter } from "../../shared/sessionAssertion";
import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { ID, detailView, realApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

/** `route` ends the path; `claims` are what a card must not say unread. */
const CARDS = [
  {
    name: "usage",
    section: "activity",
    card: "settings-usage-metrics",
    route: "/usage",
    answer: { runs: { total: 42, succeeded: 40, failed: 2 } },
    shows: "Runs: 42",
    claims: /Runs:|Succeeded:|Failed:/,
    missing: "Usage summaries are not enabled on this server.",
  },
  {
    name: "activity",
    section: "activity",
    card: "settings-activity-events",
    route: "/events",
    answer: { events: [{ id: "e1", action: "deployment.created" }] },
    shows: "deployment.created",
    claims: /No audit events/,
    missing: "This server keeps no activity log.",
  },
  {
    name: "autoscaling",
    section: "resources",
    card: "settings-scaling-events",
    route: "/scaling-events",
    answer: { events: [{ at: "now", kind: "start", outcome: "applied" }] },
    shows: "applied",
    claims: /No autoscaling events/,
    missing: "Autoscaling history is unavailable",
  },
  {
    name: "volumes",
    section: "resources",
    card: "settings-volumes",
    route: "/volumes",
    answer: { volumes: [] },
    shows: "No persistent volumes attached.",
    claims: /No persistent volumes/,
    missing: "Persistent volumes are not configured",
  },
  {
    name: "model spend limit",
    section: "resources",
    card: "settings-model-spend-limit",
    route: "/model-spend-limit",
    answer: { state: "ok", monthlyLimitMicros: 5_000_000 },
    shows: "Status: ok",
    form: "model-spend-limit-save",
    missing: "Model spend limits are not enabled",
  },
  {
    name: "domains",
    section: "domains",
    card: "settings-domains",
    route: "/domains",
    answer: { domains: [] },
    shows: "No custom domains attached.",
    claims: /No custom domains/,
    missing: "Custom domains are not enabled",
  },
  {
    name: "allowed origins",
    section: "domains",
    card: "settings-allowed-origins",
    route: "/allowed-origins",
    answer: { origins: ["https://app.example.com"] },
    shows: "https://app.example.com",
    form: "allowed-origins-save",
    missing: "Allowed origins configuration is not available",
  },
  {
    name: "network",
    section: "domains",
    card: "settings-network-restrictions",
    route: "/network-restrictions",
    answer: {
      networkRestrictions: {
        version: 3,
        inboundAllowlist: ["203.0.113.0/24"],
        outboundMode: "allowlist",
        outboundHosts: [],
      },
    },
    shows: "203.0.113.0/24",
    claims: /Unrestricted|Not configured/,
    form: "network-restrictions-save",
  },
  {
    name: "environment groups",
    section: "environment",
    card: "settings-env-groups",
    route: "/env-groups",
    answer: { groups: [] },
    shows: "No shared environment groups",
    claims: /No shared environment groups/,
    missing: "Shared environment groups are not enabled",
  },
  {
    name: "metrics push",
    section: "access",
    card: "settings-metrics-push",
    route: "/metrics/push",
    answer: { enabled: true, url: "https://metrics.example.com/write" },
    shows: "Enabled",
    form: "metrics-push-save",
    missing: "Metrics push is not available",
  },
  {
    name: "GitHub source",
    section: "general",
    card: "settings-general-github",
    route: "/source/github",
    answer: { connected: true, repo: "acme/agent", branch: "main" },
    shows: "Update GitHub source",
    claims: /Connect GitHub source/,
    form: "github-connect-btn",
    missing: "GitHub auto-deploy is not configured",
  },
];
const FAILS = {
  "there is no connection": "no sign-in",
  "the server answers 503 alone": [503, {}],
  "the gateway restarts": [503, { error: { code: "omega_gateway_draining" } }],
  "sign-in checks are down": [
    503,
    { error: { code: "verification_unavailable" } },
  ],
};
const UNKNOWN = [404, { error: { code: "not_found", message: "Not found." } }];

async function open(card, how) {
  const state = { how };
  const { api } = realApi(
    async (path) => {
      // A server that fails, fails for everything.
      if (Array.isArray(state.how)) return state.how;
      const isThis = path.split("?")[0].endsWith(card.route);
      return isThis ? [200, card.answer] : UNKNOWN;
    },
    {
      mintAssertion: createAssertionMinter({
        post: async () => {
          if (state.how === "no sign-in") throw new Error("Network Error");
          return {
            data: {
              tokenType: "Bearer",
              accessToken: "omega_delegate_test",
              expiresIn: 45,
            },
          };
        },
      }),
    },
  );
  renderDeployments(
    <DeploymentEnvSecretsPane
      deployment={detailView({
        url: "https://agent.example.com",
        liveRevision: 1,
      })}
    />,
    {
      api,
      route: `/dashboard/deployments/${ID}/settings?section=${card.section}`,
    },
  );
  return { state, box: await screen.findByTestId(card.card) };
}
/** What is written in a card, its fields included. */
const wordsOf = (box) =>
  [
    box.textContent,
    ...[...box.querySelectorAll("input, textarea")].map(({ value }) => value),
  ].join(" ");

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

describe.each(CARDS)("The card about $name", (card) => {
  it.each(Object.entries(FAILS))(
    "gives the reason and claims nothing when %s, and can be read again",
    async (_, how) => {
      const { state, box } = await open(card, how);
      const refresh = await within(box).findByRole(
        "button",
        { name: "Refresh" },
        { timeout: 5000 },
      );
      expect(within(box).getByRole("alert")).toBeVisible();
      if (card.claims) expect(wordsOf(box)).not.toMatch(card.claims);
      if (card.missing) expect(wordsOf(box)).not.toContain(card.missing);
      if (card.form) expect(within(box).queryByTestId(card.form)).toBeNull();

      state.how = null;
      await userEvent.click(refresh);
      await waitFor(() => expect(wordsOf(box)).toContain(card.shows));
      expect(within(box).queryByRole("alert")).toBeNull();
    },
    15_000,
  );

  if (card.missing)
    it("says that the server does not have it when the server says so", async () => {
      const { box } = await open(card, UNKNOWN);
      await waitFor(() => expect(wordsOf(box)).toContain(card.missing));
    });
});

it("does not leave the numbers of another window standing", async () => {
  const [usage] = CARDS;
  const { state, box } = await open(usage, null);
  await waitFor(() => expect(box).toHaveTextContent("Runs: 42"));
  state.how = [503, {}];
  await userEvent.click(within(box).getByRole("combobox", { name: "Window" }));
  await userEvent.click(screen.getByRole("option", { name: "Last 7 days" }));
  expect(await screen.findByTestId("usage-error")).toBeInTheDocument();
  expect(box).not.toHaveTextContent(usage.claims);
});
