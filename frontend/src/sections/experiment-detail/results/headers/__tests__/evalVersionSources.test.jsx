import React from "react";
import PropTypes from "prop-types";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useRescore } from "src/sections/common/Runs/useRescore";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { useEvalVersionDoor } from "../useEvalVersionDoor";

const h = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), notify: vi.fn() }));
vi.mock("src/utils/axios", async (original) => {
  const actual = await original();
  return {
    ...actual,
    default: { ...actual.default, get: h.get, post: h.post },
  };
});
vi.mock("src/launch/absentPathGuard", async (original) => ({
  ...(await original()),
  absentTemplateOf: () => null,
}));
vi.mock("notistack", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: h.notify }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const target = "00000000-0000-0000-0000-000000000003";
function Harness({ action }) {
  const scoring = useRescore({ datasetId: "dataset" });
  const def = {
    key: "metric",
    name: "Quality",
    template_id: "template",
    latest_version: "v3",
    latest_version_id: target,
    versions: { parent: "00000000-0000-0000-0000-000000000001" },
    version_labels: { parent: "v1" },
    outdated_runs: ["parent"],
    local_metric_ids: { parent: "metric" },
    version_actions: { parent: action },
    // Feedback IDs are intentionally absent for both HTTP and external runs.
    uem_ids: {},
  };
  const door = useEvalVersionDoor({
    runsById: { parent: { label: "#1", experiment_id: action.experiment_id } },
    requestRescore: scoring.request,
    patch: vi.fn(),
    datasetId: "dataset",
  });
  return (
    <>
      <button onClick={() => door.seeChanges({ def })}>See changes</button>
      {door.dialog}
      {scoring.dialog}
    </>
  );
}

Harness.propTypes = {
  action: PropTypes.shape({
    experiment_id: PropTypes.string,
  }).isRequired,
};

beforeEach(() => {
  vi.clearAllMocks();
  setLaunchOverrideForTest({
    launch: true,
    madeReal: new Set(["exp.results.evalVersionImpact"]),
  });
  h.post.mockResolvedValue({
    data: { status: true, result: { status: "queued" } },
  });
});
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

function mount(action) {
  h.get.mockResolvedValue({
    data: {
      result: {
        run_version: "v1",
        changes: [],
        would_flip: [],
        version_action: action,
      },
    },
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <Harness action={action} />
      </QueryClientProvider>
    </MemoryRouter>,
  );
  fireEvent.click(screen.getByRole("button", { name: "See changes" }));
}

it.each(["external", "experiment"])(
  "opens real confirmation and submits the selected %s version only after consent",
  async (kind) => {
    mount({
      kind,
      metric_id: "metric",
      experiment_id: kind === "external" ? null : "exp",
      reason: null,
    });
    fireEvent.click(
      await screen.findByRole("button", { name: "Use v3 on #1" }),
    );
    await screen.findByTestId("rescore-confirm");
    expect(h.post).not.toHaveBeenCalled();
    fireEvent.click(
      screen.getByRole("button", { name: "Use v3", exact: true }),
    );
    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(1));
    const [url, body, config] = h.post.mock.calls[0];
    if (kind === "external") {
      expect(url).toBe("/model-hub/experiment-runs/parent/evaluate/");
      expect(body).toEqual({
        run_id: expect.stringMatching(/^[a-f0-9-]{36}$/i),
        evaluator_metric_id: "metric",
        evaluator_version_id: target,
      });
      expect(config).toBeUndefined();
    } else {
      expect(url).toBe("/model-hub/experiments/v2/exp/rerun-cells/");
      expect(body).toEqual({
        source_ids: ["parent"],
        user_eval_metric_ids: ["metric"],
        evaluator_version_ids: { metric: target },
      });
      expect(config).toEqual({
        headers: {
          "Idempotency-Key": expect.stringMatching(/^[a-f0-9-]{36}$/i),
        },
      });
    }
  },
);

it("explains missing stored mappings rather than offering a non-executable action", async () => {
  const reason = "This run did not record executable stored-input mappings.";
  mount({ kind: null, metric_id: "metric", experiment_id: null, reason });
  expect(await screen.findByText(reason)).toBeTruthy();
  expect(screen.queryByRole("button", { name: /^Use v3 on/ })).toBeNull();
  expect(screen.queryByTestId("rescore-confirm")).toBeNull();
  expect(h.post).not.toHaveBeenCalled();
});

it("canceling an external confirmation submits nothing", async () => {
  mount({
    kind: "external",
    metric_id: "metric",
    experiment_id: null,
    reason: null,
  });
  fireEvent.click(await screen.findByRole("button", { name: "Use v3 on #1" }));
  await screen.findByTestId("rescore-confirm");
  fireEvent.click(screen.getByRole("button", { name: "Cancel", exact: true }));
  await waitFor(() =>
    expect(screen.queryByTestId("rescore-confirm")).toBeNull(),
  );
  expect(h.post).not.toHaveBeenCalled();
});
