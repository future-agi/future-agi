import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const h = vi.hoisted(() => ({
  start: vi.fn(),
  save: vi.fn(),
  enable: vi.fn(),
  preview: { data: undefined },
  snack: vi.fn(),
  environments: { data: [] },
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: (...a) => h.snack(...a) }));
vi.mock("../../../api/configApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useStartSetupPreview: () => ({ mutateAsync: h.start, isPending: false }),
  useSetupPreview: () => h.preview,
  useSaveTopicsConfig: () => ({ mutateAsync: h.save, isPending: false }),
  useEnableTopics: () => ({ mutateAsync: h.enable, isPending: false }),
  useProjectEnvironments: () => h.environments,
}));

import SetupTopics from "../SetupTopics";
import {
  PREVIEW_PATIENCE_MS,
  setupFound,
  setupWeek,
  topicCount,
} from "../setupModel";

const theme = createTheme({ palette: palette("light"), typography });
const outcomes = (resolved, unresolved) => ({
  resolved,
  partial: 0,
  escalated: 0,
  unresolved,
});
const want = (name, sessions, resolved) => ({
  lens: "want",
  name,
  sessions,
  outcomes: outcomes(resolved, sessions - resolved),
});
const CONFIG = {
  unit: "sessions",
  unit_label: { one: "session", many: "sessions" },
};
const PREVIEW = {
  status: "done",
  sampled: 500,
  topics: [
    want("Other", 40, 20),
    want("Refunds", 260, 130),
    want("Billing", 200, 180),
    { lens: "short", name: "Wrong answer", sessions: 90, outcomes: null },
  ],
  first_finding: {
    lens: "want",
    name: "Refunds",
    sessions: 260,
    share: 0.52,
    text: "Refunds: half end unresolved in this sample.",
  },
  daily: [5, 10, 10, 10, 10, 10, 10, 10].map((sessions, i) => ({
    date: `2026-12-0${i + 1}`,
    sessions,
  })),
  estimate: { credits_per_week: 12.3, credits_30_days: 49.5 },
};

function setup(canWrite = true, config = CONFIG) {
  render(
    <MemoryRouter>
      <ThemeProvider theme={theme}>
        <SetupTopics projectId="p1" config={config} canWrite={canWrite} />
      </ThemeProvider>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  h.preview = { data: PREVIEW };
  h.environments = { data: [] };
  h.start.mockResolvedValue({ preview_id: "pv1" });
  h.save.mockImplementation(async (body) => body);
  h.enable.mockResolvedValue({ status: "backfilling" });
});

