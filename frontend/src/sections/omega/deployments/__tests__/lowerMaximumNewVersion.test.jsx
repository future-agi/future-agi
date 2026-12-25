import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentNewPage from "../DeploymentNewPage";
import {
  ID,
  detailView,
  fakeApi,
  questionIsRead,
  renderDeployments,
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
vi.mock("../lib/useDeploymentPlan", async (importOriginal) => ({
  ...(await importOriginal()),
  useDeploymentPlan: () => "team",
}));

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});
afterEach(() => {
  vi.useRealTimers();
});

/** The review of a new version of a deployment with a maximum of 3, `max` typed. */
async function reviewAnd(max, { create, scale } = {}) {
  let detail = detailView({
    redeploy: { keepEnv: true },
    scale: { min: 1, max: 3, generation: 1 },
    ...(scale === undefined ? {} : { scale }),
  });
  const api = fakeApi({
    get: vi.fn(async () => detail),
    ...(create ? { create } : {}),
  });
  const { queryClient } = renderDeployments(<DeploymentNewPage />, {
    api,
    route: `/dashboard/deployments/new?deployment=${ID}`,
  });
  await userEvent.click(await screen.findByTestId("sample-use"));
  await screen.findByTestId("bundle-summary");
  await userEvent.click(screen.getByTestId("wizard-continue"));
  if (max !== undefined)
    fireEvent.change(await screen.findByTestId("scaling-max-replicas"), {
      target: { value: String(max) },
    });
  await userEvent.click(screen.getByTestId("wizard-continue"));
  await screen.findByTestId("deploy-review");
  return {
    api,
    set: (over) => {
      detail = detailView({ redeploy: { keepEnv: true }, ...over });
      return act(() => queryClient.refetchQueries());
    },
  };
}
const review = async (...asked) => (await reviewAnd(...asked)).api;
const deploy = () => userEvent.click(screen.getByTestId("deploy-submit"));
const question = () => screen.findByRole("dialog");
const press = async (name) =>
  userEvent.click(within(await question()).getByRole("button", { name }));
const YES = "Deploy and lower the maximum";

describe("a new version with a lower maximum of replicas", () => {
  it("is deployed only after a yes", async () => {
    const api = await review(1);
    await deploy();
    const dialog = await question();
    expect(dialog).toHaveTextContent(
      "Lower the maximum of greeter to 1 replica?",
    );
    expect(dialog).toHaveTextContent(
      "Conversations and runs may be stored on replicas that will be switched off. What is stored there cannot be opened while the maximum is 1. Nothing is deleted.",
    );
    expect(api.create).not.toHaveBeenCalled();
    questionIsRead();
    await press(YES);
    await waitFor(() => expect(api.create).toHaveBeenCalledTimes(1));
    expect(api.create.mock.calls[0][0].scaling).toMatchObject({
      minReplicas: 1,
      maxReplicas: 1,
    });
  });

  it("is not deployed after Cancel, and the question comes again", async () => {
    const api = await review(2);
    await deploy();
    await press("Cancel");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(api.create).not.toHaveBeenCalled();
    await deploy();
    expect(await question()).toHaveTextContent(
      "Lower the maximum of greeter to 2 replicas?",
    );
  });

  it("is sent again without a question when the server did not answer", async () => {
    const create = vi.fn(async () => {
      throw Object.assign(new Error("Bad gateway"), { status: 502 });
    });
    const api = await review(1, { create });
    await deploy();
    await question();
    questionIsRead();
    await press(YES);
    await screen.findByTestId("deploy-error", {}, { timeout: 20000 });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const before = api.create.mock.calls.length;
    await deploy();
    await waitFor(() =>
      expect(api.create.mock.calls.length).toBeGreaterThan(before),
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    const keys = api.create.mock.calls.map(([, o]) => o.idempotencyKey);
    expect(new Set(keys).size).toBe(1);
  }, 40000);

  it("asks by the maximum of now when somebody raised it after the review opened", async () => {
    const { api, set } = await reviewAnd(4);
    await set({ scale: { min: 1, max: 10, generation: 2 } });
    await deploy();
    expect(await question()).toHaveTextContent(
      "Lower the maximum of greeter to 4 replicas?",
    );
    expect(api.create).not.toHaveBeenCalled();
  });

  it.each([
    ["the maximum stays", undefined, undefined],
    ["the maximum goes up", 4, undefined],
    ["the server did not say the maximum of before", 1, null],
  ])("is deployed at once when %s", async (_, max, scale) => {
    const api = await review(max, { scale });
    await deploy();
    await waitFor(() => expect(api.create).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});
