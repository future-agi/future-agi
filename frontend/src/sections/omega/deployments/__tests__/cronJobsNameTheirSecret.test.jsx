import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { runLine, serverSays } from "../lib/cronJobs";
import { absoluteTime } from "../lib/format";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

const auth = vi.hoisted(() => ({ role: "Admin" }));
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
beforeEach(() => {
  auth.role = "Admin";
  Object.assign(session, { state: "ready", code: null, message: null });
});

// Word for word EE's (project-deployments/cron/token.ts and call.ts).
const NAME_IT =
  "These calls go without the agent's access token. Where the agent asks for it they end in HTTP 401; then name the credential that holds the token in this job.";
const NEVER =
  "A scheduled call never gets the agent's access token for this path. If the agent asks for it there, choose another path.";
const MISSING =
  "The call went without the agent's access token: this workspace had no active credential of the name that this job gives. Add it under Credentials, with the token as its value.";

const job = (more) => ({
  id: "cron-1",
  schedule: "0 * * * *",
  method: "POST",
  path: "/tick",
  timeoutMs: 30000,
  enabled: true,
  lastStatus: "failed",
  accessTokenSecret: null,
  note: null,
  ...more,
});
const secret = (name, more) => ({
  id: `cred-${name}`,
  name,
  status: "active",
  ...more,
});

async function open({ jobs = [], deployment = {}, ...api } = {}) {
  const shown = { jobs };
  const all = fakeApi({
    credentials: vi.fn(async () => [
      secret("AGENT_TOKEN"),
      secret("lower-case"),
      secret("OLD", { status: "revoked" }),
    ]),
    listCronJobs: vi.fn(async () => shown.jobs),
    createCronJob: vi.fn(async () => job({ id: "cron-2" })),
    updateCronJob: vi.fn(async (_id, _job, patch) => {
      shown.jobs = shown.jobs.map((one) => ({ ...one, ...patch, note: null }));
      return shown.jobs[0];
    }),
    listCronRuns: vi.fn(async () => []),
    ...api,
  });
  renderDeployments(
    <DeploymentEnvSecretsPane
      deployment={detailView({ liveRevision: 2, ...deployment })}
    />,
    {
      api: all,
      route: `/dashboard/deployments/${ID}/settings?section=automation`,
    },
  );
  await screen.findByText(
    jobs.length
      ? "0 * * * * · POST /tick"
      : "No scheduled cron jobs configured.",
  );
  return all;
}
const choice = (testId) =>
  within(screen.getByTestId(testId).closest(".MuiTextField-root")).getByRole(
    "combobox",
  );
const choose = async (testId, name) => {
  await userEvent.click(choice(testId));
  await userEvent.click(await screen.findByRole("option", { name }));
};

describe("a cron job on a server without a public domain", () => {
  it("is made with the secret that holds the access token, by its name", async () => {
    const api = await open();
    await userEvent.click(choice("cron-secret-select"));
    const options = await screen.findAllByRole("option");
    expect(options.map((one) => one.textContent)).toEqual([
      "None",
      "AGENT_TOKEN",
      "lower-case: Only upper-case names (A-Z, 0-9, _) can be injected.",
    ]);
    expect(options[2]).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(options[1]);
    await userEvent.click(screen.getByTestId("cron-create-btn"));
    await waitFor(() => expect(api.createCronJob).toHaveBeenCalledTimes(1));
    expect(api.createCronJob.mock.calls[0][1]).toMatchObject({
      path: "/cron/tick",
      accessTokenSecret: "AGENT_TOKEN",
    });
  });

  it("is sent as before when no secret is chosen", async () => {
    const api = await open();
    await userEvent.click(screen.getByTestId("cron-create-btn"));
    await waitFor(() => expect(api.createCronJob).toHaveBeenCalledTimes(1));
    expect(api.createCronJob.mock.calls[0][1]).not.toHaveProperty(
      "accessTokenSecret",
    );
  });

  it("says that its calls go without the token, and takes the secret there", async () => {
    const api = await open({ jobs: [job({ note: NAME_IT })] });
    // The page has one word for them, and it is not the server's.
    expect(screen.getByTestId("cron-note-cron-1")).toHaveTextContent(
      "Where the agent asks for it they end in HTTP 401; then name the secret that holds the token in this job.",
    );
    await choose("cron-secret-cron-1", "AGENT_TOKEN");
    await waitFor(() =>
      expect(api.updateCronJob).toHaveBeenCalledWith(ID, "cron-1", {
        accessTokenSecret: "AGENT_TOKEN",
      }),
    );
    expect(
      await screen.findByText(
        "The cron job takes the access token from AGENT_TOKEN.",
      ),
    ).toBeVisible();
    expect(screen.queryByTestId("cron-note-cron-1")).toBeNull();
    // It can be taken away again.
    await choose("cron-secret-cron-1", "None");
    await waitFor(() =>
      expect(api.updateCronJob).toHaveBeenLastCalledWith(ID, "cron-1", {
        accessTokenSecret: null,
      }),
    );
  });

  it("shows why the server does not take a secret, and keeps what was there", async () => {
    const refusal =
      "The credential AGENT_TOKEN does not hold this agent's access token. Put the newest token into it, or make a new token in the deployment's settings.";
    await open({
      jobs: [job({ note: NAME_IT })],
      updateCronJob: vi.fn(async () => {
        throw Object.assign(new Error(refusal), { status: 400 });
      }),
    });
    await choose("cron-secret-cron-1", "AGENT_TOKEN");
    expect(
      await screen.findByText(refusal.replace("credential", "secret")),
    ).toBeVisible();
    expect(screen.getByTestId("cron-secret-cron-1")).toHaveValue("");
  });

  it("keeps a secret in the choice that is gone meanwhile", async () => {
    await open({ jobs: [job({ accessTokenSecret: "GONE" })] });
    expect(choice("cron-secret-cron-1")).toHaveTextContent(
      "GONE (not among the secrets now)",
    );
  });

  it("offers no secret for a path that never gets the token", async () => {
    await open({ jobs: [job({ note: NEVER })] });
    expect(screen.getByTestId("cron-note-cron-1")).toHaveTextContent(NEVER);
    expect(screen.queryByTestId("cron-secret-cron-1")).toBeNull();
  });

  it("shows a member the note and the name, and nothing to choose", async () => {
    auth.role = "Member";
    await open({ jobs: [job({ accessTokenSecret: "AGENT_TOKEN" })] });
    expect(
      screen.getByText("Access token from the secret AGENT_TOKEN"),
    ).toBeVisible();
    expect(screen.queryByTestId("cron-secret-cron-1")).toBeNull();
    expect(screen.queryByTestId("cron-secret-select")).toBeNull();
  });
});

