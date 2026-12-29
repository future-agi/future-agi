import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(() => Promise.resolve({ data: { results: [] } })),
    delete: vi.fn(() => Promise.resolve({ data: null })),
    patch: vi.fn(() => Promise.resolve({ data: { id: "e1" } })),
    post: vi.fn(() => Promise.resolve({ data: { id: "e1" } })),
  },
}));

import axios from "src/utils/axios";
import {
  listHarnessEnvironments,
  deleteHarnessEnvironment,
  getHarnessEnvironment,
  runHarnessEnvironment,
  getRunByIdempotencyKey,
  patchHarnessEnvironmentBlockerField,
  renameHarnessEnvironment,
  deleteAppliedEvaluation,
  updateAppliedEvaluation,
  addRunEvaluation,
} from "../harnessEnvironments";

const BASE = "/simulate/api/harness-environments/";

describe("listHarnessEnvironments", () => {
  beforeEach(() => {
    axios.get.mockClear();
  });

  it("sends search, status and agent type as snake_case params", async () => {
    await listHarnessEnvironments({
      page: 1,
      limit: 25,
      search: "refund",
      status: "failed",
      agentType: "voice",
    });
    expect(axios.get).toHaveBeenCalledWith(BASE, {
      params: {
        page: 1,
        limit: 25,
        search: "refund",
        status: "failed",
        agent_type: "voice",
      },
    });
  });

  it("caps a search longer than the server accepts", async () => {
    await listHarnessEnvironments({ search: "a".repeat(300) });
    expect(axios.get).toHaveBeenCalledWith(BASE, {
      params: { search: "a".repeat(255) },
    });
  });

  it("filters to one agent's environments when asked", async () => {
    await listHarnessEnvironments({
      page: 1,
      limit: 100,
      agentDefinitionId: "a1",
    });
    expect(axios.get).toHaveBeenCalledWith(BASE, {
      params: { page: 1, limit: 100, agent_definition_id: "a1" },
    });
  });

  it("GETs the environments list with the paging params", async () => {
    await listHarnessEnvironments({ page: 2, limit: 50 });
    expect(axios.get).toHaveBeenCalledWith(BASE, {
      params: { page: 2, limit: 50 },
    });
  });

  it("omits paging params that are not given", async () => {
    await listHarnessEnvironments();
    expect(axios.get).toHaveBeenCalledWith(BASE, { params: {} });
  });

  it("returns the response data", async () => {
    axios.get.mockResolvedValueOnce({ data: { results: [{ id: "e1" }] } });
    const out = await listHarnessEnvironments();
    expect(out.results).toEqual([{ id: "e1" }]);
  });
});

describe("deleteHarnessEnvironment", () => {
  beforeEach(() => {
    axios.delete.mockClear();
  });

  it("DELETEs the environment by id", async () => {
    await deleteHarnessEnvironment("env-9");
    expect(axios.delete).toHaveBeenCalledWith(`${BASE}env-9/`);
  });
});

describe("getHarnessEnvironment", () => {
  beforeEach(() => axios.get.mockClear());

  it("GETs the environment detail by id (path already contracted)", async () => {
    await getHarnessEnvironment("env-6");
    expect(axios.get).toHaveBeenCalledWith(`${BASE}env-6/`, {
      signal: undefined,
    });
  });
});

describe("runHarnessEnvironment", () => {
  beforeEach(() => axios.post.mockClear());

  it("POSTs stable scenario keys, trials, and one idempotency key", async () => {
    await runHarnessEnvironment(
      "env-6",
      ["scenario-a", "scenario-b"],
      3,
      "request-1",
    );
    expect(axios.post).toHaveBeenCalledWith(
      `${BASE}env-6/run/`,
      { scenario_ids: ["scenario-a", "scenario-b"], trials: 3 },
      { headers: { "Idempotency-Key": "request-1" } },
    );
  });

  it("names no scenarios for a run of them all, which the server resolves", async () => {
    await runHarnessEnvironment("env-6", undefined, 1, "request-1");
    expect(axios.post.mock.calls[0][1]).toStrictEqual({ trials: 1 });
  });

  it("adds only the version picks that are set", async () => {
    await runHarnessEnvironment("env-6", ["scenario-a"], 1, "request-2", {
      environment: "e1",
      suite: "s2",
      agent: undefined,
    });
    expect(axios.post).toHaveBeenCalledWith(
      `${BASE}env-6/run/`,
      {
        scenario_ids: ["scenario-a"],
        trials: 1,
        environment_version_id: "e1",
        suite_version_id: "s2",
      },
      { headers: { "Idempotency-Key": "request-2" } },
    );
  });

  it("runs a split with no scenario list, so the server takes the split's", async () => {
    await runHarnessEnvironment(
      "env-6",
      undefined,
      2,
      "request-3",
      {},
      null,
      "test",
    );
    const [, body] = axios.post.mock.calls.at(-1);
    expect(body).toEqual({ trials: 2, split: "test" });
    expect(body).not.toHaveProperty("scenario_ids");
  });

  it("re-runs a run's flaky scenarios by naming the run, not the scenarios", async () => {
    await runHarnessEnvironment(
      "env-6",
      ["scenario-a", "scenario-b"],
      5,
      "request-5",
      undefined,
      undefined,
      undefined,
      null,
      null,
      { sourceRunId: "ex-1", only: "flaky" },
    );
    expect(axios.post.mock.calls.at(-1)[1]).toStrictEqual({
      trials: 5,
      source_run_id: "ex-1",
      only: "flaky",
    });
  });

  it("runs the whole suite but the left-out ones, naming only those", async () => {
    await runHarnessEnvironment(
      "env-6",
      undefined,
      1,
      "request-5",
      {},
      null,
      null,
      ["scenario-b"],
    );
    const [, body] = axios.post.mock.calls.at(-1);
    expect(body).toEqual({ trials: 1, exclude_scenario_ids: ["scenario-b"] });
  });

  it("sends the selected scenarios with their split", async () => {
    await runHarnessEnvironment(
      "env-6",
      ["scenario-a"],
      1,
      "request-4",
      {},
      null,
      "train",
    );
    expect(axios.post.mock.calls.at(-1)[1]).toEqual({
      scenario_ids: ["scenario-a"],
      trials: 1,
      split: "train",
    });
  });
});

