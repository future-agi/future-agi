// "Code" and "New deployment" name the command line before any request, once it
// is released, and with it whatever the version on the page needs.
import React from "react";
import { cleanup, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DeployFromTerminal from "../../code/DeployFromTerminal";
import DeploymentNewPage from "../DeploymentNewPage";
import DeploymentsListPage from "../DeploymentsListPage";
import {
  ID,
  detailView,
  fakeApi,
  renderDeployments,
  revisionView,
  summaryOf,
} from "./helpers";
import { session, workspace } from "./session-mock";

const auth = vi.hoisted(() => ({ role: "Owner" }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => auth,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const RELEASED = { parts: ["deploy_cli"] };
const NEW = "/dashboard/deployments/new";
const terminal = () => screen.queryByTestId("deploy-from-terminal");
const command = () =>
  within(terminal()).getByLabelText("deploy command").textContent;
const isBefore = (one, other) =>
  Boolean(
    one.compareDocumentPosition(other) & Node.DOCUMENT_POSITION_FOLLOWING,
  );

beforeEach(() => {
  auth.role = "Owner";
  vi.stubEnv("VITE_OMEGA_CONSOLE", "1");
  Object.assign(session, { state: "ready", code: null, message: null });
});
afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

describe("Code on the list of deployments", () => {
  const openCode = async (options) => {
    renderDeployments(<DeploymentsListPage />, options);
    await userEvent.click(await screen.findByTestId("code-open"));
    return screen.findByTestId("code-snippet");
  };

  it("names the command first, then the request", async () => {
    const curl = await openCode(RELEASED);
    expect(command()).toMatch(
      /^OMEGA_PLATFORM_FA_URL='http:\/\/localhost[^']*' \\\nomega deploy --platform --token-file ~\/\.future-agi-key/,
    );
    expect(isBefore(terminal(), curl)).toBe(true);
    expect(terminal()).toHaveTextContent("Install the Omega command line");
    expect(
      within(terminal()).getByRole("link", { name: "API keys" }),
    ).toHaveAttribute("href", "/dashboard/keys");
  });

  it.each([
    ["before the command line is released", {}, "Owner"],
    ["for a member, whom the server refuses a deploy", RELEASED, "Member"],
  ])("has the request alone %s", async (_, options, role) => {
    auth.role = role;
    expect(await openCode(options)).toBeInTheDocument();
    expect(terminal()).toBeNull();
  });
});

describe("New deployment", () => {
  it("has the command first under Use the CLI, and before the request", async () => {
    renderDeployments(<DeploymentNewPage />, { ...RELEASED, route: NEW });
    await userEvent.click(await screen.findByTestId("source-cli"));
    const source = within(screen.getByTestId("cli-source"));
    const line = source.getByTestId("terminal-deploy");
    expect(isBefore(line, source.getByTestId("cli-bundle-command"))).toBe(true);
    // It names no target, and the command refuses it.
    expect(document.body).not.toHaveTextContent("omega deploy --project .");
    await userEvent.click(screen.getByTestId("source-folder"));
    expect(terminal()).toBeNull();
    await userEvent.click(screen.getByTestId("show-as-code"));
    expect(
      isBefore(terminal(), screen.getByTestId("show-as-code-blocked")),
    ).toBe(true);
  });

  it("carries the settings of the version that runs, and names what it cannot", async () => {
    const running = detailView({
      redeploy: { keepEnv: true },
      revisions: [
        revisionView(2, {
          status: "live",
          env: { STORE_REGION: "[redacted]" },
          secretRefs: ["SHOP_KEY"],
        }),
      ],
    });
    const api = fakeApi({
      list: vi.fn(async () => [summaryOf(running)]),
      get: vi.fn(async () => running),
      credentials: vi.fn(async () => [
        { id: "cred_1", name: "SHOP_KEY", status: "active" },
      ]),
    });
    renderDeployments(<DeploymentNewPage />, {
      ...RELEASED,
      api,
      route: `${NEW}?deployment=${ID}`,
    });
    await userEvent.click(await screen.findByTestId("source-cli"));
    expect(command()).toContain("--name 'greeter'");
    expect(command()).toContain("--secret 'SHOP_KEY'");
    expect(command()).not.toMatch(/STORE_REGION|redacted/);
    expect(screen.getByTestId("terminal-not-kept")).toHaveTextContent(
      "The command does not name this variable of the version that runs now: STORE_REGION. The new version may start without it. Add --env NAME=value for each one that the project still needs.",
    );
  });
});

describe("An address the command sends no key to", () => {
  it("is said, in place of a line that would be refused", () => {
    vi.stubGlobal("location", { origin: "http://ai.example.com" });
    renderDeployments(<DeployFromTerminal />, RELEASED);
    expect(screen.getByTestId("terminal-needs-https")).toHaveTextContent(
      "This page is open at http://ai.example.com: open Future AGI at an https address to deploy from a terminal.",
    );
    expect(screen.queryByTestId("terminal-deploy")).toBeNull();
    cleanup();
  });
});
