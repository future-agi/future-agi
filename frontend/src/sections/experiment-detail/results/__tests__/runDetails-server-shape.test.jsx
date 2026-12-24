/* eslint-disable react/prop-types */
// Run details and the row panel's output card, from the run and evaluator the
// results read really sends (results_catalog.project_run, recorded_target and
// metric_definitions; test_experiment_results_page_values.py proves the
// target): the page read other names, so every run was "not latest" with an
// empty version, an id stood for the evaluator's version, and the prompt and
// the links that open it never showed.
import React from "react";
import { useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Runs/RunChip", () => ({
  default: ({ run }) => <span>{run.label}</span>,
}));
const configs = vi.hoisted(() => ({ current: null }));
// The link reads the evaluator's versions from the server.
vi.mock("src/sections/common/EvalHandoffs/OpenInEvalsLink", () => ({
  default: () => null,
}));
vi.mock("../RunSourceBlock", () => ({
  default: () => null,
  useRunWithConfig: (run) => ({ full: { ...run, config: configs.current } }),
}));

import EvalDetailsDialog from "../EvalDetailsDialog";
import RunDetailsPopover from "../RunDetailsPopover";
import OutputCard from "../drawer/OutputCard";

const RUN_ID = "061d3901-f278-4763-8199-922b7248e132";
const VERSION = "ba1abac7-808f-499c-aa4f-7b7dd031264a";
const PROMPT = "5e1d3901-f278-4763-8199-922b7248e133";
const GRAPH = "6e1d3901-f278-4763-8199-922b7248e134";
const GRAPH_VERSION = "7e1d3901-f278-4763-8199-922b7248e135";

const serverRun = (more) => ({
  run_id: RUN_ID,
  dataset_id: "fa20d99c-2c03-493a-b46b-e904de42f120",
  experiment_id: "0a20d99c-2c03-493a-b46b-e904de42f121",
  experiment_name: "Ticket triage",
  dataset_version_id: "1a20d99c-2c03-493a-b46b-e904de42f122",
  dataset_version: {
    id: "1a20d99c-2c03-493a-b46b-e904de42f122",
    content_hash: "c0ffee",
  },
  ordinal: 3,
  label: "#3",
  name: "Reply A",
  status: "completed",
  task_kind: "prompt",
  kind: "execution",
  source: "native",
  trials: 1,
  concurrency: 10,
  progress: { status: "Completed", unit: "examples", total: 2, done: 2 },
  recorded_target: null,
  created_at: "2026-12-24T09:00:00Z",
  ...more,
});
const PROMPT_RUN = serverRun({
  recorded_target: {
    target_type: "prompt",
    target: {
      prompt_id: PROMPT,
      prompt_name: "Support reply",
      prompt_version_id: VERSION,
      prompt_version_name: "v3",
      model: "gpt-4o-mini",
      model_params: { temperature: 0.2 },
    },
  },
});
const AGENT_RUN = serverRun({
  task_kind: "graph",
  recorded_target: {
    target_type: "agent",
    target: {
      graph_id: GRAPH,
      graph_name: "Support agent",
      version_id: GRAPH_VERSION,
      version_name: "v2",
    },
  },
});
const metric = (name, more) => ({
  key: name,
  name,
  runs: [RUN_ID],
  versions: { [RUN_ID]: VERSION },
  version_labels: { [RUN_ID]: "v4" },
  higher_is_better: true,
  pass_threshold: 0.7,
  ...more,
});

const Here = () => {
  const { pathname, search, state } = useLocation();
  return (
    <output data-testid="here">
      {JSON.stringify({ to: pathname + search, state })}
    </output>
  );
};
const here = () => JSON.parse(screen.getByTestId("here").textContent);

const details = (run, metrics) =>
  render(
    <>
      <RunDetailsPopover
        anchorEl={document.body}
        onClose={() => {}}
        run={run}
        metrics={metrics}
      />
      <Here />
    </>,
  );

beforeEach(() => {
  // sanitize_config: the model by name, never an id.
  configs.current = {
    model: { name: "gpt-4o-mini", params: { temperature: 0.2 } },
  };
});
afterEach(cleanup);

