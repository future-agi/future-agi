import React from "react";
import PropTypes from "prop-types";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  within,
} from "src/utils/test-utils";
import { fDateTimeLocal } from "src/utils/format-time";
import axios from "src/utils/axios";
import TaskLivePreview from "../TaskLivePreview";
import SamplingPolicyEditor from "../SamplingPolicyEditor";
import SavedTaskSelection from "../sampling_selection_summary";
import { defaultSamplingPolicy } from "../samplingPolicyForm";
import { NewTaskValidationSchema } from "../../schema";
import { productionTheme } from "./samplingContrastTestUtils";

const PROJECT = "9b2f0c1e-8d7a-4c3b-9e6f-1a2b3c4d5e6f";
const TRACE = "95d82310-b082-46ac-9846-6e57da40e537";
const STARTED = "2026-11-25T08:21:00Z";
const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
// The app's date format: "25 Nov 2026, 8:21 AM".
const APP_DATE = /^\d{1,2} [A-Z][a-z]{2} \d{4}, \d{1,2}:\d{2} (AM|PM)$/;

const mocks = vi.hoisted(() => {
  const row = {
    trace_id: "95d82310-b082-46ac-9846-6e57da40e537",
    trace: "95d82310-b082-46ac-9846-6e57da40e537",
    id: "f992843a2461d15b",
    input: "The link expired already.",
    project_id: "9b2f0c1e-8d7a-4c3b-9e6f-1a2b3c4d5e6f",
    project_version: null,
    parent_span_id: null,
    observation_type: "agent",
    name: "support_agent",
    start_time: "2026-11-25T08:21:00Z",
  };
  return {
    row,
    // One row loaded into the preview; at least two match the filters.
    list: { rows: [row], total: 2, totalIsLowerBound: true, columns: [] },
    queryClient: { removeQueries: vi.fn(), cancelQueries: vi.fn() },
  };
});

vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  useQueryClient: () => mocks.queryClient,
  useQuery: ({ queryKey }) => ({
    data:
      queryKey[0] === "task-preview-list"
        ? mocks.list
        : queryKey[3] === mocks.row.trace_id
          ? mocks.row
          : undefined,
    isLoading: false,
    isFetching: false,
    isError: false,
  }),
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({
    isSuccess: true,
    data: { name: "Support bot" },
  }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  readQuery: vi.fn(),
  endpoints: { project: { samplingPreview: () => "/sample-preview/" } },
}));
vi.mock("src/sections/evals/utils/evalExecution", () => ({
  executeEvalForRow: vi.fn(),
}));
vi.mock("src/sections/evals/components/DatasetTestMode", () => ({
  JsonValueTree: () => null,
}));
vi.mock("src/sections/evals/components/SpanRowList", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/EvalResultDisplay", () => ({
  default: () => null,
}));

function PreviewHarness() {
  const form = useForm({
    defaultValues: {
      filters: [],
      startDate: null,
      endDate: null,
      rowType: "traces",
      evalsDetails: [],
    },
  });
  return (
    <TaskLivePreview
      control={form.control}
      projectId={PROJECT}
      onTestStateChange={vi.fn()}
    />
  );
}

const showPreview = (mode = "light") =>
  render(<PreviewHarness />, { theme: productionTheme(mode) });

const workspace = () => screen.getByLabelText("Matching row workspace");
// Raw ids, the raw span name and the observation type sit behind Details.
const openDetails = () =>
  fireEvent.click(within(workspace()).getByRole("button", { name: /Details/ }));

beforeEach(() => vi.clearAllMocks());

describe("Matching row field names", () => {
  it("shows human labels instead of snake_case keys", () => {
    showPreview();
    openDetails();
    const pane = within(workspace());
    expect(pane.getByText("Project version")).toBeInTheDocument();
    expect(pane.getByText("Parent span")).toBeInTheDocument();
    expect(pane.getByText("Observation type")).toBeInTheDocument();
    expect(pane.getByText("Start time")).toBeInTheDocument();
    for (const raw of [
      "project_version",
      "parent_span_id",
      "observation_type",
      "start_time",
      "trace_id",
    ]) {
      expect(pane.queryByText(raw)).not.toBeInTheDocument();
    }
  });

  it("keeps raw keys searchable by their label too", async () => {
    showPreview();
    await userEvent.type(
      screen.getByPlaceholderText("Search columns or values..."),
      "parent span",
    );
    expect(within(workspace()).getByText("Parent span")).toBeInTheDocument();
    expect(
      within(workspace()).queryByText("Observation type"),
    ).not.toBeInTheDocument();
  });

  it("hides the raw trace UUID behind a short ID and a copy button", () => {
    showPreview();
    openDetails();
    const pane = workspace();
    expect(pane.textContent).not.toContain(TRACE);
    expect(pane.textContent).not.toMatch(UUID);
    expect(within(pane).getAllByText(TRACE.slice(0, 8)).length).toBeGreaterThan(
      0,
    );
    expect(
      within(pane).getAllByRole("button", { name: /copy full id/i }).length,
    ).toBeGreaterThan(0);
  });
});

