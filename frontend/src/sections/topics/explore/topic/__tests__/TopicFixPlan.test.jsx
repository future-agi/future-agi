import React from "react";
import PropTypes from "prop-types";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, useSearchParams } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const h = vi.hoisted(() => ({
  save: vi.fn(),
  remove: vi.fn(),
  sessions: vi.fn(),
  post: vi.fn(),
  linked: vi.fn(),
  units: vi.fn(),
  handoff: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { post: h.post },
  endpoints: { project: { addNewDataset: "/dataset" } },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => true,
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { email: "me@example.com" } }),
}));
vi.mock("../../useRunUnits", () => ({
  useRunUnits: () => h.units(),
}));
vi.mock("src/sections/simulate/environments/evidence/ObserveHandoff", () => ({
  default: (props) => {
    h.handoff(props);
    return null;
  },
}));
vi.mock("../../api/topicSessionsApi", () => ({
  useTopicSessions: (...args) => h.sessions(...args),
}));
vi.mock("../../api/alertsApi", () => ({
  useSaveTopicAlert: () => ({ mutateAsync: h.save }),
  useDeleteTopicAlert: () => ({ mutateAsync: h.remove }),
}));
// The project's Simulate environments, as the hand-off reads them.
vi.mock("src/api/simulate-environments/evidenceReview", () => ({
  useLinkedEnvironments: (...args) => h.linked(...args),
}));
vi.mock("../closeLoopApi", () => ({
  useEvalStep: () => ({}),
  evalQuestion: (name) => `Did this session involve “${name}”?`,
}));
// A step reads as "<title> · <meta>", and says whether it is done.
vi.mock("../CloseLoop", async () => {
  const { forwardRef } = await import("react");
  const CreateEvalStep = ({ title }) => <span>{title} · report step</span>;
  CreateEvalStep.propTypes = { title: PropTypes.node };
  return {
    CLOSE_LOOP_ID: "close-the-loop",
    CreateEvalStep,
    StepTile: forwardRef(function StepTile(
      { title, meta, done = false, onClick, unavailable = false },
      ref,
    ) {
      return (
        <button
          ref={ref}
          type="button"
          data-done={done ? "true" : "false"}
          aria-disabled={unavailable || undefined}
          onClick={unavailable ? undefined : onClick}
        >
          {`${title} · ${meta}`}
        </button>
      );
    }),
  };
});

import { readReturnToTopic } from "src/sections/simulate/environments/workspace/returnToTopic";
import TopicFixPlan, { watchKind } from "../TopicFixPlan";

const theme = createTheme({ palette: palette("light") });
const topic = {
  id: "t1",
  name: "Refund status",
  sessions: 100,
  outcomes: { resolved: 61 },
};
const range = {
  start: "2026-12-07T00:00:00.000Z",
  end: "2026-12-14T00:00:00.000Z",
};

function ui(props = {}) {
  return (
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={["/topic"]}>
        <TopicFixPlan
          projectId="p1"
          topic={topic}
          lens="want"
          window={range}
          goal={0.9}
          onEval={vi.fn()}
          {...props}
        />
      </MemoryRouter>
    </ThemeProvider>
  );
}

function mount(props = {}) {
  return render(ui(props));
}

const card = () => screen.getByRole("region", { name: "Close the loop" });
const step = (name) => screen.getByRole("button", { name: new RegExp(name) });
// After a dialog closes, the page stays aria-hidden until its exit
// transition ends, so these read the text, not the role.
const tile = (text) => screen.getByText(text).closest("button");

async function openWatch() {
  fireEvent.click(step("Watch after release"));
  return screen.findByRole("dialog", { name: "Watch after release" });
}

beforeEach(() => {
  vi.clearAllMocks();
  h.sessions.mockReturnValue({ data: undefined, isLoading: false });
  h.save.mockResolvedValue({ alert: { id: "a1" } });
  h.remove.mockResolvedValue({ deleted: true });
  h.linked.mockReturnValue({ data: undefined, isSuccess: false });
  h.units.mockReturnValue({ data: [], isLoading: false });
});

