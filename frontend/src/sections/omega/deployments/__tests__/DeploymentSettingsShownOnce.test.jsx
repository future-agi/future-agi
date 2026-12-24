import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { REPLAY_BLOCK_SELECTOR } from "src/utils/replay-block";
import { REPLAY_BLOCK_CLASS } from "src/utils/sessionReplayPolicy";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

const HOOK = {
  id: "hook-1",
  name: "nightly",
  url: "https://hooks.example.com/hook-1",
  token: "made-up-hook-token",
};

function open(section) {
  const deployment = detailView({
    url: "https://agent.example.com",
    liveRevision: 1,
  });
  const api = fakeApi({
    listAccessKeys: vi.fn(async () => ({ keys: [] })),
    createAccessKey: vi.fn(async () => ({
      key: { id: "key-1", name: "worker" },
      secret: "made-up-access-key",
    })),
    rotateTokenWithOverlap: vi.fn(async () => ({
      ...deployment,
      accessToken: "made-up-access-token",
    })),
    getMetricsPush: vi.fn(async () => ({ enabled: false })),
    getGithubSource: vi.fn(async () => ({ connected: false })),
    connectGithubSource: vi.fn(async () => ({
      source: { connected: true, repo: "acme/agent", branch: "main" },
      webhook: { secret: "made-up-webhook-secret" },
    })),
    getPreviewSettings: vi.fn(async () => ({ enabled: false })),
    listPreviews: vi.fn(async () => []),
    listCronJobs: vi.fn(async () => []),
    listDeployHooks: vi.fn(async () => []),
    createDeployHook: vi.fn(async () => HOOK),
    listEnvGroups: vi.fn(async () => []),
  });
  renderDeployments(<DeploymentEnvSecretsPane deployment={deployment} />, {
    api,
    route: `/dashboard/deployments/${ID}/settings?section=${section}`,
  });
}

/** Both recorders leave the element out, with everything in it. */
function expectNotRecorded(element) {
  const block = element.closest(REPLAY_BLOCK_SELECTOR);
  expect(block).not.toBeNull();
  expect(block).toHaveClass(REPLAY_BLOCK_CLASS);
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("values the settings show once", () => {
  it("keeps a new access key and a new access token out of recordings", async () => {
    open("access");
    await userEvent.type(
      await screen.findByTestId("access-key-name-input"),
      "worker",
    );
    await userEvent.click(screen.getByTestId("access-key-create-btn"));
    expectNotRecorded(await screen.findByText("made-up-access-key"));

    await userEvent.click(screen.getByTestId("legacy-token-rotate-btn"));
    expectNotRecorded(await screen.findByText("made-up-access-token"));

    // An address is no secret: support can see it in a recording.
    expect(
      screen
        .getByText("https://agent.example.com/mcp")
        .closest(REPLAY_BLOCK_SELECTOR),
    ).toBeNull();
  });

  it("keeps the webhook secret of a repository out of recordings", async () => {
    open("general");
    await userEvent.type(
      await screen.findByTestId("github-repo-input"),
      "acme/agent",
    );
    await userEvent.click(screen.getByTestId("github-connect-btn"));
    expectNotRecorded(await screen.findByText("made-up-webhook-secret"));
  });

  it("keeps the address and the token of a deploy hook out of recordings", async () => {
    open("automation");
    await userEvent.type(
      await screen.findByTestId("deploy-hook-name-input"),
      "nightly",
    );
    await userEvent.click(screen.getByTestId("deploy-hook-create-btn"));
    expectNotRecorded(await screen.findByText(HOOK.token));
    expectNotRecorded(screen.getByText(HOOK.url));
  });

  it("keeps variables typed with their values out of recordings", async () => {
    open("environment");
    expectNotRecorded(await screen.findByTestId("env-set-lines-input"));
    expectNotRecorded(await screen.findByTestId("env-group-lines-input"));
  });

  it("says Copied only when the value was copied", async () => {
    const user = userEvent.setup();
    open("access");
    await user.type(
      await screen.findByTestId("access-key-name-input"),
      "worker",
    );
    await user.click(screen.getByTestId("access-key-create-btn"));
    const box = within(await screen.findByTestId("access-key-secret-reveal"));

    const write = vi
      .spyOn(navigator.clipboard, "writeText")
      .mockRejectedValueOnce(new Error("refused"));
    await user.click(box.getByRole("button", { name: "Copy" }));
    await waitFor(() =>
      expect(box.getByRole("status")).toHaveTextContent(
        "Couldn't copy. Select the text and copy it by hand.",
      ),
    );
    expect(box.getByRole("button")).toHaveTextContent("Copy");
    expect(box.getByRole("button")).not.toHaveTextContent("Copied");

    await user.click(box.getByRole("button", { name: "Copy" }));
    expect(
      await box.findByRole("button", { name: "Copied" }),
    ).toBeInTheDocument();
    expect(box.getByRole("status")).toBeEmptyDOMElement();
    expect(write).toHaveBeenLastCalledWith("made-up-access-key");
  });
});