describe("Setting Topics up", () => {
  it("shows what Topics would find on a sample, with the first finding", async () => {
    setup();
    expect(screen.getByText("Topics")).toBeVisible();
    expect(
      screen.getByText("What users want, where your AI falls short."),
    ).toBeVisible();
    await waitFor(() =>
      expect(h.start).toHaveBeenCalledWith({ project_id: "p1" }),
    );
    expect(await screen.findByText("Preview: What users want")).toBeVisible();
    expect(
      screen.getByText("Refunds: half end unresolved in this sample."),
    ).toBeVisible();
    // 12.3 of the server's credits of $0.01.
    expect(screen.getByText("~$0.13 a week")).toBeVisible();
    expect(screen.getByText("Reads every session")).toBeVisible();
    expect(screen.getByText("Groups them into topics")).toBeVisible();
    expect(screen.getByText("Shows how each ends")).toBeVisible();
  });

  it("says a preview read without a model judges nothing", async () => {
    const unclear = (name, sessions) => ({
      ...want(name, sessions, 0),
      outcomes: { unresolved: 3 },
    });
    h.preview = {
      data: {
        ...PREVIEW,
        judged: false,
        topics: [unclear("refund · order", 260), unclear("billing", 200)],
      },
    };
    setup();
    expect(await screen.findByText("Preview: What users want")).toBeVisible();
    // No share resolved, no colours and no warning: only how many.
    expect(screen.queryByText(PREVIEW.first_finding.text)).toBeNull();
    expect(screen.queryByText(/%/)).toBeNull();
    expect(
      screen.queryByRole("button", { name: "What the colours mean" }),
    ).toBeNull();
    expect(screen.getByText("260")).toBeVisible();
    expect(
      screen.getByText(/How each one ended is not judged here/),
    ).toBeVisible();
    // How endings look is shown on an example, marked as one.
    expect(screen.getAllByText("Example")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Set up Topics" }));
    fireEvent.click(
      screen.getByRole("button", { name: "Next: preview topics" }),
    );
    expect(
      await screen.findByText(/How each one ended is not judged here/),
    ).toBeVisible();
  });

  it("walks what is read, the preview and Turn on, sorting the sample first", async () => {
    setup();
    await waitFor(() => expect(h.start).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "Set up Topics" }));
    const read = "Sessions from all environments · 70 in the last 7 days";
    expect(screen.getAllByText(read)[0]).toBeVisible();
    fireEvent.click(
      screen.getByRole("button", { name: "Next: preview topics" }),
    );
    expect(screen.getByText("3 topics · 500 sessions")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Next: turn on" }));
    expect(screen.getByText("Found 3 topics in a sample of 500")).toBeVisible();
    // Basic costs nothing; AI-assisted shows what it costs.
    expect(screen.queryByText("to sort the last 30 days")).toBeNull();
    fireEvent.click(screen.getByRole("radio", { name: "AI-assisted" }));
    expect(screen.getByText("to sort the last 30 days")).toBeVisible();
    expect(screen.getByText("~$0.50")).toBeVisible();
    fireEvent.click(screen.getByRole("radio", { name: "Basic" }));
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(h.enable).toHaveBeenCalled());
    expect(h.save).toHaveBeenCalledWith({
      project_id: "p1",
      reading_mode: "basic",
    });
    expect(h.enable).toHaveBeenCalledWith({
      project_id: "p1",
      confirm: true,
      preview_id: "pv1",
    });
  });

  // setup.js step 1: Change offers Read and an Environment menu.
  it("picks what to read from a menu of the project's environments", async () => {
    h.environments = {
      data: [
        { value: "production", count: 900 },
        { value: "staging", count: 40 },
      ],
    };
    setup();
    await waitFor(() => expect(h.start).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "Set up Topics" }));
    fireEvent.click(screen.getByRole("button", { name: "Change" }));
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /^Environment/ }));
    expect(
      screen.getByRole("option", { name: "All environments" }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("option", { name: "production" }));
    fireEvent.click(
      screen.getByRole("button", { name: "Next: preview topics" }),
    );
    await waitFor(() =>
      expect(h.save).toHaveBeenCalledWith({
        project_id: "p1",
        unit: "sessions",
        environment: "production",
      }),
    );
  });

  it("keeps the reading a project had when it is turned on again", async () => {
    render(
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <SetupTopics
            projectId="p1"
            config={{ ...CONFIG, reading_mode: "model" }}
            canWrite
          />
        </ThemeProvider>
      </MemoryRouter>,
    );
    await waitFor(() => expect(h.start).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "Set up Topics" }));
    fireEvent.click(
      screen.getByRole("button", { name: "Next: preview topics" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Next: turn on" }));
    expect(screen.getByRole("radio", { name: "AI-assisted" })).toBeChecked();
    // Consent was given when it was first picked.
    expect(
      screen.queryByLabelText("I understand that model calls use AI credits."),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(h.enable).toHaveBeenCalled());
    // Confirmed as it was, never switched to Basic.
    expect(h.save).toHaveBeenCalledWith({
      project_id: "p1",
      reading_mode: "model",
    });
  });

  it("tells the model what the agent does when Topics is turned on", async () => {
    setup();
    await waitFor(() => expect(h.start).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "Set up Topics" }));
    fireEvent.click(
      screen.getByRole("button", { name: "Next: preview topics" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Next: turn on" }));
    // Basic reads with no model: nothing to tell.
    expect(screen.queryByLabelText(/What your agent does/)).toBeNull();
    fireEvent.click(screen.getByRole("radio", { name: "AI-assisted" }));
    fireEvent.click(
      screen.getByLabelText("I understand that model calls use AI credits."),
    );
    fireEvent.change(screen.getByLabelText(/What your agent does/), {
      target: { value: " Helps people write code. " },
    });
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(h.enable).toHaveBeenCalled());
    expect(h.save).toHaveBeenCalledWith({
      project_id: "p1",
      reading_mode: "model",
      agent_description: "Helps people write code.",
    });
  });

  // A Turn on the managed models refused went back off: the page says why
  // and turns it on with Basic reading.
  it("says why the last Turn on went back off, and offers Basic", async () => {
    setup(true, {
      ...CONFIG,
      status: "off",
      reading_mode: "model",
      paused_reason: "no_model",
    });
    await waitFor(() => expect(h.start).toHaveBeenCalled());
    expect(
      screen.getByText(/AI-assisted reading needs Future AGI's managed models/),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Turn on with Basic" }));
    fireEvent.click(
      screen.getByRole("button", { name: "Next: preview topics" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Next: turn on" }));
    expect(screen.getByRole("radio", { name: "Basic" })).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(h.enable).toHaveBeenCalled());
    expect(h.save).toHaveBeenCalledWith({
      project_id: "p1",
      reading_mode: "basic",
    });
  });

  // The preview is optional: one still reading never holds Turn on back.
  it("lets Turn on go ahead without a preview still reading after 30s", async () => {
    vi.useFakeTimers();
    try {
      h.preview = { data: { status: "running" } };
      setup();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(h.start).toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: "Set up Topics" }));
      fireEvent.click(
        screen.getByRole("button", { name: "Next: preview topics" }),
      );
      const next = screen.getByRole("button", { name: "Next: turn on" });
      expect(next).toBeDisabled();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(PREVIEW_PATIENCE_MS);
      });
      expect(next).toBeEnabled();
      expect(screen.getByText(/The preview is optional/)).toBeVisible();
    } finally {
      vi.useRealTimers();
    }
  });

  it("picks Basic when the models already refused the preview", async () => {
    h.preview = {
      data: {
        status: "failed",
        error_code: "no_model",
        error:
          "The preview needs a model, and this deployment can't reach one.",
      },
    };
    setup(true, { ...CONFIG, reading_mode: "model" });
    await waitFor(() => expect(h.start).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "Set up Topics" }));
    fireEvent.click(
      screen.getByRole("button", { name: "Next: preview topics" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Next: turn on" }));
    expect(screen.getByRole("radio", { name: "Basic" })).toBeChecked();
  });

  it("turns Topics on with Basic in one click when AI-assisted is refused", async () => {
    h.enable.mockRejectedValueOnce(
      new Error("Insights couldn't use Future AGI's managed models."),
    );
    setup(true, { ...CONFIG, reading_mode: "model" });
    await waitFor(() => expect(h.start).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "Set up Topics" }));
    fireEvent.click(
      screen.getByRole("button", { name: "Next: preview topics" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Next: turn on" }));
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Turn on with Basic" }),
    );
    await waitFor(() => expect(h.enable).toHaveBeenCalledTimes(2));
    expect(h.save).toHaveBeenLastCalledWith({
      project_id: "p1",
      reading_mode: "basic",
    });
    expect(screen.getByRole("radio", { name: "Basic" })).toBeChecked();
  });

  it("says when the sample could not be read, with a retry, and still explains Topics", async () => {
    h.preview = { data: { status: "failed" } };
    setup();
    expect(
      await screen.findByText(
        "Couldn't read a sample of your sessions right now. You can still set up Topics.",
      ),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(h.start).toHaveBeenCalledTimes(2));
    // The cards draw the design's example rather than nothing.
    expect(screen.getByText("Wanted: order status")).toBeVisible();
    expect(screen.getByText("Refunds")).toBeVisible();
    expect(screen.getAllByText("Example")).toHaveLength(3);
    expect(screen.queryByText("Run report")).toBeNull();
  });

  // No model can read the sample on this install: retrying can't help.
  it("says why the models can't read the sample, with no retry", async () => {
    h.preview = {
      data: {
        status: "failed",
        error_code: "no_model",
        error:
          "The preview needs a model, and this deployment can't reach one.",
      },
    };
    setup();
    expect(
      await screen.findByText(
        "The preview needs a model, and this deployment can't reach one. You can still set up Topics with Basic reading.",
      ),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("says no credits are billed when the deployment bills none", async () => {
    h.preview = {
      data: {
        ...PREVIEW,
        estimate: { credits_per_week: null, credits_30_days: null },
      },
    };
    setup();
    expect(
      await screen.findByText("Not billed on this deployment"),
    ).toBeVisible();
    expect(screen.queryByText(/\$.* a week/)).toBeNull();
  });

  it("says no credits are billed though the sample preview failed", async () => {
    h.preview = { data: { status: "failed" } };
    setup(true, { ...CONFIG, credits: { billed: false } });
    expect(
      await screen.findByText("Not billed on this deployment"),
    ).toBeVisible();
  });

  it("reads nothing for a viewer", () => {
    setup(false);
    expect(
      screen.getByText("Ask an admin to turn on Topics for this project."),
    ).toBeVisible();
    expect(h.start).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Set up Topics" })).toBeNull();
  });

  it("locks voice/simulator projects to Calls and never offers Sessions", async () => {
    const voiceConfig = {
      ...CONFIG,
      unit: "traces",
      unit_label: { one: "call", many: "calls" },
    };
    setup(true, voiceConfig);
    await waitFor(() => expect(h.start).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "Set up Topics" }));
    expect(screen.getByText(/^Calls from all environments/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Change" }));
    const callsBtn = screen.getByRole("button", { name: "Calls" });
    expect(callsBtn).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Sessions" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Traces" })).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Next: preview topics" }),
    );
    expect(h.save).not.toHaveBeenCalled();
    expect(screen.getByText("3 topics · 500 calls")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Next: turn on" }));
    expect(
      screen.getByText(
        "Sorts the last 30 days of calls, then each new one within about 15 minutes after it ends.",
      ),
    ).toBeVisible();
  });

  it("shows a clean empty state instead of a blank box when 0 sessions were previewed", async () => {
    h.preview = {
      data: {
        ...PREVIEW,
        population: 0,
        sampled: 0,
        topics: [],
        daily: [],
      },
    };
    setup();
    expect(
      await screen.findByText(
        /No sessions from the last 30 days to preview yet/,
      ),
    ).toBeVisible();
    expect(screen.queryByText("Preview: What users want")).toBeNull();
    expect(screen.getAllByText("Example")).toHaveLength(3);

    fireEvent.click(screen.getByRole("button", { name: "Set up Topics" }));
    fireEvent.click(
      screen.getByRole("button", { name: "Next: preview topics" }),
    );
    expect(
      screen.getByText(/No sessions from the last 30 days to preview yet/),
    ).toBeVisible();
    expect(screen.queryByText(/0 topics/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Next: turn on" }));
    expect(screen.getByText("No sessions to preview yet")).toBeVisible();
  });

  it("shows a clean empty state when a non-empty sample produced 0 topics", async () => {
    h.preview = {
      data: {
        ...PREVIEW,
        population: 120,
        sampled: 120,
        topics: [],
      },
    };
    setup();
    expect(
      await screen.findByText(
        /No recurring topics found in this sample of 120 sessions/,
      ),
    ).toBeVisible();
    expect(screen.queryByText("Preview: What users want")).toBeNull();
  });
});

describe("setupModel", () => {
  it("lists the sample's want topics, biggest first, with Other last", () => {
    expect(setupFound(PREVIEW).map((t) => t.name)).toEqual([
      "Refunds",
      "Billing",
      "Other",
    ]);
    expect(setupWeek(PREVIEW)).toEqual({
      daily: [10, 10, 10, 10, 10, 10, 10],
      total: 70,
    });
    expect(setupWeek({})).toEqual({ daily: [], total: null });
  });
  // The live stack's coding preview found one topic: "1 topics" read wrong.
  it("counts one topic in the singular", () => {
    expect(topicCount(1)).toBe("1 topic");
    expect(topicCount(3)).toBe("3 topics");
  });
});
