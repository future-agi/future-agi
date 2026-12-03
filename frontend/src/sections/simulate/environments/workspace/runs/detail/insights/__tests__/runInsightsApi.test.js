import { beforeEach, describe, expect, it, vi } from "vitest";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";

const http = vi.hoisted(() => ({ post: vi.fn(), read: vi.fn() }));

// The run's eight Insights routes, built as src/utils/axios builds them.
// Observe's routes are left out (`project` is empty): reaching one would
// throw.
vi.mock("src/utils/axios", async () => {
  const { apiPath: path } = await import("src/api/contracts/api-surface");
  const base = "/simulate/v3/test-executions/{test_execution_id}/insights";
  return {
    default: { post: (...args) => http.post(...args) },
    readQuery: (...args) => http.read(...args),
    endpoints: {
      project: {},
      runResultsV3: {
        insightConfigs: (id) =>
          path(`${base}/configs/`, { test_execution_id: id }),
        insightConfig: (id, configId) =>
          path(`${base}/configs/{config_id}/`, {
            test_execution_id: id,
            config_id: configId,
          }),
        insightPreview: (id) =>
          path(`${base}/preview/`, { test_execution_id: id }),
        insightEstimate: (id) =>
          path(`${base}/estimate/`, { test_execution_id: id }),
        insightRuns: (id) => path(`${base}/runs/`, { test_execution_id: id }),
        insightRun: (id, runId) =>
          path(`${base}/runs/{run_id}/`, {
            test_execution_id: id,
            run_id: runId,
          }),
        insightRunUnits: (id, runId) =>
          path(`${base}/runs/{run_id}/units/`, {
            test_execution_id: id,
            run_id: runId,
          }),
        insightRunAsk: (id, runId) =>
          path(`${base}/runs/{run_id}/ask/`, {
            test_execution_id: id,
            run_id: runId,
          }),
      },
    },
  };
});

import {
  askRunReport,
  collectRunReportUnits,
  fetchRunConfig,
  fetchRunConfigs,
  fetchRunReport,
  fetchRunReportCost,
  previewRunReport,
  runReportUnitsUrl,
  startRunReport,
} from "../runInsightsApi";
import { reportDraft } from "../runInsightsModel";

const EX = "5f0c7c5e-2b8a-4d51-9b0e-6c1d2e3f4a5b";
const CFG = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d";
const RUN = "9f8e7d6c-5b4a-4c3d-8e2f-1a0b9c8d7e6f";
const INSIGHTS = `/simulate/v3/test-executions/${EX}/insights`;

const ok = (result) => Promise.resolve({ data: { status: true, result } });
const lastPost = () => http.post.mock.calls.at(-1);
// Checked against the contract, never skipped.
const requestOk = (url, data) => {
  const request = validateContractedRequestConfig({
    url,
    method: "post",
    data,
  });
  expect(request.skipped).toBeUndefined();
  expect(request.error).toBeUndefined();
  return request;
};

// What the failures template sends: the six fields, nothing else.
const FAILURES_CONFIG = {
  name: "Where is the agent failing?",
  lens: "failures",
  question: "Where is the agent failing?",
  agent_description: "",
  instructions: "",
  attributes: [],
};

beforeEach(() => {
  http.post.mockReset();
  http.read.mockReset();
});

