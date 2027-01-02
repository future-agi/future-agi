// Traces I already have as a run source: the card previews the match on the
// server, then sends the create body. Nothing is created by the preview.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import { render } from "src/utils/test-utils";
import { endpoints } from "src/utils/axios";
import { ExperimentFormContext } from "../ExperimentFormContext";
import { DEFAULT_TRACES, newRunCard } from "../experimentFormValues";
import { PROMPT_CONFIG_TYPE } from "../constants";
import { experimentBodyOfValues } from "../experimentBody";
import { wireExperimentBody } from "../serverBody";
import LinkedTracesCard from "../LinkedTracesCard";
import { traceRunBody } from "../linkedTracesModel";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: api,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetDatasetColumns: () => ({ data: [] }),
}));

const URL = "/model-hub/datasets/ds-1/trace-runs/";
const PROJECTS = [{ id: "p1", name: "Support bot" }];
const RUN = { id: "run-1", label: "#7", task_kind: "external" };
const EVALS = [
  { id: "m1", name: "Accuracy" },
  { id: "m2", name: "Groundedness" },
];
const AGENT_REFUSED = "An agent evaluation can't score stored outputs.";
const summary = {
  matched: 12,
  unmatched: 2,
  unmatched_span_ids: ["s1", "s2"],
  spans_read: 14,
  duplicates: 1,
};

const tracesCard = () => ({
  ...newRunCard(PROMPT_CONFIG_TYPE.TRACES),
  traces: { ...DEFAULT_TRACES, project_id: "p1" },
});

const state = { form: null, versions: [], picked: "v1" };
function Harness() {
  const form = useForm({
    defaultValues: {
      datasetVersionId: state.picked,
      // The dataset's evaluations the wizard preselected, and one added from
      // the evaluator list, which the dataset does not have.
      userEvalMetrics: [
        { templateId: "t1", datasetEvalId: "m1" },
        { templateId: "t2", datasetEvalId: "m2" },
        { id: "t3", templateId: "t3" },
      ],
      promptConfig: [tracesCard()],
    },
  });
  state.form = form;
  return (
    <ExperimentFormContext.Provider
      value={{ datasetId: "ds-1", savedVersions: state.versions }}
    >
      <LinkedTracesCard
        control={form.control}
        setValue={form.setValue}
        fieldPrefix="promptConfig.0"
        letters={["A"]}
      />
    </ExperimentFormContext.Provider>
  );
}

const open = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <Harness />
    </QueryClientProvider>,
  );
const traceRunCalls = () =>
  api.post.mock.calls.filter(([url]) => String(url) === URL);

/** The dataset's evaluations, as get_evals_list answers. */
const withEvals = () =>
  api.get.mockImplementation((url) =>
    Promise.resolve(
      url === endpoints.project.listProjects()
        ? { data: { result: { projects: PROJECTS } } }
        : url === endpoints.develop.eval.getEvalsList("ds-1")
          ? { data: { result: { evals: EVALS } } }
          : { data: { result: {} } },
    ),
  );
const answers = ({ preview = [], run = [] }) =>
  api.post.mockImplementation(async (url, body) => ({
    data: {
      status: true,
      result: body.preview
        ? { ...summary, scoring: preview }
        : { ...summary, run: RUN, scoring: run },
    },
  }));
const startButton = async () => {
  const start = await screen.findByTestId("linked-start");
  await waitFor(() => expect(start).not.toBeDisabled());
  return start;
};

