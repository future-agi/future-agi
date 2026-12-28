import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentNewPage from "../DeploymentNewPage";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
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

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

const GAP = /gives no answers while revision 3 starts/;
const GOES_ON =
  /New conversations and runs keep getting answers: more than one copy is running/;
const PUBLIC = { url: "https://greeter.example.test", urlReach: "network" };

/** The settings step of a new version of a deployment that the server describes so. */
async function settingsOf(over) {
  renderDeployments(<DeploymentNewPage />, {
    api: fakeApi({
      get: vi.fn(async () => detailView({ ...PUBLIC, ...over })),
    }),
    route: `/dashboard/deployments/new?deployment=${ID}`,
  });
  await userEvent.click(await screen.findByTestId("sample-use"));
  await screen.findByTestId("bundle-summary");
  await userEvent.click(screen.getByTestId("wizard-continue"));
  return (await screen.findByText(/Deploys revision 3 of greeter\./)).closest(
    "p, div",
  );
}

describe("the form for a new version", () => {
  it("says that calls go on where more than one copy answers, as Roll back does", async () => {
    const hint = await settingsOf({ rollbackContinuity: "continuous" });
    await waitFor(() => expect(hint).toHaveTextContent(GOES_ON));
    expect(hint).not.toHaveTextContent(GAP);
  });

  it.each([
    ["one copy", { rollbackContinuity: "brief_interruption" }],
    ["an older server that does not say it", {}],
    [
      "copies that callers do not reach, without a public address",
      {
        rollbackContinuity: "continuous",
        url: "http://127.0.0.1:55408",
        urlReach: "deployment-host",
      },
    ],
  ])("announces the gap for %s", async (_what, over) => {
    const hint = await settingsOf(over);
    await waitFor(() => expect(hint).toHaveTextContent(GAP));
    expect(hint).not.toHaveTextContent(GOES_ON);
  });

  it("announces no gap for an agent that is down already", async () => {
    const message =
      "Revision 2 is down. The server keeps trying to start it again.";
    const hint = await settingsOf({ message });
    await waitFor(() =>
      expect(hint).toHaveTextContent(
        "The agent answers calls again once revision 3 has started.",
      ),
    );
    expect(hint).not.toHaveTextContent(GAP);
  });

  it("says neither for a name that was typed until its deployment has been read", async () => {
    let answer;
    const get = vi.fn(() => new Promise((read) => (answer = read)));
    renderDeployments(<DeploymentNewPage />, {
      api: fakeApi({ get }),
      route: "/dashboard/deployments/new",
    });
    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));
    const name = screen.getByTestId("deployment-name");
    await userEvent.clear(name);
    await userEvent.type(name, "greeter");
    const hint = await screen.findByText(/Deploys revision 3 of greeter\./);
    await waitFor(() => expect(get).toHaveBeenCalled());
    expect(hint).not.toHaveTextContent(GAP);
    expect(hint).not.toHaveTextContent(GOES_ON);

    await act(async () =>
      answer(detailView({ ...PUBLIC, rollbackContinuity: "continuous" })),
    );
    await waitFor(() => expect(hint).toHaveTextContent(GOES_ON));
  });
});