describe.each(["light", "dark"])("Matching row values in %s", (mode) => {
  it("render as plain text, not purple links", () => {
    const theme = productionTheme(mode);
    showPreview(mode);
    openDetails();
    const value = within(workspace()).getByText("support_agent");
    const style = getComputedStyle(value);
    const toRgb = (color) => {
      const probe = document.createElement("span");
      probe.style.color = color;
      document.body.appendChild(probe);
      const out = getComputedStyle(probe).color;
      probe.remove();
      return out;
    };
    // The same role in both themes: body text, not the accent. (In dark the
    // accent and body text share a colour, so the accent is checked in light.)
    expect(style.color).toBe(toRgb(theme.palette.text.primary));
    if (mode === "light") {
      expect(style.color).not.toBe(toRgb(theme.palette.primary.main));
    }
    expect(style.cursor).not.toBe("pointer");
    expect(value.closest("a")).toBeNull();
  });
});

describe("Matching row counts", () => {
  it("says plainly what the loaded count and the match count each count", () => {
    showPreview();
    const pane = within(workspace());
    const position = pane.getByText("Row 1 of 1");
    const matchCount = pane.getByText("loaded · at least 2 rows match");
    expect(position).toContainElement(matchCount);
    expect(position.textContent).toBe(
      "Row 1 of 1 loaded · at least 2 rows match",
    );
  });
});

describe("One date format in the task builder", () => {
  it("shows preview dates and the sampling window in the app date format", () => {
    showPreview();
    const shown = within(workspace()).getByText(fDateTimeLocal(STARTED));
    expect(shown.textContent).toMatch(APP_DATE);
  });

  it("writes the fixed window like the rest of the app, in UTC", async () => {
    render(
      <SavedTaskSelection
        task={{
          sampling_policy: {
            ...defaultSamplingPolicy(),
            window: {
              start: "2026-11-24T08:32:10Z",
              end: "2026-11-25T08:32:10Z",
            },
          },
          row_type: "spans",
          run_type: "historical",
          sampling_rate: 50,
          spans_limit: 100,
        }}
      />,
    );
    const box = screen.getByLabelText("Saved data selection");
    expect(box).toHaveTextContent(
      "Fixed window: Nov 24, 2026 08:32 – Nov 25, 2026 08:32 (UTC)",
    );
    const disclosure = within(box).getByText("Exact UTC window");
    await userEvent.click(disclosure);
    expect(disclosure.closest("details")).toHaveAttribute("open");
    expect(box).toHaveTextContent(
      "From Nov 24, 2026, 08:32:10 UTC to Nov 25, 2026, 08:32:10 UTC",
    );
  });
});

const policyFor = (overrides = {}) => ({
  ...defaultSamplingPolicy(),
  sampling_unit: "session",
  default: { target_n: 2 },
  ...overrides,
});

function EditorHarness({ policy }) {
  const form = useForm({
    defaultValues: {
      name: "cohort",
      project: "project-id",
      samplingPolicy: policy,
      evalsDetails: [{ id: "eval" }],
      samplingRate: 50,
      spansLimit: 100,
      rowType: "spans",
      runType: "historical",
      datePreset: "Custom",
      filters: [],
      startDate: "2026-10-01T00:00:00.000Z",
      endDate: "2026-10-02T00:00:00.000Z",
    },
    resolver: zodResolver(NewTaskValidationSchema()),
  });
  return (
    <SamplingPolicyEditor control={form.control} getValues={form.getValues} />
  );
}
EditorHarness.propTypes = { policy: PropTypes.object.isRequired };

// The shipped disclosures use native summary controls; check the actual
// content starts collapsed and becomes visible after activation.
async function expectNativeDisclosure(name) {
  const summary = screen.getByText(name, { selector: "summary" });
  const region = summary.closest("details");
  expect(region).not.toBeNull();
  expect(region.firstElementChild).toBe(summary);
  expect(region).not.toHaveAttribute("open");
  const content = summary.nextElementSibling;
  expect(content).not.toBeVisible();
  await userEvent.click(summary);
  expect(region).toHaveAttribute("open");
  expect(content).toBeVisible();
  return region;
}

describe("Task builder disclosures preserve their collapsed content", () => {
  it("opens Exact UTC window from its summary", async () => {
    render(
      <SavedTaskSelection
        task={{
          sampling_policy: policyFor({
            window: {
              start: "2026-10-01T12:34:56Z",
              end: "2026-10-02T12:34:56Z",
            },
          }),
          row_type: "spans",
          run_type: "historical",
          sampling_rate: 50,
          spans_limit: 100,
        }}
      />,
    );
    const region = await expectNativeDisclosure("Exact UTC window");
    expect(region).toHaveTextContent(/12:34:56 UTC/);
  });

  it("opens Change time window and Evaluation work from their summaries", async () => {
    axios.post.mockResolvedValueOnce({
      data: {
        result: {
          strata: [{ eligible_units: 4, selected_units: 2, selected_rows: 6 }],
          evaluator_count: 1,
          expected_evaluations: 6,
        },
      },
    });
    render(
      <EditorHarness
        policy={policyFor({
          window: {
            start: "2026-10-01T12:00:00Z",
            end: "2026-10-02T12:00:00Z",
          },
        })}
      />,
    );
    const windowRegion = await expectNativeDisclosure("Change time window");
    expect(
      within(windowRegion).getByLabelText("UTC window start"),
    ).toBeVisible();
    await userEvent.click(
      screen.getByRole("button", { name: "Preview sample" }),
    );
    await screen.findByLabelText("Sampling preview summary");
    const workRegion = await expectNativeDisclosure("Evaluation work");
    expect(workRegion).toHaveTextContent("Expected evaluation runs");
  });
});
