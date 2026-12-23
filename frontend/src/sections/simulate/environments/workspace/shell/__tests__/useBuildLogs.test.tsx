import { act, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import {
  afterAll,
  afterEach,
  beforeAll,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import type { SimulateSandboxLogResponseApi } from "src/generated/api-contracts/api.schemas";
import axios, { endpoints } from "src/utils/axios";
import useBuildLogs from "../useBuildLogs";
import { ELSEWHERE, ENV_ID, renderInPage } from "./renderInPage";
import { heldAnswer, refused, server } from "./runServer";

const LOGS_URL = "*/simulate/api/harness-environments/:envId/logs/";
const build = { backed: true, building: false, stopped: false };

const LOG: SimulateSandboxLogResponseApi = {
  sandbox_id: "sandbox-1",
  scope: "build",
  title: "Build",
  available: true,
  unavailable_reason: "",
  live: false,
  outcome: "failed",
  status_line: "Stopped at step 2",
  exit_code: 1,
  cpu: 2,
  memory_gb: 4,
  disk_gb: 10,
  kept_days: 30,
  total_duration_ms: 1000,
  slowest_step_id: "",
  error_count: 1,
  warning_count: 0,
  started_at: "2026-12-01T10:00:00Z",
  finished_at: "2026-12-01T10:00:01Z",
  cleaned_at: "2026-12-01T10:00:02Z",
  host: { kind: "sandbox", label: "Sandbox", where: "" },
  span: { start_ms: 0, end_ms: 1000, world: "", err_turn: 0 },
  trial_spans: {},
  turn_error_markers: {},
  truncated: false,
  total_entries: 0,
  returned_entries: 0,
  next_cursor: 0,
  steps: [],
};
const buildLog = () => HttpResponse.json(LOG);

function serveLogs(answer: () => Response | Promise<Response> = buildLog) {
  const read: string[] = [];
  server.use(
    http.get(LOGS_URL, ({ params, request }) => {
      read.push(`${params.envId}${new URL(request.url).search}`);
      return answer();
    }),
  );
  return read;
}

function openPage(options: Partial<typeof build> = {}) {
  const page = renderInPage((envId) =>
    useBuildLogs(envId, { ...build, ...options }),
  );
  const logs = () => page.screen.current;
  const press = (action: (current: ReturnType<typeof logs>) => void) =>
    act(async () => action(logs()));
  return { ...page, logs, press };
}

beforeAll(async () => {
  server.listen({ onUnhandledRequest: "error" });
  await loadOpenApiContract();
});
afterEach(() => {
  vi.restoreAllMocks();
  server.resetHandlers();
});
afterAll(() => server.close());

describe("when the build log is read", () => {
  it("is not before someone opens it, and then only once however often it is pressed", async () => {
    const read = serveLogs();
    const { logs, press } = openPage();
    expect(logs().buildLogsQuery.fetchStatus).toBe("idle");

    await press(({ openBuildLogs }) => {
      openBuildLogs();
      openBuildLogs();
    });

    await waitFor(() => expect(logs().buildLog?.title).toBe("Build"));
    expect(read).toEqual([ENV_ID]);
    expect(logs().buildLogsOpen).toBe(true);
  });

  it("is at once for a build that stopped, whose strip quotes it", async () => {
    const read = serveLogs();
    const { logs } = openPage({ stopped: true });

    await waitFor(() => expect(logs().buildLog?.title).toBe("Build"));
    expect(read).toEqual([ENV_ID]);
    expect(logs().buildLogsOpen).toBe(false);
  });

  it("asks a running build for its newest lines, as it still adds to them", async () => {
    // The API contract doesn't list `tail`, which the server does read, so the
    // contract check would stop this request before it reaches the mock server.
    const get = vi.spyOn(axios, "get").mockResolvedValue({ data: LOG });
    const { logs, press } = openPage({ building: true });

    await press(({ openBuildLogs }) => openBuildLogs());

    await waitFor(() => expect(logs().buildLog?.title).toBe("Build"));
    expect(get.mock.calls).toEqual([
      [
        endpoints.sandboxLogs.environment(ENV_ID),
        { params: { tail: 1 }, signal: expect.any(AbortSignal) },
      ],
    ]);
  });

  it("is never for an environment the server doesn't have", async () => {
    const read = serveLogs();
    const { logs, press } = openPage({ backed: false, stopped: true });

    await press(({ openBuildLogs }) => openBuildLogs());

    expect(logs().buildLogsQuery.fetchStatus).toBe("idle");
    expect(read).toEqual([]);
  });
});

it("opens on the line that was asked for, and at the top the next time", async () => {
  serveLogs();
  const { logs, press } = openPage();

  await press(({ openBuildLogs }) => openBuildLogs("line-12"));
  expect(logs().buildLogsFocusLineId).toBe("line-12");

  await press(({ closeBuildLogs }) => closeBuildLogs());
  expect(logs().buildLogsOpen).toBe(false);
  await press(({ openBuildLogs }) => openBuildLogs());
  expect(logs().buildLogsFocusLineId).toBeNull();
});

it("keeps the server's reason when the log can't be read", async () => {
  serveLogs(() =>
    refused(403, "permission_denied", "You can't read this build's log."),
  );
  const { logs, press } = openPage();

  await press(({ openBuildLogs }) => openBuildLogs());

  await waitFor(() =>
    expect(logs().buildLogsQuery.error).toMatchObject({
      statusCode: 403,
      detail: "You can't read this build's log.",
    }),
  );
  expect(logs().buildLog).toBeNull();
});

it("drops the read when the page is left before it answers", async () => {
  const { answer, give } = heldAnswer();
  const read = serveLogs(() => answer);
  const { press, goTo, queryClient } = openPage();
  await press(({ openBuildLogs }) => openBuildLogs());
  await waitFor(() => expect(read).toHaveLength(1));

  await goTo(ELSEWHERE);
  give(buildLog());

  await waitFor(() => expect(queryClient.isFetching()).toBe(0));
  const [logRead] = queryClient.getQueryCache().getAll();
  expect(logRead.state).toMatchObject({ data: undefined, error: null });
});
