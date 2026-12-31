/* eslint-disable react/prop-types */
// "Re-score this eval" with the runs and evaluations the server really lists:
// GET /model-hub/datasets/<id>/results/ of an endpoint and of a prompt
// experiment (results_catalog.project_run and metric_definitions), and what
// rerun-cells answers (rescore_preview.build_native_run_rescore_preview,
// ExperimentRerunCellsV2View). The page used to send `run_ids`, which the
// server refuses, and nothing at all for an endpoint experiment.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { endpoints } from "src/utils/axios";
import { acceptedFields } from "src/api/contracts/strictBody";
import { useRescore } from "../useRescore";
import { newestRuns, rescoreAsk } from "../rescoreTargets";

const state = vi.hoisted(() => ({ post: vi.fn(), notify: vi.fn() }));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { post: state.post },
}));
vi.mock("src/sections/common/ux/toast", async (original) => ({
  ...(await original()),
  notify: state.notify,
}));

const EXPERIMENT = "fa60bc2b-6459-48ac-9e16-786e682d5911";
const METRIC = "a0818736-b319-4c2a-85a5-f1413e69d1f3";
const PIN = "3b17ff1f-37c7-5ade-b882-d4767e7f5b07";
const run = (id, ordinal, fields) => ({
  run_id: id,
  experiment_id: EXPERIMENT,
  ordinal,
  label: `#${ordinal}`,
  status: "completed",
  kind: "execution",
  trials: 1,
  counts: { completed: 4, not_started: 0 },
  progress: { status: "Completed", total: 4, done: 4, scored: 4, errors: 0 },
  completed_at: "2026-12-24T16:51:21.685010Z",
  ...fields,
});
const endpoint = (id, ordinal, config) =>
  run(id, ordinal, {
    task_kind: "external",
    source: "http",
    native_config_id: config,
    output_column_id: `column-${config}`,
  });
const prompt = (id, ordinal, config) => ({
  ...endpoint(id, ordinal, config),
  task_kind: "prompt",
  source: "native",
});
const uploaded = (id, ordinal) =>
  run(id, ordinal, { task_kind: "external", kind: "run", experiment_id: null });

// A built-in evaluation has no saved version, so `version_actions` holds no
// kind; `uem_ids` is empty for an endpoint's runs.
const definition = (runs, { correctable = false, external = false } = {}) => {
  const each = (value) =>
    Object.fromEntries(runs.map((r) => [r.run_id, value(r)]));
  return {
    key: METRIC,
    name: "Short answer",
    kind: "eval",
    output_type: "pass_fail",
    latest_version: null,
    versions: each(() => PIN),
    version_actions: each((r) => ({
      kind: external ? "external" : null,
      metric_id: METRIC,
      experiment_id: r.experiment_id,
      reason: external ? null : "No saved target version is available.",
    })),
    local_metric_ids: each(() => METRIC),
    uem_ids: correctable ? each(() => METRIC) : {},
  };
};

// The answer to `dry_run` (seen on the test installation), and to the send.
const planned = (runs) => ({
  data: {
    status: true,
    result: {
      message: "Dry-run preview; no scores were modified.",
      dry_run: true,
      experiment_id: EXPERIMENT,
      would_change_count: 8,
      plan: {
        cells: 8,
        judge_calls: 8,
        by_model: [{ model: "gpt-4o", calls: 8 }],
        rule_based: 0,
        kept: 0,
        no_call: 0,
        policy_tries: 0,
        runs: runs.map((r) => ({ run_id: r.run_id, label: r.label })),
        skipped: [],
        dataset_version: null,
      },
    },
  },
});
const STARTED = {
  data: {
    status: true,
    result: { message: "Cell rerun has started.", workflow_id: "wf-1" },
  },
};

function Harness({ ask }) {
  const rescore = useRescore({ datasetId: "d1" });
  return (
    <>
      <button type="button" onClick={() => rescore.request(ask)}>
        Re-score this eval…
      </button>
      {rescore.dialog}
    </>
  );
}

