// The Studio page of a deployment keeps a replica on. Behind a public address
// nobody can open it, so it is not offered there, and where it is on already
// the pages say what it costs.
import React, { useState } from "react";
import PropTypes from "prop-types";
import { cleanup, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentNewPage from "../DeploymentNewPage";
import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import OverviewTab from "../detail/OverviewTab";
import { NO_STUDIO_PAGE } from "../lib/reach";
import { DEFAULT_SCALING, DEFAULT_TRACING } from "../lib/scalingTracing";
import { settingsProblems } from "../lib/settingsForm";
import { DeployReview } from "../new/DeployStep";
import SettingsStep from "../new/SettingsStep";
import {
  ID,
  detailView,
  fakeApi,
  renderDeployments,
  revisionView,
} from "./helpers";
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

const theSwitch = () =>
  screen.queryByRole("checkbox", { name: /Serve the Studio page/ });

const settings = (studio) => ({
  name: "desk",
  rows: [],
  secretRefs: [],
  studio,
  scaling: { ...DEFAULT_SCALING, minReplicas: studio ? 1 : 0 },
  tracing: { ...DEFAULT_TRACING },
});

function Settings({ studio, studioPage }) {
  const [value, setValue] = useState(() => settings(studio));
  return (
    <SettingsStep
      value={value}
      checks={settingsProblems(value)}
      studioPage={studioPage}
      nameLocked={false}
      existing={null}
      onChange={setValue}
    />
  );
}
Settings.propTypes = { studio: PropTypes.bool, studioPage: PropTypes.bool };

describe("a new deployment", () => {
  const toReview = async (limits) => {
    const api = fakeApi({
      list: vi.fn(async () => []),
      limits: vi.fn(async () => limits),
    });
    renderDeployments(<DeploymentNewPage />, {
      api,
      route: "/dashboard/deployments/new",
    });
    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));
    await screen.findByTestId("scaling-min-replicas");
    const offered = Boolean(screen.queryByLabelText("Serve the Studio page"));
    await userEvent.click(screen.getByTestId("wizard-continue"));
    return [offered, await screen.findByTestId("deploy-review")];
  };

  it("is not offered the page where nobody can open it", async () => {
    const [offered, review] = await toReview({ studioPage: false });
    expect(offered).toBe(false);
    expect(review).not.toHaveTextContent("Studio page");
  });

  it.each([
    ["can be opened", { studioPage: true }],
    ["is not spoken of by an older server", {}],
  ])("is offered it where it %s", async (_, limits) => {
    const [offered, review] = await toReview(limits);
    expect(offered).toBe(true);
    expect(review).toHaveTextContent("Studio pageOff");
  });
});

describe("a new version of a deployment that has the page on", () => {
  it("says what it costs, and takes it away once it is off", async () => {
    renderDeployments(<Settings studio studioPage={false} />);
    const on = screen.getByLabelText(/Serve the Studio page/);
    expect(on).toBeChecked();
    expect(screen.getByText(NO_STUDIO_PAGE)).toBeInTheDocument();
    await userEvent.click(on);
    expect(theSwitch()).toBeNull();
    expect(screen.queryByText(/Studio page/)).toBeNull();
  });

  it("says so in the review too", () => {
    const value = settings(true);
    renderDeployments(
      <DeployReview
        bundle={{
          manifest: { name: "desk" },
          files: [],
          size: 1,
          sha256: "a".repeat(64),
        }}
        settings={value}
        checks={settingsProblems(value)}
        studioPage={false}
      />,
    );
    expect(screen.getByTestId("deploy-review")).toHaveTextContent(
      "Served, but nobody can open it at a public address",
    );
  });
});

describe("a running deployment", () => {
  const at = (url, urlReach, studio) =>
    detailView({
      url,
      urlReach,
      studioUrl: null,
      revisions: [revisionView(2, { status: "live", studio })],
    });
  const PUBLIC = ["https://desk.agents.example.com", "network"];
  const HOST = ["http://127.0.0.1:55408", "deployment-host"];
  const openSettings = async (deployment) => {
    renderDeployments(<DeploymentEnvSecretsPane deployment={deployment} />, {
      api: fakeApi({ updateRevisionEnv: vi.fn() }),
      route: `/dashboard/deployments/${ID}/settings?section=general`,
    });
    return screen.findByTestId("settings-general-serving");
  };

  it("has no switch for the page at a public address", async () => {
    const card = await openSettings(at(...PUBLIC, false));
    expect(screen.queryByTestId("general-studio-toggle")).toBeNull();
    expect(card).not.toHaveTextContent("Studio");
  });

  it("can turn it off there, and says why", async () => {
    const card = await openSettings(at(...PUBLIC, true));
    expect(screen.getByTestId("general-studio-toggle")).toBeChecked();
    expect(card).toHaveTextContent(NO_STUDIO_PAGE);
  });

  it("has the switch as before on the machine itself", async () => {
    const card = await openSettings(at(...HOST, false));
    expect(screen.getByTestId("general-studio-toggle")).not.toBeChecked();
    expect(card).not.toHaveTextContent(NO_STUDIO_PAGE);
  });

  it.each([
    [PUBLIC, true, "On, but nobody can open it at this address"],
    [PUBLIC, false, null],
    [HOST, true, "Served"],
    [HOST, false, "Off"],
  ])("is not called served where it is not: %s, on: %s", (where, on, says) => {
    renderDeployments(<OverviewTab deployment={at(...where, on)} />);
    if (says) expect(document.body).toHaveTextContent(`Studio page${says}`);
    else expect(document.body).not.toHaveTextContent("Studio page");
    cleanup();
  });
});
