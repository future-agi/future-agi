// Connecting a repository in the settings of a deployment: what is sent, what
// is left to do on GitHub, and why it was refused.
import React from "react";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

const HOOK_URL = "https://agents.example.com/webhooks/github/hook-1";

async function open(source, connect) {
  const api = fakeApi({
    getMetricsPush: vi.fn(async () => ({ enabled: false })),
    getGithubSource: vi.fn(async () => source),
    connectGithubSource: vi.fn(connect),
    getPreviewSettings: vi.fn(async () => ({ enabled: false })),
    listPreviews: vi.fn(async () => []),
    updateWaitForCi: vi.fn(async () => detailView()),
    updatePreviewSettings: vi.fn(async () => ({ enabled: false })),
  });
  renderDeployments(<DeploymentEnvSecretsPane deployment={detailView()} />, {
    api,
    route: `/dashboard/deployments/${ID}/settings?section=general`,
  });
  await screen.findByTestId("github-repo-input");
  return api;
}
const type = async (id, text) => {
  await userEvent.clear(screen.getByTestId(id));
  await userEvent.type(screen.getByTestId(id), text);
};
const press = () => userEvent.click(screen.getByTestId("github-connect-btn"));
const sent = (api) => api.connectGithubSource.mock.calls[0][1];

describe("a repository in the settings of a deployment", () => {
  it("is connected by its webhook, and the page names the step that is left", async () => {
    const api = await open({ connected: false }, async () => ({
      connected: true,
      mode: "public-webhook",
      repo: "acme/agent",
      branch: "main",
      path: ".",
      webhook: { url: HOOK_URL, secret: "made-up-secret", events: ["push"] },
    }));
    await type("github-repo-input", "acme/agent");
    await press();
    // The server refuses a body without the word how it is connected.
    expect(sent(api)).toEqual({
      mode: "public-webhook",
      repo: "acme/agent",
      branch: "main",
    });
    expect(await screen.findByTestId("github-webhook-url")).toHaveTextContent(
      HOOK_URL,
    );
    expect(
      screen.getByTestId("github-webhook-secret-reveal"),
    ).toHaveTextContent("made-up-secret");
    const card = screen.getByTestId("settings-general-github");
    expect(card).toHaveTextContent("Settings, Webhooks, Add webhook");
    expect(card).toHaveTextContent("application/json");
    expect(card).toHaveTextContent("Until then a push deploys nothing.");
  });

  it("of the GitHub App keeps to the App when its branch changes", async () => {
    const source = {
      connected: true,
      mode: "app",
      installationId: "42",
      repositoryId: 7,
      repo: "acme/agent",
      branch: "main",
      path: "apps/desk",
    };
    const api = await open(source, async () => ({ ...source, branch: "next" }));
    expect(screen.getByTestId("github-repo-input")).toBeDisabled();
    await type("github-branch-input", "next");
    await press();
    expect(sent(api)).toEqual({
      mode: "app",
      installationId: "42",
      repositoryId: 7,
      branch: "next",
      path: "apps/desk",
    });
  });

  it.each([
    ["repo_not_public", 400, "GitHub shows no public repository"],
    ["branch_not_found", 404, "no branch with this name"],
    ["path_not_found", 404, "no such subdirectory"],
    ["source_conflict", 409, "Another deployment of this workspace"],
    ["bundle_too_large", 413, "larger than a deployment may be"],
    ["github_rate_limited", 503, "GitHub is limiting requests"],
    ["egress_refused", 503, "could not be read from this server"],
    ["failed", 400, "could not read a project there"],
  ])("says in words why it was refused: %s", async (code, status, words) => {
    await open({ connected: false }, async () => {
      // The server's message is the bare code.
      throw Object.assign(new Error(code), { code, status });
    });
    await type("github-repo-input", "acme/agent");
    await press();
    const card = screen.getByTestId("settings-general-github");
    await waitFor(() => expect(card).toHaveTextContent(words));
    expect(card).not.toHaveTextContent(code);
  });

  it("gives each answer under the button that asked for it", async () => {
    await open({ connected: false }, async () => {
      throw Object.assign(new Error("failed"), { code: "failed", status: 400 });
    });
    const follows = (a, b) =>
      Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    const [connect, ci, previews] = [
      "github-connect-btn",
      "wait-for-ci-save",
      "previews-save-btn",
    ].map((id) => screen.getByTestId(id));

    await type("github-repo-input", "acme/agent");
    await press();
    const refused = await screen.findByTestId("general-github-error");
    expect([follows(connect, refused), follows(refused, ci)]).toEqual([
      true,
      true,
    ]);

    await userEvent.click(ci);
    const saved = await screen.findByTestId("general-github-notice");
    expect(screen.queryByTestId("general-github-error")).toBeNull();
    expect([follows(ci, saved), follows(saved, previews)]).toEqual([
      true,
      true,
    ]);

    // An answer that is about something else goes, also when nothing is sent.
    await userEvent.clear(screen.getByTestId("github-repo-input"));
    await press();
    expect(screen.getByTestId("general-github-error")).toHaveTextContent(
      "are required",
    );
    expect(screen.queryByTestId("general-github-notice")).toBeNull();

    await userEvent.click(previews);
    await screen.findByText("Pull-request preview settings saved.");
    expect(follows(previews, screen.getByTestId("general-github-notice"))).toBe(
      true,
    );
  });

  it("shows a reason that the server says in words as it is", async () => {
    const words = "This workspace may not connect repositories.";
    await open({ connected: false }, async () => {
      throw Object.assign(new Error(words), { code: "forbidden", status: 403 });
    });
    await type("github-repo-input", "acme/agent");
    await press();
    expect(await screen.findByText(words)).toBeInTheDocument();
  });
});
