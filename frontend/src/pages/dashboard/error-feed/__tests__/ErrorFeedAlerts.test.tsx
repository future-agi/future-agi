import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import ErrorFeedAlerts from "../ErrorFeedAlerts";

const alertMocks = vi.hoisted(() => ({
  canWrite: true,
  rules: [] as Array<Record<string, unknown>>,
  saveMutate: vi.fn(),
  deleteMutate: vi.fn(),
  testMutate: vi.fn(),
  slackChannels: { data: { channels: [] } } as any,
}));
const { mockUseErrorFeedAlerts } = vi.hoisted(() => ({
  mockUseErrorFeedAlerts: vi.fn(),
}));

vi.mock("src/utils/errorFeedPermissions", () => ({
  useCanTriageErrorFeed: () => alertMocks.canWrite,
}));

// Keep the real drawer, form, and storage lifecycle; only replace API hooks.
vi.mock("src/api/errorFeed/alerts", () => ({
  useErrorFeedAlerts: () =>
    mockUseErrorFeedAlerts() ?? {
      data: alertMocks.rules,
      isLoading: false,
      isError: false,
    },
  useErrorFeedAlertOptions: () => ({
    data: { projects: [{ value: "project-1", label: "Checkout bot" }] },
    isLoading: false,
    isError: false,
  }),
  useSaveErrorFeedAlert: () => ({
    mutate: alertMocks.saveMutate,
    isPending: false,
  }),
  useDeleteErrorFeedAlert: () => ({ mutate: alertMocks.deleteMutate }),
  useTestErrorFeedAlert: () => ({ mutate: alertMocks.testMutate }),
}));
vi.mock("src/api/integrations", () => ({
  useIntegrationConnections: () => ({
    data: [{ id: "slack-1", platform: "slack", name: "Test workspace" }],
    isLoading: false,
    isError: false,
  }),
  useSlackChannels: () => alertMocks.slackChannels,
}));

const DRAFT_KEY = "error-feed-slack-alert-draft-v1";
const ALERTS_PATH = "/dashboard/error-feed/alerts";
const draft = {
  name: "Critical checkout issues",
  projectId: "project-1",
  trigger: "occurrences_crossed",
  triggerValue: 5,
  sources: ["scanner"],
  severities: ["high", "critical"],
  statuses: ["for_review"],
  issueCategories: ["Timeout"],
  issueGroups: ["Payment"],
  cooldown: 900,
};

const renderPage = () =>
  render(
    <StrictMode>
      <ErrorFeedAlerts />
    </StrictMode>,
  );

const expectRestoredDraft = () => {
  expect(screen.getByText("Create Error Feed alert")).toBeVisible();
  expect(screen.getByRole("textbox", { name: "Rule name" })).toHaveValue(
    draft.name,
  );
  expect(screen.getByRole("combobox", { name: "Project" })).toHaveTextContent(
    "Checkout bot",
  );
  expect(
    screen.getByRole("combobox", { name: "Issue event" }),
  ).toHaveTextContent("Occurrence count crosses a threshold");
  expect(
    screen.getByRole("spinbutton", { name: "Occurrence threshold" }),
  ).toHaveValue(5);
  expect(screen.getByRole("combobox", { name: "Sources" })).toHaveTextContent(
    "Scanner",
  );
  expect(
    screen.getByRole("combobox", { name: "Severity filter" }),
  ).toHaveTextContent("High, Critical");
  expect(screen.getByRole("combobox", { name: "Status" })).toHaveTextContent(
    "For Review",
  );
  expect(screen.getByText("Timeout")).toBeVisible();
  expect(screen.getByText("Payment")).toBeVisible();
  expect(
    screen.getByRole("combobox", { name: "Notify at most" }),
  ).toHaveTextContent("Once per issue every 15 minutes");
};

const expectBlankForm = () => {
  fireEvent.click(screen.getAllByRole("button", { name: "Create alert" })[0]);
  expect(screen.getByRole("textbox", { name: "Rule name" })).toHaveValue("");
  expect(screen.getByRole("combobox", { name: "Project" })).toHaveTextContent(
    "All projects in this workspace",
  );
  expect(screen.getByRole("combobox", { name: "Sources" })).toHaveTextContent(
    "Any source",
  );
  expect(
    screen.getByRole("combobox", { name: "Severity filter" }),
  ).toHaveTextContent("Any severity");
  expect(screen.getByRole("combobox", { name: "Status" })).toHaveTextContent(
    "Any status",
  );
  expect(screen.queryByText("Timeout")).not.toBeInTheDocument();
  expect(screen.queryByText("Payment")).not.toBeInTheDocument();
};