describe("where a job needs no secret of its own", () => {
  const old = job();
  delete old.accessTokenSecret;
  delete old.note;
  it.each([
    [
      "the server has a public domain",
      { jobs: [job()], deployment: { urlReach: "network" } },
    ],
    ["the server is an older one", { jobs: [old] }],
  ])("no choice is shown when %s", async (_name, options) => {
    await open(options);
    expect(screen.queryByTestId("cron-secret-select")).toBeNull();
    expect(screen.queryByTestId("cron-secret-cron-1")).toBeNull();
    expect(screen.queryByTestId("cron-note-cron-1")).toBeNull();
  });
});

describe("the next run of a cron job", () => {
  it("stands in its row, and not while the job is paused", async () => {
    const nextRunAt = "2026-12-27T03:00:00.000Z";
    await open({
      jobs: [
        job({ nextRunAt }),
        job({ id: "cron-2", path: "/paused", enabled: false, nextRunAt }),
      ],
    });
    expect(screen.getByTestId("cron-row-cron-1")).toHaveTextContent(
      `Next run ${absoluteTime(nextRunAt)}`,
    );
    expect(screen.getByTestId("cron-row-cron-2")).not.toHaveTextContent(
      "Next run",
    );
  });
});

describe("the history of a cron job", () => {
  const run = (more) => ({
    id: "run-1",
    trigger: "schedule",
    status: "failed",
    startedAt: "2026-12-26T09:00:00Z",
    durationMs: 6,
    httpStatus: 401,
    reason: null,
    skippedCount: null,
    ...more,
  });

  it("says beside a run why it did not work", async () => {
    await open({
      jobs: [job()],
      listCronRuns: vi.fn(async () => [
        run({ reason: MISSING }),
        run({ id: "run-2" }),
      ]),
    });
    await userEvent.click(screen.getByTestId("cron-runs-btn-cron-1"));
    const why = await screen.findByTestId("cron-run-run-1");
    expect(why).toHaveTextContent("failed (HTTP 401) · 6ms");
    expect(why).toHaveTextContent(
      "no active secret of the name that this job gives. Add it under Secrets, with the token as its value.",
    );
    expect(screen.getByTestId("cron-run-run-2")).toHaveTextContent(
      /failed \(HTTP 401\) · 6ms$/,
    );
  });

  it("shows how a run that was started here ended, in the row and in its open history", async () => {
    const late = "2026-12-26T09:05:00Z";
    const rows = [
      job({ lastRunAt: "2026-12-26T09:00:00Z" }),
      job({ lastRunAt: late, running: true }),
      job({ lastRunAt: late, lastStatus: "ok", running: false }),
    ];
    const histories = [
      [run()],
      [
        run({ id: "run-2", startedAt: late, status: "ok", httpStatus: 200 }),
        run(),
      ],
    ];
    const api = await open({
      jobs: [rows[0]],
      listCronJobs: vi.fn(async () => [
        rows.length > 1 ? rows.shift() : rows[0],
      ]),
      listCronRuns: vi.fn(async () => histories.shift()),
      runCronJob: vi.fn(async () => ({ accepted: true })),
    });
    await userEvent.click(screen.getByTestId("cron-runs-btn-cron-1"));
    await screen.findByTestId("cron-run-run-1");
    await userEvent.click(screen.getByTestId("cron-run-now-cron-1"));
    expect(
      await screen.findByTestId("cron-run-run-2", {}, { timeout: 5000 }),
    ).toHaveTextContent("ok (HTTP 200)");
    expect(screen.getByText("Last: ok")).toBeInTheDocument();
    expect(api.runCronJob).toHaveBeenCalledTimes(1);
    expect(api.listCronJobs).toHaveBeenCalledTimes(3);
    expect(api.listCronRuns).toHaveBeenCalledTimes(2);
  });

  it("gives a run that was skipped or cut off no time", () => {
    expect(
      runLine(
        run({
          status: "skipped",
          httpStatus: null,
          durationMs: null,
          skippedCount: 3,
        }),
      ),
    ).toBe("2026-12-26T09:00:00Z · schedule · skipped, 3 times");
    expect(
      runLine(run({ status: "cut_off", httpStatus: null, durationMs: null })),
    ).toBe("2026-12-26T09:00:00Z · schedule · cut_off");
  });

  it("shows no words of the server that are not meant for customers", () => {
    expect(serverSays("spawn docker ENOENT")).toBeNull();
    expect(serverSays(null)).toBeNull();
  });
});