// The page's address, and the ways other parts of the page change it: the
// ⋯ menu's Alert me asks for the Watch dialog, a card opens a conversation.
function Address() {
  const [params, setParams] = useSearchParams();
  return (
    <>
      <output data-testid="address">{params.toString()}</output>
      <button type="button" onClick={() => setParams({ action: "watch" })}>
        Ask for the alert
      </button>
      <button
        type="button"
        onClick={() =>
          setParams((current) => {
            const next = new URLSearchParams(current);
            next.set("example", "u1");
            return next;
          })
        }
      >
        Open a conversation
      </button>
    </>
  );
}

function mountWithAddress(props = {}) {
  return render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={["/topic"]}>
        <TopicFixPlan
          projectId="p1"
          topic={topic}
          lens="want"
          window={range}
          goal={0.9}
          onEval={vi.fn()}
          {...props}
        />
        <Address />
      </MemoryRouter>
    </ThemeProvider>,
  );
}

const address = () =>
  new URLSearchParams(screen.getByTestId("address").textContent);

describe("the alert editor, asked for from elsewhere on the page", () => {
  it("opens Watch after release when Alert me asks after the card mounted, and Cancel leaves the address", async () => {
    mountWithAddress();
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Ask for the alert" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Watch after release",
    });
    expect(address().get("action")).toBe("watch");
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(address().has("action")).toBe(false);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    // Moving on never opens it again.
    fireEvent.click(screen.getByText("Open a conversation"));
    expect(address().get("example")).toBe("u1");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("leaves the address once the alert is saved", async () => {
    mountWithAddress();
    fireEvent.click(screen.getByRole("button", { name: "Ask for the alert" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Watch after release",
    });
    await act(async () => {
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Save alert" }),
      );
    });
    expect(h.save).toHaveBeenCalledTimes(1);
    expect(address().has("action")).toBe(false);
  });

  it("stays shut with filters on, as alerts watch the whole topic", () => {
    mountWithAddress({ window: { ...range, filters: [{ field: "tenant" }] } });
    fireEvent.click(screen.getByRole("button", { name: "Ask for the alert" }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("an alert already on the topic", () => {
  const existing = {
    id: "a1",
    measure: "resolution_rate",
    threshold: 0.85,
    kind: "measure_above",
  };

  it("can be removed from the Watch dialog", async () => {
    mount({ alert: { ...existing, status: "on" } });
    const dialog = await openWatch();
    await act(async () => {
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Remove alert" }),
      );
    });
    expect(h.remove).toHaveBeenCalledWith({ alertId: "a1", project_id: "p1" });
    expect(h.save).not.toHaveBeenCalled();
    expect(enqueueSnackbar).toHaveBeenCalledWith("Alert removed", {
      variant: "success",
    });
    // It no longer reads as done, before the topic reads back without it.
    expect(tile("Watch after release · Lands in Alerts")).toHaveAttribute(
      "data-done",
      "false",
    );
    expect(screen.getByText("0/2 saved")).toBeInTheDocument();
  });

  it("keeps the dialog open and says so when the removal fails", async () => {
    h.remove.mockRejectedValue({ statusCode: 403 });
    mount({ alert: existing });
    const dialog = await openWatch();
    await act(async () => {
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Remove alert" }),
      );
    });
    expect(
      within(dialog).getByText("Could not remove the alert. Try again."),
    ).toBeInTheDocument();
  });

  it("offers no Remove alert when no alert watches the topic", async () => {
    mount();
    const dialog = await openWatch();
    expect(
      within(dialog).queryByRole("button", { name: "Remove alert" }),
    ).toBeNull();
  });

  it("does not count a muted alert as done, and a save turns it back on", async () => {
    mount({ alert: { ...existing, status: "muted" } });
    expect(step("Watch after release")).toHaveTextContent("Alert off");
    expect(step("Watch after release")).toHaveAttribute("data-done", "false");
    expect(within(card()).getByText("0/2 saved")).toBeVisible();
    const dialog = await openWatch();
    // Edit Rule in Observe opens this dialog directly, so it says it itself.
    expect(
      within(dialog).getByText(
        "This topic’s alert is off. Saving changes it and turns it back on.",
      ),
    ).toBeInTheDocument();
    await act(async () => {
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Save alert" }),
      );
    });
    expect(h.save).toHaveBeenCalledWith({
      alertId: "a1",
      body: expect.objectContaining({ is_mute: false }),
    });
    expect(tile("Watch after release · Done · alert on")).toHaveAttribute(
      "data-done",
      "true",
    );
  });

  it("does not count an alert that is off with its hidden topic as done", async () => {
    mount({
      topic: { ...topic, hidden: true },
      alert: { ...existing, status: "disabled" },
    });
    expect(step("Watch after release")).toHaveAttribute("data-done", "false");
    expect(within(card()).getByText("0/2 saved")).toBeVisible();
    // The server turns no alert on while its topic is hidden.
    const dialog = await openWatch();
    expect(within(dialog).queryByText(/turns it back on/)).toBeNull();
    expect(
      within(dialog).getByText(
        "This topic is hidden, so no alert can watch it. Show the topic first.",
      ),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: "Save alert" }),
    ).toBeDisabled();
  });
});

describe("watchKind", () => {
  it("watches for a return above a threshold the topic is under", () => {
    expect(watchKind({ basic: false, now: 0.61, threshold: 90 })).toBe(
      "measure_above",
    );
  });
  it("watches for a drop below a threshold the topic is at or over", () => {
    expect(watchKind({ basic: false, now: 0.95, threshold: 90 })).toBe(
      "measure_below",
    );
    expect(watchKind({ basic: false, now: null, threshold: 90 })).toBe(
      "measure_below",
    );
  });
  it("always watches errors for a climb", () => {
    expect(watchKind({ basic: true, now: 0.61, threshold: 5 })).toBe(
      "measure_above",
    );
  });
});

describe("Close the loop on the live topic page", () => {
  it("sits in the page's spacing, with no margin of its own", () => {
    mount();
    expect(card()).toHaveStyle({ margin: "0px" });
  });

  it("heads the card with the target, the steps saved and a now/goal bar", () => {
    mount();
    expect(
      within(card()).getByText("Get Refund status back above 90%"),
    ).toBeVisible();
    // Only the two steps that save something here are counted; Check in
    // Ask and Simulate fix hand off to another page, so "x/4 done" could
    // never pass 2/4.
    expect(within(card()).getByText("0/2 saved")).toBeVisible();
    const bar = screen.getByTestId("close-loop-goal-bar");
    expect(bar).toHaveTextContent("Resolution now 61%");
    expect(bar).toHaveTextContent("Goal 90%");
  });

  it("shows the bar without a goal, and no target", () => {
    mount({ goal: null });
    expect(screen.getByTestId("close-loop-goal-bar")).toHaveTextContent(
      "Resolution now 61%",
    );
    expect(screen.queryByText(/back above/)).toBeNull();
    expect(screen.queryByText(/^Goal/)).toBeNull();
  });

  it("names the Ask step for what it does, and says where each step lands", () => {
    mount();
    expect(step("Check in Ask")).toHaveTextContent(
      "Check in Ask · Opens in Ask",
    );
    expect(screen.queryByText(/Create eval/)).toBeNull();
    expect(step("Build dataset")).toHaveTextContent("Lands in Datasets");
    expect(step("Simulate fix")).toHaveTextContent("Lands in Simulate");
    expect(step("Watch after release")).toHaveTextContent("Lands in Alerts");
  });

  it("saves a back-above alert at the goal on a topic under it", async () => {
    mount();
    const dialog = await openWatch();
    const threshold = within(dialog).getByLabelText(
      "Resolution back above (%)",
    );
    expect(threshold).toHaveValue(90);
    expect(
      within(dialog).getByText(
        "61% resolved now. The alert sends once it is back above this.",
      ),
    ).toBeInTheDocument();
    await act(async () => {
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Save alert" }),
      );
    });
    expect(h.save).toHaveBeenCalledWith({
      body: expect.objectContaining({
        project_id: "p1",
        topic_id: "t1",
        lens: "want",
        kind: "measure_above",
        measure: "resolution_rate",
        threshold: 0.9,
        emails: ["me@example.com"],
      }),
    });
    expect(h.save.mock.calls[0][0].body).not.toHaveProperty(
      "slack_webhook_url",
    );
    // The step reads back as done.
    expect(tile("Watch after release · Done · alert on")).toHaveAttribute(
      "data-done",
      "true",
    );
    expect(screen.getByText("1/2 saved")).toBeInTheDocument();
  });

  it("changes the alert it just saved on a second save", async () => {
    mount();
    let dialog = await openWatch();
    await act(async () => {
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Save alert" }),
      );
    });
    // Before the topic reads back with the alert, a flipped condition
    // still changes that alert rather than add a second one.
    fireEvent.click(tile("Watch after release · Done · alert on"));
    dialog = await screen.findByRole("dialog", {
      name: "Watch after release",
    });
    fireEvent.change(
      within(dialog).getByLabelText("Resolution back above (%)"),
      { target: { value: "50" } },
    );
    await act(async () => {
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Save alert" }),
      );
    });
    expect(h.save).toHaveBeenCalledTimes(2);
    expect(h.save.mock.calls[0][0]).not.toHaveProperty("alertId");
    expect(h.save.mock.calls[1][0]).toMatchObject({
      alertId: "a1",
      body: { kind: "measure_below", threshold: 0.5, is_mute: false },
    });
  });

  it("saves a drops-below alert for a threshold the topic is already over", async () => {
    mount();
    const dialog = await openWatch();
    fireEvent.change(
      within(dialog).getByLabelText("Resolution back above (%)"),
      { target: { value: "50" } },
    );
    expect(
      within(dialog).getByLabelText("Resolution drops below (%)"),
    ).toHaveValue(50);
    await act(async () => {
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Save alert" }),
      );
    });
    expect(h.save.mock.calls[0][0].body).toMatchObject({
      kind: "measure_below",
      threshold: 0.5,
    });
  });

  it("sends to Slack as well as, or instead of, email", async () => {
    mount();
    const dialog = await openWatch();
    const save = within(dialog).getByRole("button", { name: "Save alert" });
    fireEvent.change(within(dialog).getByLabelText("Email recipient"), {
      target: { value: "" },
    });
    expect(save).toBeDisabled();
    const slack = within(dialog).getByLabelText("Slack webhook URL");
    fireEvent.change(slack, { target: { value: "hooks.slack.com/x" } });
    expect(save).toBeDisabled();
    expect(
      within(dialog).getByText("Use the webhook's https:// address."),
    ).toBeInTheDocument();
    fireEvent.change(slack, {
      target: { value: "https://hooks.slack.com/services/T/B/x" },
    });
    expect(save).toBeEnabled();
    await act(async () => {
      fireEvent.click(save);
    });
    expect(h.save.mock.calls[0][0].body).toMatchObject({
      emails: [],
      slack_webhook_url: "https://hooks.slack.com/services/T/B/x",
    });
  });

  // The 400 of TopicAlertsView (test_an_alert_names_the_refused_destination in
  // futureagi/tracer/tests/test_topics_topic_page_2_alerts_api.py), as the
  // axios layer rejects it: the body with its statusCode.
  it.each([
    [
      "slack_webhook_url",
      "Enter a valid Slack incoming-webhook URL.",
      "Slack webhook URL: enter the incoming-webhook address Slack gave you (https://hooks.slack.com/services/…).",
    ],
    [
      "emails",
      "0: Enter a valid email address.",
      "Email recipient: enter a valid email address.",
    ],
    [
      "threshold",
      "A measure threshold is a share from 0 to 1.",
      "threshold: A measure threshold is a share from 0 to 1.",
    ],
  ])(
    "names the destination the server refused (%s)",
    async (field, reason, shown) => {
      mount();
      const dialog = await openWatch();
      const text = `${field}: ${reason}`;
      h.save.mockRejectedValueOnce({
        status: false,
        type: "validation_error",
        code: "invalid",
        detail: text,
        message: text,
        error: text,
        result: text,
        attr: field,
        details: { [field]: [reason] },
        statusCode: 400,
      });
      await act(async () => {
        fireEvent.click(
          within(dialog).getByRole("button", { name: "Save alert" }),
        );
      });
      expect(within(dialog).getByRole("alert")).toHaveTextContent(shown);
    },
  );

  it("keeps the Slack webhook URL out of session replay", async () => {
    mount();
    const dialog = await openWatch();
    expect(
      within(dialog)
        .getByLabelText("Slack webhook URL")
        .closest("[data-sentry-block].ph-no-capture"),
    ).not.toBeNull();
  });

  it("reads an existing alert as the step done", () => {
    mount({
      alert: {
        id: "a1",
        measure: "resolution_rate",
        threshold: 0.85,
        kind: "measure_above",
      },
    });
    expect(step("Watch after release")).toHaveTextContent("Done · alert on");
    expect(within(card()).getByText("1/2 saved")).toBeVisible();
  });

  it("changes an existing alert in place, even when its condition flips", async () => {
    // Saved before the condition followed the reading: a drop below 85%,
    // on a topic now at 61%.
    mount({
      alert: {
        id: "a1",
        measure: "resolution_rate",
        threshold: 0.85,
        kind: "measure_below",
      },
    });
    const dialog = await openWatch();
    expect(
      within(dialog).getByLabelText("Resolution back above (%)"),
    ).toHaveValue(85);
    expect(
      within(dialog).getByText(
        "Watch future readings. Saving changes the alert already on this topic.",
      ),
    ).toBeInTheDocument();
    await act(async () => {
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Save alert" }),
      );
    });
    expect(h.save).toHaveBeenCalledTimes(1);
    expect(h.save).toHaveBeenCalledWith({
      alertId: "a1",
      body: expect.objectContaining({
        kind: "measure_above",
        measure: "resolution_rate",
        threshold: 0.85,
        is_mute: false,
      }),
    });
    // Nor does it take the alert from the people it goes to: the person
    // changing the threshold typed no address.
    expect(h.save.mock.calls[0][0].body).not.toHaveProperty("emails");
  });

  it("replaces an existing alert's recipients only with a typed address", async () => {
    mount({
      alert: {
        id: "a1",
        measure: "resolution_rate",
        threshold: 0.85,
        kind: "measure_above",
      },
    });
    const dialog = await openWatch();
    const email = within(dialog).getByLabelText("Email recipient");
    expect(email).toHaveValue("");
    expect(
      within(dialog).getByText(/Leave empty to keep the saved recipients/),
    ).toBeInTheDocument();
    fireEvent.change(email, { target: { value: "new@example.com" } });
    await act(async () => {
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Save alert" }),
      );
    });
    expect(h.save.mock.calls[0][0].body.emails).toEqual(["new@example.com"]);
  });

  it("keeps an existing alert's recipients when the email is left blank", async () => {
    mount({
      alert: {
        id: "a1",
        measure: "resolution_rate",
        threshold: 0.85,
        kind: "measure_above",
      },
    });
    const dialog = await openWatch();
    fireEvent.change(within(dialog).getByLabelText("Slack webhook URL"), {
      target: { value: "https://hooks.slack.com/services/T/B/x" },
    });
    await act(async () => {
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Save alert" }),
      );
    });
    const { alertId, body } = h.save.mock.calls[0][0];
    expect(alertId).toBe("a1");
    expect(body).toMatchObject({
      slack_webhook_url: "https://hooks.slack.com/services/T/B/x",
    });
    expect(body).not.toHaveProperty("emails");
  });

  it("adds a resolution alert beside a growth alert, not over it", async () => {
    mount({
      alert: {
        id: "g1",
        measure: "resolution_rate",
        threshold: 50,
        kind: "volume_jump",
      },
    });
    // A growth alert does not watch the measure, so the step is not done.
    expect(step("Watch after release")).toHaveTextContent("Lands in Alerts");
    const dialog = await openWatch();
    // A growth threshold is a percent, not a rate, so the goal fills in.
    expect(
      within(dialog).getByLabelText("Resolution back above (%)"),
    ).toHaveValue(90);
    await act(async () => {
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Save alert" }),
      );
    });
    expect(h.save.mock.calls[0][0]).not.toHaveProperty("alertId");
    expect(h.save.mock.calls[0][0].body).toMatchObject({
      kind: "measure_above",
      threshold: 0.9,
    });
  });

  it("drops the old window's goal from the threshold when the goal goes", async () => {
    const { rerender } = mount({ goal: 0.72 });
    // The window moves and the list's goal is dropped: 72% does not stay.
    rerender(ui({ goal: null }));
    const dialog = await openWatch();
    expect(
      within(dialog).getByLabelText("Resolution back above (%)"),
    ).toHaveValue(90);
  });

  it("follows a new goal into the threshold", async () => {
    const { rerender } = mount({ goal: 0.72 });
    rerender(ui({ goal: 0.8 }));
    const dialog = await openWatch();
    expect(
      within(dialog).getByLabelText("Resolution back above (%)"),
    ).toHaveValue(80);
  });

  it("keeps an existing alert's threshold when the goal changes", async () => {
    const existing = {
      id: "a1",
      measure: "resolution_rate",
      threshold: 0.85,
      kind: "measure_above",
    };
    const { rerender } = mount({ goal: 0.72, alert: existing });
    rerender(ui({ goal: null, alert: existing }));
    const dialog = await openWatch();
    expect(
      within(dialog).getByLabelText("Resolution back above (%)"),
    ).toHaveValue(85);
  });

  it("reads the project's environments only while Simulate fix is open", async () => {
    mount();
    expect(h.linked).toHaveBeenLastCalledWith("p1", { enabled: false });
    fireEvent.click(step("Simulate fix"));
    await screen.findByRole("dialog", { name: "Simulate fix" });
    expect(h.linked).toHaveBeenLastCalledWith("p1", { enabled: true });
  });

  it("says before the hand-off that no environment can take the project yet", async () => {
    // One environment, still building: nothing takes the cases yet.
    h.linked.mockReturnValue({
      isSuccess: true,
      data: [{ id: "e1", name: "Refunds", status: "building" }],
    });
    mount();
    fireEvent.click(step("Simulate fix"));
    const dialog = await screen.findByRole("dialog", { name: "Simulate fix" });
    expect(
      within(dialog).getByText(
        "No environment can take this project yet. The next step shows what to set up.",
      ),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: "Choose environment" }),
    ).toBeInTheDocument();
  });

  it("says nothing more when an environment can take the cases", async () => {
    h.linked.mockReturnValue({
      isSuccess: true,
      data: [{ id: "e1", name: "Refunds", status: "completed" }],
    });
    mount();
    fireEvent.click(step("Simulate fix"));
    const dialog = await screen.findByRole("dialog", { name: "Simulate fix" });
    expect(within(dialog).queryByTestId("simulate-no-environment")).toBeNull();
  });

  it("says nothing more while the environments are still being read", async () => {
    h.linked.mockReturnValue({ data: undefined, isSuccess: false });
    mount();
    fireEvent.click(step("Simulate fix"));
    const dialog = await screen.findByRole("dialog", { name: "Simulate fix" });
    expect(within(dialog).queryByTestId("simulate-no-environment")).toBeNull();
  });

  it("counts only the dataset with filters on, as alerts watch the whole topic", () => {
    mount({ window: { ...range, filters: [{ field: "tenant" }] } });
    expect(within(card()).getByText("0/1 saved")).toBeVisible();
  });

  it("keeps error alerts watching for a climb", async () => {
    mount({ basic: true });
    expect(screen.queryByTestId("close-loop-goal-bar")).toBeNull();
    const dialog = await openWatch();
    expect(within(dialog).getByLabelText("Error rate above (%)")).toHaveValue(
      5,
    );
    await act(async () => {
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Save alert" }),
      );
    });
    expect(h.save.mock.calls[0][0].body).toMatchObject({
      kind: "measure_above",
      measure: "error_share",
      threshold: 0.05,
    });
  });
});