describe("Error Feed alert draft after Slack connection (unit)", () => {
  beforeEach(() => {
    mockUseErrorFeedAlerts.mockReset();
    alertMocks.canWrite = true;
    alertMocks.rules = [];
    alertMocks.saveMutate.mockClear();
    alertMocks.deleteMutate.mockClear();
    alertMocks.testMutate.mockClear();
    sessionStorage.clear();
    window.history.replaceState({}, "", `${ALERTS_PATH}?resume_alert=1`);
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    sessionStorage.clear();
    window.history.replaceState({}, "", "/");
  });

  it("restores the open drawer and all draft fields when StrictMode restarts rendering", () => {
    sessionStorage.setItem(DRAFT_KEY, JSON.stringify(draft));

    renderPage();

    expectRestoredDraft();
  });

  it("keeps the drawer closed and starts a blank form on a normal visit without a draft", () => {
    window.history.replaceState({}, "", ALERTS_PATH);

    renderPage();

    expect(
      screen.queryByText("Create Error Feed alert"),
    ).not.toBeInTheDocument();
    expectBlankForm();
  });

  it("consumes the draft after restoration so a later visit cannot reopen it", () => {
    sessionStorage.setItem(DRAFT_KEY, JSON.stringify(draft));
    const { unmount } = renderPage();

    expectRestoredDraft();
    expect(sessionStorage.getItem(DRAFT_KEY)).toBeNull();
    unmount();
    // Even revisiting the OAuth return URL must not replay a consumed draft.
    renderPage();

    expect(
      screen.queryByText("Create Error Feed alert"),
    ).not.toBeInTheDocument();
    expectBlankForm();
  });

  it("does not restore or consume a pending draft without the return marker", () => {
    sessionStorage.setItem(DRAFT_KEY, JSON.stringify(draft));
    window.history.replaceState({}, "", ALERTS_PATH);

    renderPage();

    expect(
      screen.queryByText("Create Error Feed alert"),
    ).not.toBeInTheDocument();
    expectBlankForm();
    const pending = sessionStorage.getItem(DRAFT_KEY);
    expect(pending).not.toBeNull();
    expect(JSON.parse(pending as string)).toEqual(draft);
  });

  it("discards a malformed draft after commit instead of opening the drawer", () => {
    sessionStorage.setItem(DRAFT_KEY, "not json");

    renderPage();

    expect(
      screen.queryByText("Create Error Feed alert"),
    ).not.toBeInTheDocument();
    expect(sessionStorage.getItem(DRAFT_KEY)).toBeNull();
    expectBlankForm();
  });

  it("keeps the restored form usable if storage cleanup is unavailable", () => {
    sessionStorage.setItem(DRAFT_KEY, JSON.stringify(draft));
    vi.spyOn(Storage.prototype, "removeItem").mockImplementation(() => {
      throw new DOMException("Storage unavailable", "SecurityError");
    });

    renderPage();

    expectRestoredDraft();
    fireEvent.change(screen.getByRole("textbox", { name: "Rule name" }), {
      target: { value: "Updated rule" },
    });
    expect(screen.getByRole("textbox", { name: "Rule name" })).toHaveValue(
      "Updated rule",
    );
  });

  it("shows each scoped rule's project name in the rules list Project column", () => {
    window.history.replaceState({}, "", ALERTS_PATH);
    mockUseErrorFeedAlerts.mockReturnValue({
      data: [
        {
          id: "rule-1",
          name: "Checkout rule",
          enabled: true,
          project_id: "project-1",
          project_name: "Checkout bot",
          trigger_type: "new_issue",
          filters: {},
          email_enabled: true,
          email_recipients: ["ops@example.com"],
          cooldown_seconds: 3600,
        },
        {
          id: "rule-2",
          name: "Workspace rule",
          enabled: true,
          project_id: null,
          project_name: null,
          trigger_type: "new_issue",
          filters: {},
          email_enabled: true,
          email_recipients: ["ops@example.com"],
          cooldown_seconds: 3600,
        },
      ],
      isLoading: false,
      isError: false,
    });

    renderPage();

    expect(screen.getByText("Checkout bot")).toBeInTheDocument();
    expect(screen.getByText("All projects")).toBeInTheDocument();
    expect(screen.queryByText("Selected project")).not.toBeInTheDocument();
  });
});