describe("renameHarnessEnvironment (§8)", () => {
  beforeEach(() => axios.patch.mockClear());

  it("PATCHes the environment with the new name only", async () => {
    await renameHarnessEnvironment("env-8", "Ride booking - voice");
    expect(axios.patch).toHaveBeenCalledWith(`${BASE}env-8/`, {
      name: "Ride booking - voice",
    });
  });
});

describe("deleteAppliedEvaluation", () => {
  beforeEach(() => axios.delete.mockClear());

  it("DELETEs the eval config by id (path now in the generated contract)", async () => {
    await deleteAppliedEvaluation("env-9", "cfg-1");
    expect(axios.delete).toHaveBeenCalledWith(
      `${BASE}env-9/evaluations/cfg-1/`,
    );
  });
});

describe("updateAppliedEvaluation", () => {
  beforeEach(() => axios.patch.mockClear());

  it("PATCHes the body as given to the eval config's path", async () => {
    const body = { mapping: { conversation: "transcript" } };
    await updateAppliedEvaluation("env-9", "cfg-1", body);
    expect(axios.patch).toHaveBeenCalledWith(
      `${BASE}env-9/evaluations/cfg-1/`,
      body,
    );
  });

  it("returns the updated eval from the response", async () => {
    axios.patch.mockResolvedValueOnce({ data: { id: "cfg-1", name: "x" } });
    await expect(
      updateAppliedEvaluation("env-9", "cfg-1", { model: null }),
    ).resolves.toEqual({ id: "cfg-1", name: "x" });
  });
});

// Every consumer test mocks the whole `harnessEnvironments` module, so the
// exact URL this client builds is pinned here, like every sibling client
// above.
describe("addRunEvaluation", () => {
  beforeEach(() => axios.post.mockClear());

  it("POSTs the eval name only to the run-level evaluations path built from id + execution_id", async () => {
    await addRunEvaluation("env-1", "ex-1", "no_misselling");
    expect(axios.post).toHaveBeenCalledWith(
      `${BASE}env-1/runs/ex-1/evaluations/`,
      { name: "no_misselling" },
    );
  });
});

describe("getRunByIdempotencyKey", () => {
  beforeEach(() => axios.get.mockClear());

  it("GETs the submitted run by idempotency key query parameter", async () => {
    axios.get.mockResolvedValueOnce({
      data: {
        run_test_id: "rt-1",
        test_execution_id: "ex-1",
        status: "running",
      },
    });
    const result = await getRunByIdempotencyKey("env-1", "idem-123");
    expect(axios.get).toHaveBeenCalledWith(
      `${BASE}env-1/runs/by-idempotency-key/`,
      { params: { key: "idem-123" } },
    );
    expect(result).toEqual({
      run_test_id: "rt-1",
      test_execution_id: "ex-1",
      status: "running",
    });
  });
});

describe("patchHarnessEnvironmentBlockerField", () => {
  beforeEach(() => axios.patch.mockClear());

  it("PATCHes only the single blocker field onto the environment endpoint", async () => {
    await patchHarnessEnvironmentBlockerField(
      "env-1",
      "start_command",
      "python -m agent.server",
    );
    expect(axios.patch).toHaveBeenCalledWith(`${BASE}env-1/`, {
      start_command: "python -m agent.server",
    });

    await patchHarnessEnvironmentBlockerField(
      "env-1",
      "session_id",
      "session_id",
    );
    expect(axios.patch).toHaveBeenCalledWith(`${BASE}env-1/`, {
      session_id: "session_id",
    });
  });
});
