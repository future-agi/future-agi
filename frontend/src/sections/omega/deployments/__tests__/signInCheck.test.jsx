// The Deployments pages when the last sign-in check is too old for Omega: they
// say so, let the person confirm in place, and never call it an ended session.
// Gate, minter, client and host axios instance are the real ones; the network
// is played (shared/reauth/__tests__/server.jsx).
import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";

import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import {
  STATUS,
  logout,
  realGateway,
  startServer,
  typePassword,
} from "src/sections/omega/shared/reauth/__tests__/server";
import { resetSignInProbe } from "src/sections/omega/shared/signInProbe";

import { createDeploymentsApi } from "../api/deploymentsApi";
import DeploymentNewPage from "../DeploymentNewPage";
import DeploymentSecretsPage from "../DeploymentSecretsPage";
import DeploymentsListPage from "../DeploymentsListPage";
import {
  ID,
  detailView,
  renderDeployments,
  revisionView,
  summaryOf,
} from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", async () => {
  const { logout: signOut } = await import(
    "src/sections/omega/shared/reauth/__tests__/server"
  );
  return { useSafeAuthContext: () => ({ role: "Owner", logout: signOut }) };
});
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

const NEEDS =
  "Future AGI needs a recent check that it's you before it can go on.";
const STARTED = "The deployment may have started all the same";
const SECRET = {
  credentialId: "cred_11111111-1111-4111-8111-111111111111",
  name: "OPENAI_API_KEY",
  kind: "api_key",
  status: "active",
  version: 1,
  createdAt: "2026-10-31T12:00:00.000Z",
  updatedAt: "2026-10-31T12:00:00.000Z",
  bindingCount: 0,
};
const VAULT = "/workspace/credentials";

let server;
/** The gateway. `loses`: it does what it is asked, and the answer is lost. */
let omega;
const answer = (route, init) => {
  const path = route.split("?")[0];
  if (init?.method && init.method !== "GET") {
    if (omega.loses) throw new TypeError("Failed to fetch");
    if (path.startsWith(VAULT)) return [200, { credential: SECRET }];
    return [202, { deployment: omega.detail }];
  }
  if (path === "/workspace/deployments")
    return [200, { deployments: [summaryOf(omega.detail)] }];
  if (path === `/workspace/deployments/${ID}`)
    return [200, { deployment: omega.detail }];
  if (path === VAULT) return [200, { credentials: omega.vault }];
  return [404, { error: { code: "not_found", message: "Not found." } }];
};

let gateway;
const open = (page, route) => {
  gateway = realGateway(answer);
  return renderDeployments(page, {
    api: createDeploymentsApi({
      omegaJson: gateway.omegaJson,
      omegaFetch: gateway.omegaFetch,
    }),
    route,
  });
};
const refresh = ({ queryClient }) =>
  act(async () => {
    await queryClient.invalidateQueries();
  });
const strip = () => screen.queryByTestId("omega-reauth-notice");
const confirmIn = async (element) => {
  fireEvent.click(
    within(element).getByRole("button", {
      name: "Confirm it's you",
      hidden: true,
    }),
  );
  await typePassword();
  await waitFor(() => expect(strip()).toBeNull());
};
/** The dialog that opened by itself; the form is still there behind it. */
const cancelPrompt = async () => {
  const password = await screen.findByLabelText("Password");
  const prompt = password.closest('[role="dialog"]');
  fireEvent.click(within(prompt).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(screen.queryByLabelText("Password")).toBeNull());
};
const LONG = { timeout: 5000 };

// The host loads its API contract with the first request; it is large.
beforeAll(loadOpenApiContract, 60_000);
beforeEach(() => {
  server = startServer();
  logout.mockClear();
  omega = { loses: false, detail: detailView(), vault: [SECRET] };
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(JSON.stringify({ live: true }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
    ),
  );
});
afterEach(() => {
  server.stop();
  resetSignInProbe();
  vi.unstubAllGlobals();
});

