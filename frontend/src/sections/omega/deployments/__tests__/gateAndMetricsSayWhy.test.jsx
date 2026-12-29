// Two settings that a server can refuse for good: the page says why, and
// offers what can be saved.
import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { ID, detailView, realApi, renderDeployments } from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

const POLICY = {
  mode: "warn",
  minSeverity: "HIGH",
  maxMirrorAgeS: 604_800,
  osNotCollected: "block",
  unknownSeverity: "warn",
};

/** Opens a section; `put` answers a change, `sent` are the bodies of all. */
async function open(section, deployment, put, get = {}) {
  const sent = [];
  const { api } = realApi(async (path, init) => {
    if (init.method === "PUT") {
      sent.push(JSON.parse(init.body));
      return put(sent.at(-1));
    }
    const name = Object.keys(get).find((end) => path.endsWith(end));
    return name ? [200, get[name]] : [404, { error: { code: "not_found" } }];
  });
  renderDeployments(
    <DeploymentEnvSecretsPane
      deployment={detailView({ liveRevision: 1, ...deployment })}
    />,
    { api, route: `/dashboard/deployments/${ID}/settings?section=${section}` },
  );
  return sent;
}
const choose = async (label, option) => {
  await userEvent.click(await screen.findByRole("combobox", { name: label }));
  await userEvent.click(await screen.findByRole("option", { name: option }));
};
const save = () => userEvent.click(screen.getByTestId("vuln-policy-save"));

/** A server without data about system packages. */
const withoutSystemData = (body) =>
  body.mode === "block" && (body.coverage ?? "npm+os") === "npm+os"
    ? [
        400,
        {
          error: {
            code: "os_mirror_not_configured",
            message:
              "os_mirror_not_configured: this control plane has no OS vulnerability mirror",
          },
        },
      ]
    : [200, detailView({ vulnerabilityPolicy: body })];

describe("The gate for vulnerable packages", () => {
  it("says why Block deploy was refused, and what can be saved", async () => {
    const sent = await open(
      "health",
      { vulnerabilityPolicy: { ...POLICY, coverage: "npm+os" } },
      withoutSystemData,
    );
    await choose("Gate mode", "Block deploy");
    await save();
    expect(await screen.findByTestId("supply-chain-error")).toHaveTextContent(
      "This server has no data about faults in system packages, so Block deploy cannot cover them. Choose npm packages only under Packages checked",
    );

    await choose("Packages checked", "npm packages only");
    await save();
    expect(
      await screen.findByText("Vulnerability gate policy saved."),
    ).toBeInTheDocument();
    expect(sent.at(-1)).toEqual({ ...POLICY, mode: "block", coverage: "npm" });
  });

  it("keeps what is checked when another field is changed", async () => {
    const sent = await open(
      "health",
      { vulnerabilityPolicy: { ...POLICY, mode: "block", coverage: "npm" } },
      withoutSystemData,
    );
    await choose("Gate mode", "Warn");
    await save();
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({ ...POLICY, coverage: "npm" });
  });

  it("sends an older server only the words it knows", async () => {
    const sent = await open(
      "health",
      { vulnerabilityPolicy: POLICY },
      withoutSystemData,
    );
    await choose("Minimum severity", "Low");
    await save();
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({ ...POLICY, minSeverity: "LOW" });
  });
});

describe("Sending metrics on a server that cannot", () => {
  const REFUSED = () => [
    503,
    {
      error: { code: "metrics_push_unavailable", message: "Needs the vault." },
    },
  ];
  const URL = "https://metrics.example.com/write";
  const press = async () => {
    const card = within(await screen.findByTestId("settings-metrics-push"));
    await userEvent.type(await card.findByTestId("metrics-push-token"), "t0k");
    await userEvent.click(card.getByTestId("metrics-push-save"));
    return card;
  };

  it("says that it is not available, in place of the form", async () => {
    await open("access", {}, REFUSED, {
      "/metrics/push": { enabled: false, url: URL },
    });
    const card = await press();
    expect(
      await card.findByText("Metrics push is not available on this server."),
    ).toBeInTheDocument();
    expect(card.queryByTestId("metrics-push-save")).toBeNull();
    expect(card.queryByText(/Try again/)).toBeNull();
  });

  it("leaves the way to turn off one that is there", async () => {
    await open("access", {}, REFUSED, {
      "/metrics/push": { enabled: true, url: URL, tokenSet: true },
    });
    const card = await press();
    expect(await card.findByRole("alert")).toBeInTheDocument();
    expect(card.getByTestId("metrics-push-disable")).toBeInTheDocument();
  });
});