describe("run details", () => {
  it("say nothing about the dataset version when the read has no number", () => {
    details(PROMPT_RUN);
    expect(screen.queryByText("not latest")).toBeNull();
    expect(screen.queryByText("v")).toBeNull();
    // Neither which rows ran: only how many.
    expect(screen.queryByText("All rows")).toBeNull();
    expect(screen.getByText("2 rows")).toBeInTheDocument();
  });

  it("show each evaluator's version and rule, never its id", () => {
    details(PROMPT_RUN, [
      metric("Quality"),
      metric("Toxicity", { higher_is_better: false, pass_threshold: 0.2 }),
      // A pin saved without a version number is labelled with its id.
      metric("Tone", {
        version_labels: { [RUN_ID]: VERSION },
        pass_threshold: null,
      }),
      // No declared direction: sent with its threshold, but it has no rule.
      metric("Style", {
        version_labels: { [RUN_ID]: "v7" },
        higher_is_better: null,
        pass_threshold: 0.5,
      }),
    ]);
    expect(screen.getByText("v4 · pass ≥ 0.7")).toBeInTheDocument();
    expect(screen.getByText("v4 · pass ≤ 0.2")).toBeInTheDocument();
    expect(screen.getByText("v7")).toBeInTheDocument();
    expect(screen.getByText("Tone")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain(VERSION);
  });

  it("name the prompt version, its model and settings, and open it", () => {
    details(PROMPT_RUN);
    expect(screen.getByText("Support reply v3")).toBeInTheDocument();
    expect(screen.getByText("gpt-4o-mini")).toBeInTheDocument();
    expect(screen.getByText("temperature 0.2")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Open in Prompts" }));
    expect(here()).toEqual({
      to: `/dashboard/workbench/create/${PROMPT}?tab=Playground&version=v3`,
      state: {
        prefillModel: "gpt-4o-mini",
        prefillParams: { temperature: 0.2 },
      },
    });
  });

  it("name the agent version and open it", () => {
    configs.current = { agent: { id: GRAPH, version_id: GRAPH_VERSION } };
    details(AGENT_RUN);
    expect(screen.getByText("Support agent · v2")).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Open in Agent Playground" }),
    );
    expect(here().to).toBe(
      `/dashboard/agents/playground/${GRAPH}/build?version=${GRAPH_VERSION}`,
    );
  });

  it("leave out the target and the origin of an uploaded run", () => {
    // The read sends no source for an uploaded run.
    details(
      serverRun({
        task_kind: "external",
        kind: "run",
        source: undefined,
        concurrency: null,
      }),
    );
    expect(screen.getByText("Run params")).toBeInTheDocument();
    expect(screen.queryByText("Target")).toBeNull();
    expect(screen.queryByText(/Created from/)).toBeNull();
  });

  it("keep the origin of an endpoint run, which was made here", () => {
    details(serverRun({ task_kind: "external", source: "http" }));
    expect(screen.getByText("Created from the app")).toBeInTheDocument();
  });

  it("name no prompt when the read names none", () => {
    // A run that scored again the answers of an earlier prompt version.
    details(serverRun({ kind: "evaluation", recorded_target: null }));
    expect(screen.getByText("Run params")).toBeInTheDocument();
    expect(screen.queryByText("Target")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Open in Prompts" }),
    ).toBeNull();
  });
});

describe("eval details, from the column's menu", () => {
  const evalDetails = (more) =>
    render(
      <EvalDetailsDialog
        def={metric("Quality", {
          output_type: "score",
          latest_version: "v5",
          versions_differ: false,
          ...more,
        })}
        runsById={{ [RUN_ID]: PROMPT_RUN }}
        colors={{}}
        onClose={() => {}}
      />,
    );

  it("name the versions, never their ids", () => {
    evalDetails();
    expect(screen.getByText("v5")).toBeInTheDocument();
    expect(screen.getByText("v4")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain(VERSION);
    cleanup();
    evalDetails({ version_labels: { [RUN_ID]: VERSION } });
    expect(document.body.textContent).not.toContain(VERSION);
  });

  it("state the direction and the pass mark the evaluator declares", () => {
    evalDetails();
    expect(screen.getByText("Higher is better")).toBeInTheDocument();
    expect(screen.getByText("≥ 0.7")).toBeInTheDocument();
    cleanup();
    evalDetails({ higher_is_better: false, pass_threshold: 0.2 });
    expect(screen.getByText("Lower is better")).toBeInTheDocument();
    expect(screen.getByText("≤ 0.2")).toBeInTheDocument();
    cleanup();
    evalDetails({ higher_is_better: null, pass_threshold: 0.5 });
    expect(screen.queryByText("Direction")).toBeNull();
    expect(screen.getByText("None set")).toBeInTheDocument();
  });
});

describe("the output card of the row panel", () => {
  const card = (run) =>
    render(
      <>
        <OutputCard
          run={run}
          trial={1}
          mode="raw"
          row={{ inputs: { question: "Where is my order?" }, metadata: {} }}
          result={{
            status: "completed",
            output: "On its way.",
            trials_detail: [
              {
                trial_number: 1,
                status: "completed",
                output: "On its way.",
                latency_ms: 1250,
                cost: 0.012,
                tokens: 1234,
              },
            ],
          }}
        />
        <Here />
      </>,
    );

  it("shows the tokens and opens the prompt with the row", () => {
    card(PROMPT_RUN);
    expect(screen.getByText("1,234")).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Open in Prompts with this row" }),
    );
    expect(here()).toEqual({
      to: `/dashboard/workbench/create/${PROMPT}?tab=Playground&version=v3`,
      state: {
        prefillVariables: { question: "Where is my order?" },
        prefillModel: "gpt-4o-mini",
        prefillParams: { temperature: 0.2 },
      },
    });
  });

  it("opens the agent version the run ran", () => {
    card(AGENT_RUN);
    fireEvent.click(
      screen.getByRole("button", { name: "Open in Agent Playground" }),
    );
    expect(here().to).toBe(
      `/dashboard/agents/playground/${GRAPH}/build?version=${GRAPH_VERSION}`,
    );
  });
});
