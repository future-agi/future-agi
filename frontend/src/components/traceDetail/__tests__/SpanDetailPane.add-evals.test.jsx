import React from "react";
import PropTypes from "prop-types";
import { useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import SpanDetailPane from "../SpanDetailPane";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const PROJECT = "88dacaf7-65cd-4afb-812f-ac6d876ce33e";
const SPAN = "fe8b6cc78431db55";
const TRACE_PAGE = `/dashboard/observe/${PROJECT}/trace/ed912ae9faffa07a8696606eebd97cb6?span_id=${SPAN}`;

// One span of the trace detail answer, with an evaluation as
// futureagi/tracer/services/clickhouse/v2/query_builders/trace_detail.py
// writes it into eval_scores.
const entry = {
  observation_span: {
    id: SPAN,
    trace: "ed912ae9-faff-a07a-8696-606eebd97cb6",
    project: PROJECT,
    name: "Support request",
    observation_type: "agent",
  },
  eval_scores: [
    {
      eval_config_id: "5a8c6d51-8a1f-4f6e-9a0e-4b3f1e0d7c22",
      eval_name: "hand-judge",
      output_type: "score",
      template_type: "single",
      score: 100,
      score_label: null,
      score_items: null,
      result: null,
      explanation: "The answer names the parcel.",
      status: "completed",
      error: false,
      skipped: false,
      skipped_reason: null,
      target_type: "span",
    },
  ],
  children: [],
};

// GET /tracer/project/list_project_ids/?project_type=observe
const projectsAnswer = (...ids) => ({
  data: {
    status: true,
    result: {
      projects: ids.map((id) => ({
        id,
        name: "hand-support",
        trace_type: "observe",
      })),
    },
  },
});

let address;
function Address() {
  const location = useLocation();
  address = `${location.pathname}${location.search}`;
  return null;
}

function Pane({ role, ...props }) {
  return (
    <AuthContext.Provider value={{ authenticated: true, user: {}, role }}>
      <Address />
      <SpanDetailPane
        entry={entry}
        projectId={PROJECT}
        onClose={() => {}}
        {...props}
      />
    </AuthContext.Provider>
  );
}
Pane.propTypes = { role: PropTypes.string };

async function openEvals(props) {
  const user = userEvent.setup();
  render(<Pane role="Owner" {...props} />);
  await user.click(screen.getByText("Evals"));
  expect(screen.getByText("hand-judge")).toBeInTheDocument();
  return user;
}

const addEvals = () => screen.queryByText("Add Evals");
const projectRequests = () =>
  axios.get.mock.calls.filter(
    ([url]) => url === endpoints.project.listProjects(),
  );

describe("Trace drawer, tab Evals: Add Evals", () => {
  beforeEach(() => {
    window.history.replaceState(null, "", TRACE_PAGE);
    window.localStorage.clear();
    vi.spyOn(axios, "get").mockResolvedValue(projectsAnswer(PROJECT));
  });
  afterEach(() => vi.restoreAllMocks());

  it("opens the task creator on this span and leads back to the trace", async () => {
    const user = await openEvals();
    const button = await screen.findByRole("button", { name: "Add Evals" });
    expect(screen.queryByText("Coming soon")).toBeNull();
    // The drawer alone leaves no draft behind.
    const drafts = () =>
      Object.keys(window.localStorage).filter((key) =>
        key.startsWith("task-draft-"),
      );
    expect(drafts()).toEqual([]);

    await user.click(button);

    const url = new URL(address, "http://localhost");
    expect(url.pathname).toBe("/dashboard/tasks/create");
    expect(url.searchParams.get("project")).toBe(PROJECT);
    expect(url.searchParams.get("returnTo")).toBe(TRACE_PAGE);
    expect(drafts()).toEqual([`task-draft-${url.searchParams.get("draft")}`]);
    const { values } = JSON.parse(window.localStorage.getItem(drafts()[0]));
    expect(values).toMatchObject({ project: PROJECT, rowType: "spans" });
    expect(values.filters[0]).toMatchObject({
      property: "span_id",
      filterConfig: { filterOp: "equals", filterValue: SPAN },
    });
  });

  it.each([
    ["a viewer", { role: "Viewer" }],
    ["a workspace viewer", { role: "workspace_viewer" }],
    ["a shared, read-only trace", { readOnly: true }],
    ["a trace without a project", { projectId: undefined }],
  ])("shows no button for %s", async (_who, props) => {
    await openEvals(props);
    await waitFor(() => expect(addEvals()).toBeNull());
    expect(screen.queryByText("Coming soon")).toBeNull();
    expect(projectRequests()).toEqual([]);
  });

  // trace_detail.py sends eval_scores: [] for a span without evaluations.
  it.each([
    ["offers it", "Owner", 1],
    ["not to a viewer", "Viewer", 0],
  ])("on a span without evaluations: %s", async (_what, role, buttons) => {
    const user = userEvent.setup();
    render(<Pane role={role} entry={{ ...entry, eval_scores: [] }} />);
    await user.click(screen.getByText("Evals"));
    expect(
      screen.getByText("No evaluations for this span or its children"),
    ).toBeInTheDocument();
    await waitFor(() => expect(projectRequests()).toHaveLength(buttons));
    await waitFor(() =>
      expect(
        screen.queryAllByRole("button", { name: "Add Evals" }),
      ).toHaveLength(buttons),
    );
  });

  it("shows no button when the task creator does not offer the project", async () => {
    axios.get.mockResolvedValue(
      projectsAnswer("07d9714f-c8f4-46ef-82c3-7501aa5ffff7"),
    );
    await openEvals();
    await waitFor(() => expect(projectRequests()).toHaveLength(1));
    await waitFor(() => expect(addEvals()).toBeNull());
    expect(screen.queryByText("Coming soon")).toBeNull();
  });
});