describe("the run's Insights requests", () => {
  it("lists this run's reports on the run's route", async () => {
    http.read.mockReturnValue(ok({ configs: [{ id: CFG }] }));
    await expect(fetchRunConfigs(EX)).resolves.toEqual([{ id: CFG }]);
    expect(http.read).toHaveBeenCalledWith(`${INSIGHTS}/configs/`, {
      signal: undefined,
    });
  });

  it("reads one report and one report run on the run's routes", async () => {
    http.read.mockReturnValue(ok({ id: CFG }));
    await fetchRunConfig(EX, CFG);
    expect(http.read.mock.calls.at(-1)[0]).toBe(`${INSIGHTS}/configs/${CFG}/`);
    http.read.mockReturnValue(ok({ id: RUN, status: "running" }));
    await expect(fetchRunReport(EX, RUN)).resolves.toMatchObject({ id: RUN });
    expect(http.read.mock.calls.at(-1)[0]).toBe(`${INSIGHTS}/runs/${RUN}/`);
  });

  it("starts a new report with exactly the report's setup", async () => {
    http.post.mockReturnValue(ok({ run_id: RUN, config_id: CFG }));
    const created = await startRunReport({
      executionId: EX,
      draft: reportDraft({ templateId: "failures" }),
      configId: null,
    });
    expect(created).toEqual({ run_id: RUN, config_id: CFG });
    const [url, body] = lastPost();
    expect(url).toBe(`${INSIGHTS}/runs/`);
    expect(body).toEqual({ config: FAILURES_CONFIG });
    expect(requestOk(url, body).ok).toBe(true);
  });

  it("sends a question of your own as the custom lens", async () => {
    http.post.mockReturnValue(ok({ run_id: RUN, config_id: CFG }));
    await startRunReport({
      executionId: EX,
      draft: reportDraft({ templateId: "custom", question: " Why? " }),
    });
    expect(lastPost()[1]).toEqual({
      config: {
        ...FAILURES_CONFIG,
        name: "Why?",
        lens: "custom",
        question: "Why?",
      },
    });
  });

  it("runs a saved report again by its id alone", async () => {
    http.post.mockReturnValue(ok({ run_id: RUN, config_id: CFG }));
    await startRunReport({
      executionId: EX,
      draft: reportDraft({ templateId: "failures" }),
      configId: CFG,
    });
    const [url, body] = lastPost();
    expect(url).toBe(`${INSIGHTS}/runs/`);
    expect(body).toEqual({ config_id: CFG });
    expect(requestOk(url, body).ok).toBe(true);
  });

  it("previews with the setup alone: the server picks the calls", async () => {
    http.post.mockReturnValue(ok({ units: [{ unit_id: "c1" }] }));
    const units = await previewRunReport({
      executionId: EX,
      draft: reportDraft({ templateId: "usage" }),
    });
    expect(units).toEqual([{ unit_id: "c1" }]);
    const [url, body] = lastPost();
    expect(url).toBe(`${INSIGHTS}/preview/`);
    expect(body).toEqual({
      config: {
        ...FAILURES_CONFIG,
        name: "What are callers asking for?",
        lens: "usage",
        question: "What are callers asking for?",
      },
    });
    expect(body).not.toHaveProperty("call_ids");
    expect(requestOk(url, body).ok).toBe(true);
  });

  it("prices a report with an empty body, and reads the server's count", async () => {
    http.post.mockReturnValue(
      ok({
        calls: 42,
        max_calls: 500,
        credits_estimate: 0.4,
        credit_limited: false,
        credits_left: 10,
        credit_message: null,
      }),
    );
    const cost = await fetchRunReportCost(EX);
    const [url, body] = lastPost();
    expect(url).toBe(`${INSIGHTS}/estimate/`);
    expect(body).toEqual({});
    expect(requestOk(url, body).ok).toBe(true);
    expect(cost).toMatchObject({
      calls: 42,
      maxCalls: 500,
      credits: { estimate: 0.4, limited: false, left: 10 },
    });
  });

  it("asks a question on the run's ask route", async () => {
    http.post.mockReturnValue(ok({ answer: [], follow_ups: [] }));
    const body = {
      question: "Which personas are hit hardest?",
      history: [],
    };
    await askRunReport(EX, RUN, body);
    const [url, sent] = lastPost();
    expect(url).toBe(`${INSIGHTS}/runs/${RUN}/ask/`);
    expect(sent).toEqual(body);
    expect(requestOk(url, sent).ok).toBe(true);
  });

  it("pages through every unit of a report on the run's units route", async () => {
    const page = (from, n) =>
      Array.from({ length: n }, (_, i) => ({ unit_id: `c${from + i}` }));
    http.read
      .mockReturnValueOnce(ok({ units: page(0, 200), total: 250 }))
      .mockReturnValueOnce(ok({ units: page(200, 50), total: 250 }));
    const units = await collectRunReportUnits(EX, RUN);
    expect(units).toHaveLength(250);
    expect(http.read).toHaveBeenCalledTimes(2);
    const url = `${INSIGHTS}/runs/${RUN}/units/`;
    expect(runReportUnitsUrl(EX, RUN)).toBe(url);
    expect(http.read.mock.calls[0]).toEqual([
      url,
      { params: { offset: 0, limit: 200 }, signal: undefined },
    ]);
    expect(http.read.mock.calls[1]).toEqual([
      url,
      { params: { offset: 200, limit: 200 }, signal: undefined },
    ]);
  });

  it("never reaches Observe's report routes", async () => {
    http.read.mockReturnValue(ok({ configs: [], units: [], total: 0 }));
    http.post.mockReturnValue(ok({ units: [] }));
    const draft = reportDraft({ templateId: "failures" });
    await fetchRunConfigs(EX);
    await collectRunReportUnits(EX, RUN);
    await previewRunReport({ executionId: EX, draft });
    await startRunReport({ executionId: EX, draft });
    await fetchRunReportCost(EX);
    await askRunReport(EX, RUN, { question: "Why?" });
    const urls = [...http.read.mock.calls, ...http.post.mock.calls].map(
      ([url]) => url,
    );
    expect(urls.length).toBe(6);
    urls.forEach((url) => expect(url.startsWith(INSIGHTS)).toBe(true));
  });
});