describe("the list", () => {
  it("opened with a check that is too old: one panel, confirmed in place", async () => {
    server.fresh = false;
    open(<DeploymentsListPage />, "/dashboard/deployments");
    const panel = await screen.findByTestId("deployment-error-state");
    expect(panel).toHaveTextContent("Confirm it's you to open this page");
    expect(panel).toHaveTextContent("You're still signed in.");
    expect(document.body).not.toHaveTextContent(/session has ended/i);
    expect(screen.queryByTestId("deployment-sign-in")).toBeNull();
    expect(strip()).toBeNull();

    fireEvent.click(await screen.findByTestId("omega-reauth-action"));
    await typePassword();
    expect(await screen.findByTestId("deployment-row")).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/deployments",
    );
    expect(logout).not.toHaveBeenCalled();
  });

  it("open already: the rows stay below one strip, and are read again once confirmed", async () => {
    const view = open(<DeploymentsListPage />, "/dashboard/deployments");
    await screen.findByTestId("deployment-row");
    server.fresh = false;
    await refresh(view);
    await waitFor(() => expect(strip()).toBeInTheDocument());
    expect(screen.getByTestId("deployment-row")).toBeInTheDocument();
    expect(screen.getAllByText(/Confirm it's you/).length).toBeGreaterThan(0);
    expect(
      screen.getAllByRole("button", { name: "Confirm it's you" }),
    ).toHaveLength(1);
    expect(
      screen.queryByRole("button", { name: /try again|retry/i }),
    ).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(server.callsTo(STATUS)).toHaveLength(1);

    omega.detail = detailView({ name: "greeter-2" });
    await confirmIn(strip());
    expect(await screen.findByText("greeter-2")).toBeInTheDocument();
  });
});

describe("a secret", () => {
  const secrets = async () => {
    open(<DeploymentSecretsPage />, "/dashboard/deployments/secrets");
    await screen.findByTestId("secret-row");
  };
  const save = (testId) =>
    act(async () => {
      fireEvent.click(screen.getByTestId(testId));
    });
  const fill = (testId, value) =>
    fireEvent.change(screen.getByTestId(testId), { target: { value } });
  const KINDS = {
    add: {
      // The vault is read first, and a read does not open the dialog.
      isAsked: false,
      open: "add-secret",
      submit: "save-secret",
      error: "add-secret-error",
      refused: "Nothing was saved.",
      unknown: "Save again: the vault adds the same entry only once.",
      fill: () => {
        fill("secret-name", "SECOND_KEY");
        fill("secret-value", "made-up");
      },
      edit: () => fill("secret-value", "made-up-2"),
    },
    replace: {
      isAsked: true,
      open: "replace-secret",
      submit: "confirm-replace-secret",
      error: "replace-secret-error",
      refused: /(^|[^,] )The current value is still in force\./,
      unknown:
        "If it did not go through, the current value is still in force. Saving again is safe.",
      fill: () => fill("replace-secret-value", "made-up"),
      edit: () => fill("replace-secret-value", "made-up-2"),
    },
    delete: {
      isAsked: true,
      open: "delete-secret",
      submit: "confirm-delete-secret",
      error: "delete-secret-error",
      refused: /(^|[^,] )The secret is unchanged\./,
      unknown:
        "If it did not go through, the secret is unchanged. Deleting again is safe.",
      fill: () => fill("delete-secret-confirm-name", SECRET.name),
    },
  };
  describe.each(Object.entries(KINDS))("to %s", (_, form) => {
    it("refused at the first press: nothing changed, the entries stay, and one more press does it", async () => {
      await secrets();
      fireEvent.click(screen.getByTestId(form.open));
      form.fill();
      server.fresh = false;
      await save(form.submit);
      if (form.isAsked) await cancelPrompt();
      const error = await screen.findByTestId(form.error);
      expect(error).toHaveTextContent(NEEDS);
      expect(error).toHaveTextContent(form.refused);
      expect(error).not.toHaveTextContent(form.unknown);

      await confirmIn(error);
      await waitFor(() =>
        expect(screen.getByTestId(form.error)).toHaveTextContent("Confirmed. "),
      );
      expect(gateway.writes()).toHaveLength(0);
      await save(form.submit);
      await waitFor(() => expect(gateway.writes()).toHaveLength(1));
      await waitFor(() => expect(screen.queryByTestId(form.error)).toBeNull());
    });

    it("refused after a lost answer: still says that it may have been done", async () => {
      await secrets();
      fireEvent.click(screen.getByTestId(form.open));
      form.fill();
      omega.loses = true;
      await save(form.submit);
      expect(
        await screen.findByTestId(form.error, undefined, LONG),
      ).toHaveTextContent(form.unknown);

      omega.loses = false;
      server.fresh = false;
      form.edit?.();
      await save(form.submit);
      if (form.isAsked) await cancelPrompt();
      await waitFor(() =>
        expect(screen.getByTestId(form.error)).toHaveTextContent(NEEDS),
      );
      expect(screen.getByTestId(form.error)).toHaveTextContent(form.unknown);
      expect(screen.getByTestId(form.error)).not.toHaveTextContent(
        form.refused,
      );
    });
  });

  it("the same entries go out under the first key, also after a refusal between", async () => {
    await secrets();
    fireEvent.click(screen.getByTestId("add-secret"));
    KINDS.add.fill();
    omega.loses = true;
    await save("save-secret");
    await screen.findByTestId("add-secret-error", undefined, LONG);
    omega.loses = false;
    server.fresh = false;
    await save("save-secret");
    await cancelPrompt();
    await confirmIn(await screen.findByTestId("add-secret-error"));
    await save("save-secret");
    await waitFor(() =>
      expect(screen.queryByTestId("add-secret-error")).toBeNull(),
    );
    expect(new Set(gateway.writes().map(({ key }) => key)).size).toBe(1);
  });

  it("a dialog that was closed forgets the lost answer", async () => {
    await secrets();
    fireEvent.click(screen.getByTestId("add-secret"));
    KINDS.add.fill();
    omega.loses = true;
    await save("save-secret");
    const error = await screen.findByTestId(
      "add-secret-error",
      undefined,
      LONG,
    );
    const dialog = error.closest('[role="dialog"]');
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    omega.loses = false;
    fireEvent.click(screen.getByTestId("add-secret"));
    KINDS.add.fill();
    server.fresh = false;
    await save("save-secret");
    await waitFor(() =>
      expect(screen.getByTestId("add-secret-error")).toHaveTextContent(
        "Nothing was saved.",
      ),
    );
  });
});

describe("Deploy", () => {
  const review = async () => {
    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));
    await waitFor(() =>
      expect(screen.getByTestId("wizard-continue")).toBeEnabled(),
    );
  };
  const wizard = async () => {
    const view = open(<DeploymentNewPage />, "/dashboard/deployments/new");
    await review();
    await userEvent.click(screen.getByTestId("wizard-continue"));
    return view;
  };
  /** The page of the deployment, which was live at once. */
  const opened = () =>
    waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        `/dashboard/deployments/${ID}`,
      ),
    );
  const deploy = () => userEvent.click(screen.getByTestId("deploy-submit"));

  it("refused at the first press: says so, keeps the review, and one more press sends it once", async () => {
    await wizard();
    server.fresh = false;
    await deploy();
    await cancelPrompt();
    const error = await screen.findByTestId("deploy-error");
    expect(error).toHaveTextContent(NEEDS);
    expect(error).not.toHaveTextContent(STARTED);
    await confirmIn(error);
    await waitFor(() =>
      expect(screen.getByTestId("deploy-error")).toHaveTextContent(
        "Confirmed. Press Deploy to send it.",
      ),
    );
    expect(gateway.writes()).toHaveLength(0);
    await deploy();
    await opened();
    expect(gateway.writes()).toHaveLength(1);
  });

  it("refused after a lost answer: it may have started, and the next press is the same request", async () => {
    const view = await wizard();
    omega.loses = true;
    await deploy();
    await screen.findByTestId("deploy-error", undefined, LONG);
    omega.loses = false;
    server.fresh = false;
    await waitFor(() =>
      expect(screen.getByTestId("deploy-submit")).toBeEnabled(),
    );
    await deploy();
    await cancelPrompt();
    await waitFor(() =>
      expect(screen.getByTestId("deploy-error")).toHaveTextContent(NEEDS),
    );
    expect(screen.getByTestId("deploy-error")).toHaveTextContent(STARTED);

    // The lost request made it: the page reads the person's own new version.
    const name = gateway.writes()[0].body.name;
    omega.detail = detailView({
      name,
      revision: 1,
      liveRevision: 1,
      revisions: [revisionView(1, { status: "live" })],
    });
    await confirmIn(screen.getByTestId("deploy-error"));
    await refresh(view);
    expect(screen.queryByTestId("review-outdated")).toBeNull();
    expect(screen.getByTestId("deploy-error")).toHaveTextContent(STARTED);
    await deploy();
    await opened();
    expect(new Set(gateway.writes().map(({ key }) => key)).size).toBe(1);
  });

  it("a name that could not be looked up is read once confirmed", async () => {
    omega.detail = detailView({ name: "taken" });
    open(<DeploymentNewPage />, "/dashboard/deployments/new");
    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    server.fresh = false;
    await userEvent.click(screen.getByTestId("wizard-continue"));
    const name = screen.getByTestId("deployment-name");
    await userEvent.clear(name);
    await userEvent.type(name, "taken");
    const failed = await screen.findByTestId(
      "name-lookup-failed",
      undefined,
      LONG,
    );
    expect(screen.getByTestId("wizard-continue")).toBeDisabled();
    expect(
      within(failed).queryByRole("button", { name: "Try again" }),
    ).toBeNull();
    await confirmIn(failed);
    await waitFor(() =>
      expect(screen.queryByTestId("name-lookup-failed")).toBeNull(),
    );
    // The name is known now: the form starts from that deployment's settings.
    expect(await screen.findByTestId("redeploy-notice")).toHaveTextContent(
      "The form starts from the settings of taken.",
    );
  });
});
