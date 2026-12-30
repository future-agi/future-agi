// Connecting a repository through the GitHub App in the settings of a
// deployment, over the answers of the server.
import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import {
  ID,
  detailView,
  questionIsRead,
  realApi,
  renderDeployments,
} from "./helpers";
import { workspace } from "./session-mock";

const person = vi.hoisted(() => ({ role: "Owner" }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => person,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

beforeEach(() => {
  person.role = "Owner";
});
afterEach(() => vi.useRealTimers());

const ACCOUNTS = {
  configured: true,
  installations: [
    { id: "42", accountLogin: "acme", accountType: "Organization" },
    { id: "77", accountLogin: "borea", accountType: "Organization" },
  ],
};
const repo = (id, fullName, defaultBranch = "trunk") => ({
  id,
  fullName,
  defaultBranch,
  private: true,
});
const SOURCE = `/workspace/deployments/${ID}/source/github`;
const APP = {
  connected: true,
  mode: "app",
  installationId: "42",
  repositoryId: 7,
  repo: "acme/desk",
  branch: "trunk",
  path: ".",
};
const PUBLIC = {
  connected: true,
  mode: "public-webhook",
  repo: "acme/open",
  branch: "main",
  path: ".",
};
const refusal = (status, code) => [status, { error: { code, message: code } }];

/** `routes` by "METHOD path", each giving `[status, body]`. */
async function open(source = { connected: false }, routes = {}, previews = []) {
  const calls = [];
  const now = { source, previews };
  const all = {
    [`GET ${SOURCE}`]: () => [200, now.source],
    [`PUT ${SOURCE}`]: () => {
      now.source = APP;
      return [200, APP];
    },
    [`DELETE ${SOURCE}`]: () => {
      now.source = { connected: false };
      now.previews = [];
      return [200, {}];
    },
    "GET /workspace/github/installations": () => [200, ACCOUNTS],
    "GET /workspace/github/installations/42/repos": () => [
      200,
      { repos: [repo(7, "acme/desk"), repo(8, "acme/till")], nextCursor: null },
    ],
    [`GET /workspace/deployments/${ID}/previews/settings`]: () => [
      200,
      { enabled: true, secrets: "none", maxOpen: 3 },
    ],
    [`GET /workspace/deployments/${ID}/previews`]: () => [
      200,
      { previews: now.previews },
    ],
    ...routes,
  };
  const { api } = realApi(async (path, init) => {
    const name = `${init.method} ${path}`;
    calls.push({ name, body: init.body && JSON.parse(init.body) });
    return all[name]?.() ?? refusal(404, "not_found");
  });
  renderDeployments(<DeploymentEnvSecretsPane deployment={detailView()} />, {
    api,
    route: `/dashboard/deployments/${ID}/settings?section=general`,
  });
  const box = await screen.findByTestId("settings-general-github");
  await within(box).findByTestId("github-connect-btn");
  return {
    box,
    card: within(box),
    called: (name) => calls.filter((call) => call.name === name),
    asks: () => calls.filter(({ name }) => name.includes("/workspace/github/")),
  };
}
const byApp = (card) =>
  userEvent.click(card.getByRole("radio", { name: /^GitHub App/ }));
const chooseAccount = async (card, name) => {
  await userEvent.click(
    await card.findByRole("combobox", { name: "GitHub account" }),
  );
  await userEvent.click(await screen.findByRole("option", { name }));
};
const chooseRepo = async (card, name) => {
  const field = card.getByRole("combobox", { name: "Repository" });
  await waitFor(() => expect(field).toBeEnabled());
  await userEvent.click(field);
  await userEvent.click(await screen.findByRole("option", { name }));
};
const connect = (card) =>
  userEvent.click(card.getByTestId("github-connect-btn"));

describe("A repository of the GitHub App", () => {
  it("is connected by account, repository and branch", async () => {
    const { card, asks, called } = await open();
    expect(
      card.getByRole("radio", { name: "Public repository" }),
    ).toBeChecked();
    // Each list is a call to GitHub, so none is made before it is needed.
    expect(asks()).toEqual([]);

    await byApp(card);
    await chooseAccount(card, "acme");
    await chooseRepo(card, "acme/desk");
    expect(card.getByTestId("github-branch-input")).toHaveValue("trunk");
    await connect(card);

    expect(
      await card.findByText(/Connected through the GitHub App\./),
    ).toBeInTheDocument();
    expect(called(`PUT ${SOURCE}`).map(({ body }) => body)).toEqual([
      { mode: "app", installationId: "42", repositoryId: 7, branch: "trunk" },
    ]);
    expect(card.getByTestId("github-repo-input")).toHaveValue("acme/desk");
    expect(card.queryByTestId("wait-for-ci-needs-app")).toBeNull();
    expect(card.queryByTestId("previews-need-app")).toBeNull();
  });

  it("asks for a repository before anything is sent", async () => {
    const { card, called } = await open();
    await byApp(card);
    await chooseAccount(card, "acme");
    await connect(card);
    expect(await card.findByTestId("general-github-error")).toHaveTextContent(
      "Choose an account and a repository, and name the branch.",
    );
    expect(called(`PUT ${SOURCE}`)).toEqual([]);
  });

  it("does not show the repositories of an account that is no longer chosen", async () => {
    let late;
    const { card } = await open(undefined, {
      "GET /workspace/github/installations/42/repos": () =>
        new Promise((resolve) => {
          late = () =>
            resolve([200, { repos: [repo(7, "acme/desk")], nextCursor: null }]);
        }),
      "GET /workspace/github/installations/77/repos": () => [
        200,
        { repos: [repo(9, "borea/web")], nextCursor: null },
      ],
    });
    await byApp(card);
    await chooseAccount(card, "acme");
    await waitFor(() => expect(late).toBeDefined());
    await chooseAccount(card, "borea");
    late();
    await userEvent.click(card.getByRole("combobox", { name: "Repository" }));
    await screen.findByRole("option", { name: "borea/web" });
    expect(screen.queryByRole("option", { name: "acme/desk" })).toBeNull();
  });

  it("reads the next page only when it is asked for", async () => {
    const more = "GET /workspace/github/installations/42/repos?cursor=p2";
    const { card, called } = await open(undefined, {
      "GET /workspace/github/installations/42/repos": () => [
        200,
        { repos: [repo(7, "acme/desk")], nextCursor: "p2" },
      ],
      [more]: () => [200, { repos: [repo(8, "acme/till")], nextCursor: null }],
    });
    await byApp(card);
    await chooseAccount(card, "acme");
    const button = await card.findByRole("button", {
      name: "Read more repositories",
    });
    expect(called(more)).toEqual([]);
    await userEvent.click(button);
    await waitFor(() => expect(button).not.toBeInTheDocument());
    await userEvent.click(card.getByRole("combobox", { name: "Repository" }));
    expect(
      screen.getAllByRole("option").map(({ textContent }) => textContent),
    ).toEqual(["acme/desk", "acme/till"]);
  });

  it.each([
    [
      "a server without a GitHub App",
      () => [200, { configured: false, installations: [] }],
      "This server has no GitHub App, so only a public repository can be connected.",
    ],
    [
      "a server that has no such list",
      () => refusal(503, "deployments_unavailable"),
      "This server has no GitHub App",
    ],
    [
      "a workspace without an account",
      () => [200, { configured: true, installations: [] }],
      "The GitHub App has to be installed on the account and then given to this workspace.",
    ],
  ])("says what is missing: %s", async (_, answer, words) => {
    const { card } = await open(undefined, {
      "GET /workspace/github/installations": answer,
    });
    await byApp(card);
    expect(await card.findByTestId("github-app-none")).toHaveTextContent(words);
    expect(card.queryByRole("combobox", { name: "GitHub account" })).toBeNull();
  });

  it.each([
    [
      "the server cannot read them",
      () => refusal(502, "github_unavailable"),
      "GitHub did not answer. Try again in a few minutes.",
    ],
    [
      "another part of the server is away",
      () => refusal(503, "workspace_unavailable"),
      "workspace_unavailable",
    ],
  ])("reads the accounts again when %s", async (_, answer, words) => {
    let now = answer;
    const { card } = await open(undefined, {
      "GET /workspace/github/installations": () => now(),
    });
    await byApp(card);
    expect(await card.findByTestId("github-app-error")).toHaveTextContent(
      words,
    );
    expect(card.queryByTestId("github-app-none")).toBeNull();
    now = () => [200, ACCOUNTS];
    await userEvent.click(card.getByRole("button", { name: "Refresh" }));
    await chooseAccount(card, "acme");
    await chooseRepo(card, "acme/desk");
    expect(card.queryByTestId("github-app-error")).toBeNull();
  });

  it("can be asked for again when GitHub did not answer", async () => {
    let answer = refusal(502, "github_unavailable");
    const { card } = await open(undefined, {
      "GET /workspace/github/installations/42/repos": () => answer,
    });
    await byApp(card);
    await chooseAccount(card, "acme");
    expect(await card.findByTestId("github-app-error")).toHaveTextContent(
      "GitHub did not answer. Try again in a few minutes.",
    );
    answer = [200, { repos: [repo(7, "acme/desk")], nextCursor: null }];
    await userEvent.click(card.getByRole("button", { name: "Refresh" }));
    await chooseRepo(card, "acme/desk");
    expect(card.queryByTestId("github-app-error")).toBeNull();
  });

  it.each([
    ["wait-for-ci-needs-app", "Waiting for CI needs a repository"],
    ["previews-need-app", "Previews of pull requests need a repository"],
  ])("is where %s leads", async (id, words) => {
    const { card } = await open();
    const part = card.getByTestId(id);
    expect(part).toHaveTextContent(words);
    await userEvent.click(within(part).getByRole("button"));
    const choice = card.getByRole("radio", { name: /^GitHub App/ });
    expect(choice).toBeChecked();
    expect(choice).toHaveFocus();
  });

  it("needs a public one to be disconnected first", async () => {
    const { card } = await open(PUBLIC);
    expect(card.queryByRole("radio")).toBeNull();
    await userEvent.click(
      within(card.getByTestId("wait-for-ci-needs-app")).getByRole("button"),
    );
    const line = card.getByTestId("github-connected-as");
    expect(line).toHaveFocus();
    expect(line).toHaveTextContent(
      "Connected as a public repository. To connect it the other way, disconnect it first.",
    );
  });

  it("is disconnected with a word on the previews, which are gone then", async () => {
    const { card } = await open(APP, {}, [{ pr: 3 }]);
    expect(card.getByText("Active previews: 1")).toBeInTheDocument();
    await userEvent.click(card.getByTestId("github-disconnect-btn"));
    expect(await screen.findByRole("dialog")).toHaveTextContent(
      "the open previews are taken down",
    );
    questionIsRead();
    await userEvent.click(
      screen.getByTestId("github-disconnect-btn-dialog-submit"),
    );
    await waitFor(() =>
      expect(card.queryByText("Active previews: 1")).toBeNull(),
    );
    expect(card.getByRole("radio", { name: /^GitHub App/ })).toBeChecked();
  });

  it("says how to change the branch of one that is connected", async () => {
    const { card } = await open(APP, {
      [`PUT ${SOURCE}`]: () => refusal(409, "source_conflict"),
    });
    await connect(card);
    expect(await card.findByTestId("general-github-error")).toHaveTextContent(
      "To use another branch or subdirectory here, disconnect the repository first and connect it again.",
    );
  });

  it("is not sent again without a branch", async () => {
    const { card, called } = await open(APP);
    await userEvent.clear(card.getByTestId("github-branch-input"));
    await connect(card);
    expect(await card.findByTestId("general-github-error")).toHaveTextContent(
      "Repository (owner/name) and branch are required.",
    );
    expect(called(`PUT ${SOURCE}`)).toEqual([]);
  });

  it("is not chosen by a member, who is told whom to ask", async () => {
    person.role = "Member";
    const { card, asks } = await open();
    expect(card.getByRole("radio", { name: /^GitHub App/ })).toBeDisabled();
    const part = card.getByTestId("previews-need-app");
    expect(part).toHaveTextContent("Ask an owner or admin of the organization");
    expect(within(part).queryByRole("button")).toBeNull();
    expect(asks()).toEqual([]);
  });
});