const clients = [];
function press(ask) {
  const client = new QueryClient();
  clients.push(client);
  render(
    <ThemeProvider
      theme={createTheme({
        palette: palette("light"),
        customShadows: { drawer: "none" },
      })}
    >
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <Harness ask={ask} />
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Re-score this eval…" }));
}

afterEach(() => {
  clients.splice(0).forEach((client) => client.clear());
  state.post.mockReset();
  state.notify.mockReset();
});

describe("Re-score this eval", () => {
  it.each([
    ["an endpoint experiment", endpoint, {}],
    ["a prompt experiment", prompt, { correctable: true }],
  ])(
    "shows the estimate and re-scores the newest runs of %s",
    async (_, kind, o) => {
      // #1 and #2 are earlier runs of the two configurations.
      const runs = [
        kind("r9", 9, "a"),
        kind("r8", 8, "b"),
        kind("r2", 2, "a"),
        kind("r1", 1, "b"),
      ];
      state.post
        .mockResolvedValueOnce(planned(runs.slice(0, 2)))
        .mockResolvedValueOnce(STARTED);
      press(
        rescoreAsk({ runs: newestRuns(runs), defs: [definition(runs, o)] }),
      );

      const dialog = await screen.findByRole("dialog", {
        name: "Re-score #9 and #8 with Short answer?",
      });
      expect(
        await within(dialog).findByText(/^8 judge calls at gpt-4o/),
      ).toBeInTheDocument();
      expect(
        within(dialog).getByText(
          "Outputs stay as they are. Short answer scores the outputs of #9 and #8 again in new runs; #9 and #8 keep their scores.",
        ),
      ).toBeInTheDocument();
      fireEvent.click(within(dialog).getByRole("button", { name: "Re-score" }));

      await waitFor(() => expect(state.post).toHaveBeenCalledTimes(2));
      const [count, send] = state.post.mock.calls;
      const url = endpoints.develop.experiment.reRunExperimentCell(EXPERIMENT);
      const body = { user_eval_metric_ids: [METRIC], source_ids: ["r9", "r8"] };
      expect(count).toEqual([url, { ...body, dry_run: true }]);
      expect(send.slice(0, 2)).toEqual([url, body]);
      expect(send[2].headers["Idempotency-Key"]).toBeTruthy();
      // The server refuses any field its serializer does not list.
      const taken = acceptedFields("ExperimentRerunCells");
      expect(taken).toContain("source_ids");
      [count[1], send[1]].forEach((sent) =>
        expect(Object.keys(sent).filter((key) => !taken.includes(key))).toEqual(
          [],
        ),
      );
    },
  );

  it("names the picked rows as cells of the run's own output", async () => {
    state.post.mockReturnValue(new Promise(() => {}));
    const runs = [endpoint("r9", 9, "a")];
    press(rescoreAsk({ runs, defs: [definition(runs)], rowIds: ["e1", "e2"] }));

    await waitFor(() => expect(state.post).toHaveBeenCalledTimes(1));
    const cell = { column_id: "column-a", run_id: "r9" };
    expect(state.post.mock.calls[0][1]).toEqual({
      user_eval_metric_ids: [METRIC],
      cells: [
        { ...cell, example_id: "e1" },
        { ...cell, example_id: "e2" },
      ],
      dry_run: true,
    });
  });

  it("scores an uploaded run through its own route, after Confirm only", async () => {
    state.post.mockResolvedValue({
      data: { status: true, result: { run_id: "child", status: "queued" } },
    });
    const runs = [uploaded("u1", 4)];
    press(rescoreAsk({ runs, defs: [definition(runs, { external: true })] }));

    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText(
        "Judge calls can't be counted before this starts.",
      ),
    ).toBeInTheDocument();
    expect(state.post).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Re-score" }));

    await waitFor(() => expect(state.post).toHaveBeenCalledTimes(1));
    const [url, body] = state.post.mock.calls[0];
    expect(url).toBe("/model-hub/experiment-runs/u1/evaluate/");
    expect(body).toEqual({
      run_id: expect.any(String),
      evaluator_metric_id: METRIC,
      evaluator_version_id: PIN,
    });
  });

  it.each([
    [
      "still running",
      [{ ...endpoint("r9", 9, "a"), status: "running", completed_at: null }],
      {},
      "Wait until #9 has finished, then re-score it.",
    ],
    [
      "with several tries per row",
      [{ ...prompt("r9", 9, "a"), trials: 3 }],
      {},
      "#9 ran every row 3 times. Only runs with one try per row can be re-scored.",
    ],
    [
      "uploaded and scored elsewhere",
      [uploaded("u1", 4)],
      {},
      "No saved target version is available.",
    ],
  ])("says why a run %s can't be re-scored", (_, runs, o, reason) => {
    press(rescoreAsk({ runs, defs: [definition(runs, o)] }));

    expect(state.notify).toHaveBeenCalledWith(
      reason,
      expect.objectContaining({ variant: "info" }),
    );
    expect(state.post).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("answers the click when no run has the evaluation", () => {
    const runs = [endpoint("r9", 9, "a")];
    press(rescoreAsk({ runs, defs: [definition([])] }));

    expect(state.notify).toHaveBeenCalledWith(
      "Short answer has no scores on these runs, so there is nothing to re-score.",
      expect.objectContaining({ variant: "info" }),
    );
  });
});
