import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const h = vi.hoisted(() => ({
  save: vi.fn(),
  enable: vi.fn(),
  disable: vi.fn(),
  pricing: { data: undefined },
  alerts: { data: { alerts: [] } },
  create: vi.fn(),
  update: vi.fn(),
  remove: vi.fn(),
  snack: vi.fn(),
  environments: { data: undefined },
  readEnvironments: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => h.snack(...args),
  closeSnackbar: vi.fn(),
}));
vi.mock("../../../api/configApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useSaveTopicsConfig: () => ({ mutateAsync: h.save }),
  useEnableTopics: () => ({ mutateAsync: h.enable }),
  useDisableTopics: () => ({ mutateAsync: h.disable }),
  useProjectEnvironments: (...args) => h.readEnvironments(...args),
}));
vi.mock("../../../api/alertsApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useTopicAlerts: () => h.alerts,
  createTopicAlert: (...args) => h.create(...args),
  updateTopicAlert: (...args) => h.update(...args),
  deleteTopicAlert: (...args) => h.remove(...args),
  refreshAlerts: vi.fn(),
}));
vi.mock("../../liveApi", () => ({ useLiveRead: () => h.pricing }));

import TopicsSettingsDrawer from "../TopicsSettingsDrawer";
import {
  alertChanges,
  alertsText,
  environmentChoices,
  isVoiceUnitConfig,
  lensesBody,
  lensesChanged,
  readLabel,
  savedText,
  unitChoicesFor,
  weekCredits,
  weekUnits,
} from "../settingsModel";

const theme = createTheme({ palette: palette("light"), typography });
const CONFIG = {
  project_id: "p1",
  status: "live",
  unit: "sessions",
  unit_label: { one: "session", many: "sessions" },
  reading_mode: "model",
  reading_model: "fast",
  coverage_rate: 1,
  readiness_s: 600,
  redact_pii: false,
  naming_language: "",
  environment: "",
  lenses: [
    { id: "want", name: "What users want", enabled: true },
    { id: "short", name: "Where AI falls short", enabled: true },
    {
      id: "plan",
      name: "Plan",
      question: "Which plan?",
      mode: "list",
      labels: ["Free", "Pro"],
      enabled: true,
    },
    { id: "did", name: "What the AI did", map_only: true, enabled: true },
  ],
};

function setup(config = CONFIG, props = {}) {
  const onClose = vi.fn();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={theme}>
        <TopicsSettingsDrawer
          projectId="p1"
          projectName="support-agent"
          config={config}
          onClose={onClose}
          {...props}
        />
      </ThemeProvider>
    </QueryClientProvider>,
  );
  return { onClose };
}
const setSample = (value) =>
  fireEvent.change(screen.getByRole("spinbutton", { name: "Sample percent" }), {
    target: { value },
  });

beforeEach(() => {
  vi.clearAllMocks();
  h.pricing = {
    data: {
      billed: true,
      per_1k: { topics: { fast: 2, balanced: 3, thorough: 8 } },
      week_estimate: { sessions: 10000, credits: 20 },
      cap: { used: 12 },
    },
  };
  h.alerts = { data: { alerts: [] } };
  h.environments = { data: undefined };
  h.readEnvironments.mockImplementation(() => h.environments);
  h.save.mockImplementation(async (body) => ({ ...CONFIG, ...body }));
});