describe("Close the loop on a report's topic page", () => {
  const reportTopic = {
    id: "t1",
    name: "Refund status",
    stats: { count: 100, outcomes: { resolved: 61 } },
  };

  it("keeps its indent, its summary line and its step names", () => {
    mount({ topic: reportTopic, run: { id: "r1" }, sample: {}, window: null });
    expect(card()).toHaveStyle({ margin: "16px" });
    expect(within(card()).getByText("61% resolved · goal 90%")).toBeVisible();
    expect(step("Create eval")).toHaveTextContent(
      "Create eval · Review in Ask",
    );
    expect(step("Build tests")).toHaveTextContent("Dataset or environment");
    expect(screen.queryByText("Build dataset")).toBeNull();
    expect(screen.queryByText("Simulate fix")).toBeNull();
    expect(screen.queryByText(/\d\/\d (done|saved)/)).toBeNull();
    expect(screen.queryByTestId("close-loop-goal-bar")).toBeNull();
  });

  const CASE = "11111111-1111-4111-8111-111111111111";
  const DAYS = ["2026-12-07T00:00:00Z", "2026-12-14T00:00:00Z"];
  const openTests = async () => {
    h.units.mockReturnValue({
      data: [
        {
          unit_id: CASE,
          category_id: "t1",
          facets: { outcome: "unresolved" },
        },
      ],
      isLoading: false,
    });
    mountWithAddress({
      topic: reportTopic,
      run: { id: "r1", scope: { window: DAYS } },
      sample: {},
      window: null,
    });
    fireEvent.click(step("Build tests"));
    return screen.findByRole("dialog", { name: "Build tests" });
  };

  it("builds tests either as a dataset or in an environment", async () => {
    h.post.mockResolvedValue({ data: { result: { dataset_id: "d1" } } });
    const dialog = await openTests();
    const choice = (name) =>
      within(dialog).getByRole("radio", { name: new RegExp(`^${name}`) });
    expect(choice("Dataset")).toBeChecked();
    expect(dialog).toHaveTextContent("1 selected sessions");
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Create dataset" }),
    );
    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(1));
    expect(h.post.mock.calls[0][1].session_ids).toEqual([CASE]);
    await waitFor(() =>
      expect(tile(/Build tests/)).toHaveAttribute("data-done", "true"),
    );
    // Built, it is opened from the same step, beside the other choice.
    fireEvent.click(tile(/Build tests/));
    const again = await screen.findByRole("dialog", { name: "Build tests" });
    expect(
      within(again).getByRole("button", { name: "Open dataset" }),
    ).toBeEnabled();
    fireEvent.click(within(again).getByRole("radio", { name: /^Environment/ }));
    expect(
      within(again).getByRole("button", { name: "Choose environment" }),
    ).toBeEnabled();
  });

  it("takes the cases to an environment that leads back to the report's topic", async () => {
    const dialog = await openTests();
    fireEvent.click(
      within(dialog).getByRole("radio", { name: /^Environment/ }),
    );
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Choose environment" }),
    );
    await waitFor(() => expect(h.handoff).toHaveBeenCalled());
    const props = h.handoff.mock.calls.at(-1)[0];
    expect(props.ids).toEqual([CASE]);
    // By name and with the report's days, so Simulate lists them alone.
    expect(props.topic).toEqual({ name: "Refund status" });
    expect(props.window).toEqual({ start: DAYS[0], end: DAYS[1] });
    act(() => props.onLeave("env-1"));
    expect(readReturnToTopic()).toMatchObject({
      href: "/topic",
      name: "Refund status",
      environmentId: "env-1",
      waits: false,
    });
    // One that is still to be built takes them later.
    act(() => props.onLeave("new-environment", true));
    expect(readReturnToTopic()).toMatchObject({
      environmentId: "new-environment",
      waits: true,
    });
  });
});