describe("ErrorFeedAlerts Viewer role gating", () => {
  const sampleRule = {
    id: "rule-1",
    name: "Checkout spike",
    enabled: true,
    trigger_type: "new_issue",
    email_enabled: true,
    email_recipients: ["ops@example.com"],
    slack_enabled: false,
    cooldown_seconds: 3600,
  };

  beforeEach(() => {
    mockUseErrorFeedAlerts.mockReset();
    alertMocks.canWrite = true;
    alertMocks.rules = [sampleRule];
    alertMocks.saveMutate.mockClear();
    alertMocks.deleteMutate.mockClear();
    alertMocks.testMutate.mockClear();
    sessionStorage.clear();
    window.history.replaceState({}, "", ALERTS_PATH);
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    sessionStorage.clear();
    window.history.replaceState({}, "", "/");
  });

  it("disables Create, Test, Edit, Delete and the toggle switch for Viewers", () => {
    alertMocks.canWrite = false;
    renderPage();

    expect(
      screen.getByRole("button", { name: "Create alert" }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "Test" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Edit Checkout spike" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Delete Checkout spike" }),
    ).toBeDisabled();

    const toggle = screen.getByRole("checkbox", {
      name: "Toggle Checkout spike",
    });
    expect(toggle).toBeDisabled();
    fireEvent.click(toggle);
    expect(alertMocks.saveMutate).not.toHaveBeenCalled();
  });

  it("disables empty-state Create alert and blocks ?create=1 / resume_alert drawer for Viewers", () => {
    alertMocks.canWrite = false;
    alertMocks.rules = [];
    sessionStorage.setItem(DRAFT_KEY, JSON.stringify(draft));
    window.history.replaceState({}, "", `${ALERTS_PATH}?create=1&resume_alert=1`);

    renderPage();

    const createButtons = screen.getAllByRole("button", {
      name: "Create alert",
    });
    expect(createButtons).toHaveLength(2);
    createButtons.forEach((button) => expect(button).toBeDisabled());
    expect(
      screen.queryByText("Create Error Feed alert"),
    ).not.toBeInTheDocument();
  });

  it("renders all write controls and dispatches mutations for Writers", () => {
    alertMocks.canWrite = true;
    vi.spyOn(window, "confirm").mockReturnValue(true);
    renderPage();

    expect(
      screen.getByRole("button", { name: "Create alert" }),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Toggle Checkout spike" }),
    );
    expect(alertMocks.saveMutate).toHaveBeenCalledWith({
      id: "rule-1",
      enabled: false,
    });
    fireEvent.click(screen.getByRole("button", { name: "Test" }));
    expect(alertMocks.testMutate).toHaveBeenCalledWith("rule-1");
    fireEvent.click(
      screen.getByRole("button", { name: "Delete Checkout spike" }),
    );
    expect(alertMocks.deleteMutate).toHaveBeenCalledWith("rule-1");
  });
});

describe("Error Feed alert Slack channel edit submission (unit)", () => {
  const slackRule = {
    id: "rule-1",
    name: "Checkout alerts",
    project_id: "project-1",
    trigger: "new_issue",
    trigger_value: 1,
    sources: [],
    severities: [],
    statuses: [],
    issue_categories: [],
    issue_groups: [],
    slack_enabled: true,
    slack_connection_id: "slack-1",
    slack_channel_id: "C999",
    slack_channel_name: "alerts-late",
    email_enabled: false,
    email_recipients: [],
    cooldown_seconds: 900,
    enabled: true,
  };

  beforeEach(() => {
    sessionStorage.clear();
    window.history.replaceState({}, "", ALERTS_PATH);
    alertMocks.canWrite = true;
    alertMocks.rules = [slackRule];
    alertMocks.saveMutate.mockReset();
    alertMocks.slackChannels = {
      data: { channels: [{ id: "C001", name: "general" }] },
      isLoading: false,
      isError: false,
    };
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    alertMocks.rules = [];
    alertMocks.slackChannels = { data: { channels: [] } };
    sessionStorage.clear();
    window.history.replaceState({}, "", "/");
  });

  it("submits an edit when the saved Slack channel is not on page 1 of loaded channels", () => {
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Edit Checkout alerts" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Rule name" }), {
      target: { value: "Checkout alerts renamed" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    expect(alertMocks.saveMutate).toHaveBeenCalledTimes(1);
    expect(alertMocks.saveMutate.mock.calls[0][0]).toMatchObject({
      id: "rule-1",
      name: "Checkout alerts renamed",
      slack_connection_id: "slack-1",
      slack_channel_id: "C999",
    });
    expect(
      screen.queryByText("Choose an available Slack channel."),
    ).not.toBeInTheDocument();
  });

  it("submits an edit even when the Slack channel list query errors", () => {
    alertMocks.slackChannels = {
      data: undefined,
      isLoading: false,
      isError: true,
    };

    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Edit Checkout alerts" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Rule name" }), {
      target: { value: "Checkout alerts renamed" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    expect(alertMocks.saveMutate).toHaveBeenCalledTimes(1);
    expect(alertMocks.saveMutate.mock.calls[0][0]).toMatchObject({
      id: "rule-1",
      name: "Checkout alerts renamed",
      slack_connection_id: "slack-1",
      slack_channel_id: "C999",
    });
    expect(
      screen.queryByText(/Could not verify the Slack channel/i),
    ).not.toBeInTheDocument();
  });

  it("displays server-side Slack channel validation errors under the Channel field", () => {
    alertMocks.saveMutate.mockImplementation((_payload, options) => {
      options?.onError?.({
        response: {
          data: {
            attr: "slack_channel_id",
            detail: "Slack channel is unavailable.",
          },
        },
      });
    });

    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Edit Checkout alerts" }));
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    expect(alertMocks.saveMutate).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Slack channel is unavailable.")).toBeVisible();
  });
});