describe("Topics settings", () => {
  it("leads with the cost a week in dollars, and compares the reading models", () => {
    setup();
    expect(
      screen.getByRole("dialog", { name: "Topics settings" }),
    ).toBeVisible();
    // The server's 20 credits of $0.01.
    expect(screen.getByTestId("week-credits")).toHaveTextContent(/^\$0\.20$/);
    expect(screen.getByText("a week")).toBeVisible();
    const models = screen.getByText("Cost a week by reading model");
    expect(models).toBeVisible();
    expect(models.parentElement).toHaveTextContent(
      /Fast\$0\.20Balanced\$0\.30Thorough\$0\.80/,
    );
    fireEvent.click(screen.getByRole("radio", { name: "Sample" }));
    setSample("20");
    expect(screen.getByTestId("week-credits")).toHaveTextContent(/^\$0\.04$/);
  });

  it("shows and takes the monthly limit in dollars, and saves it in the server's unit", async () => {
    setup({ ...CONFIG, credits: { cap: 2500 } });
    const limit = screen.getByLabelText("US dollars a month");
    expect(limit).toHaveValue(25);
    expect(screen.getByText("Used this month: $0.12.")).toBeVisible();
    fireEvent.change(limit, { target: { value: "14.74" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    expect(h.save.mock.calls[0][0]).toMatchObject({ credit_cap: 1474 });
  });

  it("saves no limit that is too large to be sent", () => {
    setup({ ...CONFIG, credits: { cap: 2500 } });
    const limit = screen.getByLabelText("US dollars a month");
    fireEvent.change(limit, { target: { value: "1e308" } });
    expect(limit).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("does not take the limit away for text the field can't read", () => {
    setup({ ...CONFIG, credits: { cap: 2500 } });
    const limit = screen.getByLabelText("US dollars a month");
    // What a browser makes of a typed 1e309.
    Object.defineProperty(limit, "validity", { value: { badInput: true } });
    fireEvent.input(limit, { target: { value: "" } });
    expect(limit).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(h.save).not.toHaveBeenCalled();
  });

  it("writes no limit that nobody changed", async () => {
    setup({ ...CONFIG, credits: { cap: 2500 } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    expect(h.save.mock.calls[0][0]).not.toHaveProperty("credit_cap");
  });

  const switchToAI = async (consent) => {
    fireEvent.click(screen.getByRole("radio", { name: "AI-assisted" }));
    fireEvent.click(screen.getByRole("checkbox", { name: consent }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    return h.save.mock.calls[0][0];
  };

  it.each([
    [undefined, null],
    [2500, 2500],
  ])(
    "says the limit %s when Basic becomes AI, though nobody changed it",
    async (cap, sent) => {
      setup({ ...CONFIG, reading_mode: "basic", credits: { cap } });
      const body = await switchToAI(
        "I understand that model calls use AI credits.",
      );
      expect(body).toMatchObject({ reading_mode: "model" });
      expect(body).toHaveProperty("credit_cap", sent);
    },
  );

  it("says the limit when Basic becomes AI before pricing is read too", async () => {
    h.pricing = { data: undefined };
    setup({ ...CONFIG, reading_mode: "basic" });
    const body = await switchToAI(
      "My configured provider may charge for model calls.",
    );
    expect(body).toHaveProperty("credit_cap", null);
  });

  it("says a deployment bills no credits, and names the default language", () => {
    h.pricing = { data: { billed: false } };
    setup();
    expect(screen.getByTestId("week-credits")).toHaveTextContent(
      "Not billed on this deployment",
    );
    expect(screen.queryByText("a week")).toBeNull();
    expect(
      screen.getByRole("combobox", { name: /^Topic names in/ }),
    ).toHaveTextContent("Same as most conversations");
  });

  it("opens at Group by options when the map's Group settings asks", async () => {
    setup(CONFIG, { section: "groupings" });
    const heading = screen.getByRole("heading", { name: "Group by options" });
    await waitFor(() => expect(heading).toHaveFocus());
  });

  it("saves coverage, language, groupings, privacy and the wait, then says when they apply", async () => {
    const { onClose } = setup();
    fireEvent.click(screen.getByRole("radio", { name: "Sample" }));
    setSample("20");
    fireEvent.click(screen.getByRole("checkbox", { name: "Plan" }));
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Redact personal data" }),
    );
    fireEvent.change(screen.getByRole("spinbutton", { name: "Minutes" }), {
      target: { value: "15" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(h.save).toHaveBeenCalledWith(
      expect.objectContaining({
        project_id: "p1",
        coverage_rate: 0.2,
        readiness_s: 900,
        redact_pii: true,
        naming_language: "",
        lenses: [
          { id: "want", enabled: true },
          { id: "short", enabled: true },
          {
            id: "plan",
            name: "Plan",
            question: "Which plan?",
            mode: "list",
            labels: ["Free", "Pro"],
            enabled: false,
          },
        ],
      }),
    );
    expect(h.snack.mock.calls[0][0]).toBe(
      "Settings saved. New sessions use them within about 15 minutes: 20% of sessions, about $0.04 a week.",
    );
  });

  it("shows what the agent does, and sends it only when it was changed", async () => {
    const config = { ...CONFIG, agent_description: "Helps people write code." };
    setup(config);
    const said = screen.getByLabelText(/What your agent does/);
    expect(said).toHaveValue("Helps people write code.");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    expect(h.save.mock.calls[0][0]).not.toHaveProperty("agent_description");
    fireEvent.change(said, { target: { value: "" } });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Save" })).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(2));
    expect(h.save.mock.calls[1][0].agent_description).toBe("");
    // Basic reads with no model: nothing to tell, so no field.
    fireEvent.click(screen.getByRole("radio", { name: "Basic" }));
    expect(screen.queryByLabelText(/What your agent does/)).toBeNull();
  });

  it("keeps at least one grouping on", () => {
    setup();
    fireEvent.click(screen.getByRole("checkbox", { name: "What users want" }));
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Where AI falls short" }),
    );
    fireEvent.click(screen.getByRole("checkbox", { name: "Plan" }));
    expect(screen.getByText("Keep at least one grouping on.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("turns Topics off for the project, and says nothing more is read", async () => {
    const { onClose } = setup();
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Topics for this project" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Turn off Topics" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(h.disable).toHaveBeenCalledWith({ project_id: "p1" });
    expect(h.save).not.toHaveBeenCalled();
    expect(h.snack.mock.calls[0][0]).toBe(
      "Topics is off for support-agent. Nothing more is read.",
    );
  });

  it("switches the project's alerts on with their thresholds", async () => {
    setup();
    fireEvent.change(screen.getByRole("textbox", { name: "Slack webhook" }), {
      target: { value: "https://hooks.slack.com/services/T/B/x" },
    });
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Alert when a new topic appears" }),
    );
    fireEvent.click(screen.getByRole("checkbox", { name: "Alert on drops" }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(h.create).toHaveBeenCalledTimes(2));
    expect(h.create).toHaveBeenCalledWith({
      project_id: "p1",
      kind: "new_topic",
      threshold: 0,
      slack_webhook_url: "https://hooks.slack.com/services/T/B/x",
    });
    expect(h.create).toHaveBeenCalledWith(
      expect.objectContaining({ kind: "measure_drop_points", threshold: 0.1 }),
    );
  });

  // The design's What to read: the project's own unit word on Read, and a
  // menu of its environments rather than a free-text box. They come from
  // the attribute Topics filters on, as on the setup page.
  it("reads with the project's unit word and picks an environment from a menu", async () => {
    h.environments = {
      data: [
        { value: "staging", count: 9 },
        { value: "production", count: 40 },
        { value: "default", count: 1 },
      ],
    };
    setup({
      ...CONFIG,
      unit: "traces",
      unit_label: { one: "run", many: "runs" },
    });
    expect(screen.getByRole("button", { name: "Runs" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Sessions" })).toBeDisabled();
    expect(h.readEnvironments).toHaveBeenCalledWith("p1");
    const menu = screen.getByRole("combobox", { name: /^Environment/ });
    expect(menu).toHaveTextContent("All environments");
    fireEvent.mouseDown(menu);
    const options = screen.getAllByRole("option").map((o) => o.textContent);
    expect(options).toEqual([
      "All environments",
      "environment = production",
      "environment = staging",
    ]);
    fireEvent.click(
      screen.getByRole("option", { name: "environment = production" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(h.save).toHaveBeenCalled());
    expect(h.save.mock.calls[0][0].environment).toBe("production");
  });

  it("names the growth alert by the project's unit, not a topic", () => {
    setup({ ...CONFIG, unit_label: { one: "call", many: "calls" } });
    expect(screen.getByText("Calls grow")).toBeInTheDocument();
    expect(screen.queryByText("Topic grows")).toBeNull();
    expect(
      screen.getByRole("checkbox", { name: "Alert on growth" }),
    ).toBeInTheDocument();
  });

  it("asks for a webhook before any request when an alert has nowhere to go", () => {
    setup();
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Alert when a new topic appears" }),
    );
    expect(
      screen.getByText("Add a Slack webhook to send the alerts to."),
    ).toBeInTheDocument();
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(h.save).not.toHaveBeenCalled();
    expect(h.create).not.toHaveBeenCalled();
  });

  it("sends a new alert where a topic's alert already goes", async () => {
    h.alerts = {
      data: {
        alerts: [
          {
            id: "t1",
            topic_id: "topic-1",
            kind: "measure_below",
            status: "on",
            send_to: { slack: true, emails: [] },
          },
        ],
      },
    };
    setup();
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Alert when a new topic appears" }),
    );
    expect(
      screen.queryByText("Add a Slack webhook to send the alerts to."),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(h.create).toHaveBeenCalledWith({
        project_id: "p1",
        kind: "new_topic",
        threshold: 0,
      }),
    );
  });

  it("locks voice/simulator projects to Calls only without offering Sessions", () => {
    setup({
      ...CONFIG,
      unit: "traces",
      unit_label: { one: "call", many: "calls" },
    });
    expect(screen.getByRole("button", { name: "Calls" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Sessions" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Traces" })).toBeNull();
  });

  it("offers Add grouping from the groupings", () => {
    const onAddGrouping = vi.fn();
    setup(CONFIG, { onAddGrouping });
    fireEvent.click(screen.getByRole("button", { name: "+ Add grouping" }));
    expect(onAddGrouping).toHaveBeenCalled();
  });
});

describe("settingsModel", () => {
  it("prices a week from what was read, scaled to the coverage", () => {
    const units = weekUnits({ week_estimate: { sessions: 2000 } }, 0.5);
    expect(units).toBe(4000);
    expect(weekCredits({ units, rate: 0.25, per1k: 3 })).toBe(3);
    expect(weekCredits({ units, rate: 1, per1k: 3, basic: true })).toBe(0);
    expect(weekCredits({ units: null, rate: 1, per1k: 3 })).toBeNull();
  });
  it("sends every grouping back, only when one was switched", () => {
    expect(lensesChanged(CONFIG, { want: true })).toBe(false);
    expect(lensesChanged(CONFIG, { short: false })).toBe(true);
    expect(lensesBody(CONFIG, { short: false }).map((l) => l.id)).toEqual([
      "want",
      "short",
      "plan",
    ]);
  });
  it("mutes an alert turned off, never deletes it, and leaves a muted one alone", () => {
    const saved = {
      new_topic: { id: "a1", status: "on", threshold: 0 },
      volume_jump: { id: "a2", status: "muted", threshold: 50 },
    };
    const form = {
      webhook: "",
      newTopic: false,
      drop: false,
      dropPts: "10",
      grow: false,
      growPct: "50",
    };
    expect(alertChanges(saved, form)).toEqual([
      { id: "a1", update: { is_mute: true } },
    ]);
    expect(alertChanges(saved, { ...form, grow: true })).toEqual([
      { id: "a1", update: { is_mute: true } },
      { id: "a2", update: { threshold: 50, is_mute: false } },
    ]);
  });
  it("words the saved settings and where alerts go", () => {
    expect(savedText({ minutes: 10, rate: 1, many: "calls" })).toBe(
      "Settings saved. New calls use them within about 10 minutes: all calls.",
    );
    const alerts = [
      { kind: "new_topic", topic_id: null, status: "on", threshold: 0 },
      {
        kind: "measure_drop_points",
        topic_id: null,
        status: "on",
        threshold: 0.1,
      },
      { kind: "volume_jump", topic_id: "t1", status: "on", threshold: 50 },
    ];
    expect(alertsText(alerts, "sessions")).toBe(
      "Topics alerts are sent when a new topic appears, or a measure drops by more than 10 points. They are listed under Observe › Alerts.",
    );
    expect(alertsText([], "sessions")).toMatch(/^No Topics alerts are on/);
    // The project-wide growth alert counts all units, not one topic.
    const second = [
      alerts[0],
      alerts[1],
      { kind: "volume_jump", topic_id: "t1", status: "off", threshold: 20 },
      { kind: "volume_jump", topic_id: null, status: "on", threshold: 50 },
    ];
    expect(alertsText(second, "sessions")).toBe(
      "Topics alerts are sent when a new topic appears, or a measure drops by more than 10 points, or sessions grow more than 50% in a day. They are listed under Observe › Alerts.",
    );
    expect(alertsText(second, "sessions")).not.toContain("a topic grows");
    expect(alertsText([second[3]], "calls")).toContain(
      "calls grow more than 50% in a day",
    );
  });

  it("lists the project's environments, the saved one kept, unset left out", () => {
    const pages = [{ values: ["staging", "default", null, ""] }];
    expect(environmentChoices(pages)).toEqual(["staging"]);
    expect(environmentChoices(pages, "qa")).toEqual(["qa", "staging"]);
    expect(environmentChoices(undefined, "")).toEqual([]);
    // Longer than a save takes (32 characters): not offered.
    const long = [{ values: ["x".repeat(33), "prod"] }];
    expect(environmentChoices(long)).toEqual(["prod"]);
  });

  it("labels Read with the project's word for the unit it reads", () => {
    const runs = { unit: "traces", unit_label: { one: "run", many: "runs" } };
    const calls = {
      unit: "traces",
      unit_label: { one: "call", many: "calls" },
    };
    expect(readLabel("traces", runs)).toBe("Runs");
    expect(readLabel("sessions", runs)).toBe("Sessions");
    expect(readLabel("traces", calls)).toBe("Calls");
    expect(readLabel("calls", { unit: "calls" })).toBe("Calls");
    expect(isVoiceUnitConfig(calls)).toBe(true);
    expect(isVoiceUnitConfig({ unit: "calls" })).toBe(true);
    expect(isVoiceUnitConfig(runs)).toBe(false);
    expect(unitChoicesFor(calls)).toEqual(["traces"]);
    expect(unitChoicesFor(runs)).toEqual(["sessions", "traces"]);
  });
});
