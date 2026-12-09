import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { useEvalVersionDoor } from "../results/headers/useEvalVersionDoor";
import ResultGroupHeader from "../results/headers/ResultGroupHeader";
import EvalVersionChangesDialog from "../results/headers/EvalVersionChangesDialog";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  rescore: vi.fn(),
  patch: vi.fn(),
}));
vi.mock("src/utils/axios", async (original) => {
  const actual = await original();
  return {
    ...actual,
    default: { ...actual.default, get: h.get, post: h.post },
  };
});
// The lead claims this served preview path separately from the surface.
// Offer only that path here; keep the actual route-offering and API builders.
vi.mock("src/launch/absentPathGuard", async (original) => {
  const actual = await original();
  return {
    ...actual,
    absentTemplateOf: (url, ...args) =>
      url ===
      "/model-hub/eval-templates/{template_id}/versions/{version}/preview/"
        ? null
        : actual.absentTemplateOf(url, ...args),
  };
});
vi.mock("notistack", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const def = {
  key: "accuracy",
  name: "Accuracy",
  template_id: "template-a",
  versions: { "run-a": "version-a" },
  version_labels: { "run-a": "v1" },
  latest_version: "v2",
  latest_version_id: "version-b",
  outdated_runs: ["run-a"],
  local_metric_ids: { "run-a": "metric-a" },
  version_actions: {
    "run-a": {
      kind: "experiment",
      metric_id: "metric-a",
      experiment_id: "experiment-a",
    },
  },
};
const runs = { "run-a": { label: "First run", experiment_id: "experiment-a" } };
const group = {
  key: def.key,
  kind: "eval",
  name: def.name,
  def,
  versions: def.version_labels,
  latestVersion: def.latest_version,
  runLabels: { "run-a": "First run" },
  menuItems: [],
};
const input = {
  runsById: runs,
  requestRescore: h.rescore,
  patch: h.patch,
  datasetId: "dataset-a",
};
const launch = (claimed, showUnreleased = true) =>
  setLaunchOverrideForTest({
    launch: true,
    experimentsBasic: true,
    showUnreleased,
    madeReal: new Set(claimed ? ["exp.results.evalVersionImpact"] : []),
  });
let client;
function Wrapper({ children }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
Wrapper.propTypes = { children: PropTypes.node };
function Host() {
  const door = useEvalVersionDoor(input);
  return (
    <>
      <ResultGroupHeader
        group={{
          ...group,
          onSeeChanges: door.seeChanges
            ? () => door.seeChanges(group)
            : undefined,
        }}
      />
      {door.dialog}
    </>
  );
}
beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  h.get.mockResolvedValue({
    data: {
      result: {
        run_version: "v1",
        run_label: "First run",
        changes: [],
        would_flip: [],
        version_action: def.version_actions["run-a"],
      },
    },
  });
  h.post.mockResolvedValue({ data: { result: {} } });
  launch(false);
});
afterEach(() => {
  cleanup();
  client.clear();
  setLaunchOverrideForTest(null);
});

describe("evaluation version launch gates", () => {
  it.each([false, true])(
    "hides an unclaimed drift control with unreleased visibility %s without requests",
    (showUnreleased) => {
      launch(false, showUnreleased);
      render(<Host />, { wrapper: Wrapper });
      expect(screen.queryByTestId("eval-version-drift")).toBeNull();
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(h.get).not.toHaveBeenCalled();
      expect(h.post).not.toHaveBeenCalled();
      expect(screen.getByText("Accuracy")).toBeVisible();
      expect(screen.getByText("v1")).toBeVisible();
    },
  );

  it("hides an unclaimed header control even when a caller supplies its action", () => {
    const onSeeChanges = vi.fn();
    render(<ResultGroupHeader group={{ ...group, onSeeChanges }} />);
    expect(screen.queryByTestId("eval-version-drift")).toBeNull();
    expect(onSeeChanges).not.toHaveBeenCalled();
  });

  it("does not expose unclaimed version actions from the hook", () => {
    const { result } = renderHook(() => useEvalVersionDoor(input), {
      wrapper: Wrapper,
    });
    expect(result.current.seeChanges).toBeUndefined();
    expect(result.current.rescoreOn).toBeUndefined();
    expect(result.current.compareAnyway).toBeUndefined();
    expect(result.current.dialog).toBeNull();
    expect(h.get).not.toHaveBeenCalled();
    expect(h.post).not.toHaveBeenCalled();
    expect(h.rescore).not.toHaveBeenCalled();
    expect(h.patch).not.toHaveBeenCalled();
  });

  it("does not mount an unclaimed preview child even when passed open", () => {
    render(
      <EvalVersionChangesDialog
        open
        def={def}
        runs={[{ runId: "run-a", label: "First run", version: "v1" }]}
        onClose={vi.fn()}
      />,
      { wrapper: Wrapper },
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(h.get).not.toHaveBeenCalled();
    expect(h.post).not.toHaveBeenCalled();
  });

  it("renders a claimed drift control and reads the real preview path", async () => {
    launch(true);
    render(<Host />, { wrapper: Wrapper });
    fireEvent.click(screen.getByTestId("eval-version-drift"));
    expect(await screen.findByTestId("eval-version-diff")).toBeVisible();
    expect(h.get).toHaveBeenCalledExactlyOnceWith(
      "/model-hub/eval-templates/template-a/versions/v2/preview/",
      { params: { run_id: "run-a", metric_id: "metric-a" } },
    );
    expect(h.post).not.toHaveBeenCalled();
    fireEvent.click(
      screen.getByRole("button", { name: "Use v2 on First run" }),
    );
    expect(h.rescore).toHaveBeenCalledTimes(1);
    expect(h.rescore.mock.calls[0][0].posts).toEqual([
      {
        url: "/model-hub/experiments/v2/experiment-a/rerun-cells/",
        body: {
          user_eval_metric_ids: ["metric-a"],
          source_ids: ["run-a"],
          evaluator_version_ids: { "metric-a": "version-b" },
        },
        headers: { "Idempotency-Key": expect.any(String) },
      },
    ]);
    expect(h.post).not.toHaveBeenCalled();
  });

  it("pins a claimed version through the real saved evaluation path", async () => {
    launch(true);
    render(<Host />, { wrapper: Wrapper });
    fireEvent.click(screen.getByTestId("eval-version-drift"));
    await screen.findByTestId("eval-version-diff");
    fireEvent.click(screen.getByRole("button", { name: /Use v2 in new runs/ }));
    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(1));
    expect(h.post.mock.calls[0]).toEqual([
      "/model-hub/develops/dataset-a/edit_and_run_user_eval/metric-a/",
      {
        experiment_id: "experiment-a",
        run: false,
        pinned_version_id: "version-b",
        config: {},
      },
    ]);
  });

  it("rejects retained callbacks after the surface becomes unclaimed", () => {
    launch(true);
    const { result, rerender } = renderHook(() => useEvalVersionDoor(input), {
      wrapper: Wrapper,
    });
    const retained = result.current;
    launch(false);
    rerender();
    act(() => {
      retained.seeChanges(group);
      retained.rescoreOn(group, "run-a", "v2");
      retained.compareAnyway();
    });
    expect(result.current.dialog).toBeNull();
    expect(h.get).not.toHaveBeenCalled();
    expect(h.post).not.toHaveBeenCalled();
    expect(h.rescore).not.toHaveBeenCalled();
    expect(h.patch).not.toHaveBeenCalled();
  });
});