beforeEach(() => {
  Object.assign(state, { versions: [], picked: "v1" });
  api.get.mockImplementation((url) =>
    Promise.resolve(
      url === endpoints.project.listProjects()
        ? { data: { result: { projects: PROJECTS } } }
        : { data: { result: {} } },
    ),
  );
  api.post.mockImplementation((url, body) =>
    Promise.resolve({
      data: {
        status: true,
        result: body.preview ? summary : { ...summary, run: RUN },
      },
    }),
  );
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("trace run create body", () => {
  it("carries the agreed fields and defaults the match key", () => {
    const body = traceRunBody({
      traces: { ...DEFAULT_TRACES, project_id: "p1", window: "24h" },
      datasetVersionId: "v1",
      evaluatorMetricIds: ["m1"],
      preview: false,
      now: new Date("2026-01-02T00:00:00.000Z"),
    });
    expect(body).toEqual({
      dataset_version_id: "v1",
      project_id: "p1",
      match_key: "example_id",
      window: { start: "2026-01-01T00:00:00.000Z", end: null },
      filters: [],
      evaluator_metric_ids: ["m1"],
      experiment_id: null,
      run_id: null,
      preview: false,
    });
  });
});

describe("Traces I already have card", () => {
  it("previews the match before starting and creates nothing", async () => {
    open();
    await waitFor(() => expect(traceRunCalls()).toHaveLength(1));
    const [, body] = traceRunCalls()[0];
    expect(body).toMatchObject({
      preview: true,
      project_id: "p1",
      dataset_version_id: "v1",
      match_key: "example_id",
    });
    expect(
      await screen.findByText(/12 of 14 traces matched/),
    ).toBeInTheDocument();
    expect(screen.getByTestId("linked-match-line")).toHaveTextContent(
      /2 not matched/,
    );
  });

  it("sends the create body when the person starts the run", async () => {
    open();
    const start = await screen.findByTestId("linked-start");
    await waitFor(() => expect(start).not.toBeDisabled());
    fireEvent.click(start);
    await waitFor(() => expect(traceRunCalls()).toHaveLength(2));
    const [, body] = traceRunCalls()[1];
    expect(body).toMatchObject({
      preview: false,
      project_id: "p1",
      dataset_version_id: "v1",
      match_key: "example_id",
      evaluator_metric_ids: ["m1", "m2"],
    });
    expect(await screen.findByTestId("linked-started")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open run" })).toHaveAttribute(
      "href",
      "/dashboard/develop/ds-1?tab=experiments&run=run-1",
    );
    // The experiment has nothing left to do for the card.
    const { body: create, blocks } = wireExperimentBody(
      experimentBodyOfValues(state.form.getValues(), { datasetId: "ds-1" }),
    );
    expect(create.prompt_config).toEqual([]);
    expect(blocks.map((b) => b.text)).toEqual([
      expect.stringMatching(/already saved as a run of their own/),
    ]);
  });

  it("links the run that each evaluation scores the traces in", async () => {
    withEvals();
    answers({
      run: [
        { metric_id: "m2", error: AGENT_REFUSED },
        { metric_id: "m1", run_id: "run-2" },
      ],
    });
    open();
    fireEvent.click(await startButton());
    const line = await screen.findByTestId("linked-started");
    expect(line).toHaveTextContent(
      "The answers are saved as run #7 (Open run). Each evaluation scores them in a run of its own: Accuracy",
    );
    expect(screen.getByRole("link", { name: "Accuracy" })).toHaveAttribute(
      "href",
      "/dashboard/develop/ds-1?tab=experiments&run=run-2",
    );
    expect(screen.getByTestId("linked-not-scored")).toHaveTextContent(
      `Groundedness: ${AGENT_REFUSED}`,
    );
  });

  it("opens a run in a new tab, so the drawer keeps its draft", async () => {
    withEvals();
    answers({ run: [{ metric_id: "m1", run_id: "run-2" }] });
    const tab = { opener: window };
    const openTab = vi.spyOn(window, "open").mockReturnValue(tab);
    open();
    fireEvent.click(await startButton());
    await screen.findByTestId("linked-started");
    for (const [name, run] of [
      ["Open run", "run-1"],
      ["Accuracy", "run-2"],
    ]) {
      tab.opener = window;
      // fireEvent answers false when the page's own navigation is prevented.
      expect(fireEvent.click(screen.getByRole("link", { name }))).toBe(false);
      expect(openTab).toHaveBeenLastCalledWith(
        expect.stringMatching(
          new RegExp(`/dashboard/develop/ds-1\\?tab=experiments&run=${run}$`),
        ),
        "_blank",
      );
      expect(tab.opener).toBeNull();
    }
    openTab.mockRestore();
  });

  it("says before the start which evaluation can't score a trace", async () => {
    withEvals();
    const refused = (id) => ({ metric_id: id, error: AGENT_REFUSED });
    answers({ preview: [refused("m1"), refused("m2")] });
    open();
    expect(await screen.findAllByTestId("linked-not-scored")).toHaveLength(2);
    expect(screen.getByTestId("linked-start")).toBeDisabled();
    cleanup();

    // One of them can: it alone is worth a run.
    answers({ preview: [refused("m2")] });
    open();
    expect(await screen.findAllByTestId("linked-not-scored")).toHaveLength(1);
    await startButton();
  });

  it("goes on with the same run after a lost answer", async () => {
    open();
    const start = await startButton();
    api.post.mockRejectedValueOnce(new Error("Network Error"));
    fireEvent.click(start);
    await screen.findByText("Network Error");
    fireEvent.click(await startButton());
    await screen.findByTestId("linked-started");
    const [first, second] = traceRunCalls()
      .map(([, body]) => body)
      .filter((body) => !body.preview);
    expect(first.run_id).toMatch(/^[0-9a-f-]{36}$/);
    expect(first.window.end).toBeTruthy();
    expect(second).toEqual(first);
  });

  it("matches on the version with the most rows, not on a newer part of them", async () => {
    Object.assign(state, {
      picked: null,
      versions: [
        { id: "part", item_count: 3, created_at: "2026-01-03T00:00:00Z" },
        { id: "full", item_count: 600, created_at: "2026-01-02T00:00:00Z" },
        { id: "older", item_count: 600, created_at: "2026-01-01T00:00:00Z" },
      ],
    });
    open();
    await waitFor(() => expect(traceRunCalls()).toHaveLength(1));
    expect(traceRunCalls()[0][1].dataset_version_id).toBe("full");
    await waitFor(() =>
      expect(screen.getByTestId("linked-match-line")).toHaveTextContent(
        /rows of Saved version · Jan 2, 2026.*600 examples/,
      ),
    );
  });

  it("shows the server's advice when the traces could not be read", async () => {
    // The shape axios.js rejects with (its customError).
    api.post.mockRejectedValue({
      statusCode: 503,
      code: "service_unavailable",
      message: "Choose a shorter time window or add a filter, then try again.",
    });
    open();
    await waitFor(() =>
      expect(screen.getByTestId("linked-match-line")).toHaveTextContent(
        "Choose a shorter time window or add a filter",
      ),
    );
  });

  it("scores with the dataset evaluations picked on the card", async () => {
    api.get.mockImplementation((url) =>
      Promise.resolve(
        url === endpoints.project.listProjects()
          ? { data: { result: { projects: PROJECTS } } }
          : url === endpoints.develop.eval.getEvalsList("ds-1")
            ? {
                data: {
                  result: {
                    evals: [
                      { id: "m1", name: "Tone" },
                      { id: "m9", name: "Accuracy" },
                    ],
                  },
                },
              }
            : { data: { result: {} } },
      ),
    );
    open();
    fireEvent.mouseDown(await screen.findByLabelText("Evaluations"));
    fireEvent.click(await screen.findByRole("option", { name: "Accuracy" }));
    await waitFor(() =>
      expect(traceRunCalls().at(-1)[1].evaluator_metric_ids).toEqual([
        "m1",
        "m2",
        "m9",
      ]),
    );
  });
});
