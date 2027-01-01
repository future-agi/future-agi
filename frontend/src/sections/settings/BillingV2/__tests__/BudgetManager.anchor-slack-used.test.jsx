import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import BudgetManager from "../BudgetManager";

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { ...mocks, delete: vi.fn() },
  endpoints: {
    settings: {
      v2: {
        budgets: "/budgets/",
        budgetDetail: (id) => `/budgets/${id}/`,
        deploymentInfo: "/deployment-info/",
        notifications: "/notifications/",
        usageOverview: "/usage-overview/",
      },
    },
  },
}));

const SLACK = "https://hooks.slack.com/services/T0/B0/x";
const scope = (value, label, unit) => ({
  value,
  label,
  unit,
  actions: ["notify", "warn", "pause"],
});
const BUDGETS = {
  budgets: [
    {
      id: 1,
      name: "Requests",
      scope: "gateway_requests",
      threshold_value: "10",
      action: "notify",
    },
    {
      id: 2,
      name: "Old name",
      scope: "ai_credits",
      threshold_value: "10",
      action: "notify",
      counted: false,
    },
  ],
  scopes: [
    scope("gateway_requests", "Gateway Requests", "requests"),
    scope("simulate_text_tokens", "Text Simulation", "tokens"),
    scope("observe_ingest_gb", "Observe Ingest", "GB"),
    scope("total_spend", "Total Spend", "USD"),
  ],
};

let usage;

beforeEach(() => {
  vi.clearAllMocks();
  usage = { dimensions: [] };
  mocks.get.mockImplementation(async (url) => {
    if (url === "/usage-overview/" && usage instanceof Error) throw usage;
    const result = {
      "/budgets/": BUDGETS,
      "/usage-overview/": usage,
    }[url];
    return { data: { result: result ?? {} } };
  });
  mocks.post.mockResolvedValue({ data: { result: { id: 3 } } });
  mocks.put.mockResolvedValue({ data: { result: { id: 1 } } });
});

const show = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <BudgetManager />
    </QueryClientProvider>,
  );

const openAdd = async () => {
  show();
  fireEvent.click(await screen.findByRole("button", { name: "Add Budget" }));
  fireEvent.change(screen.getByLabelText(/^Budget Name/), {
    target: { value: "New" },
  });
  fireEvent.change(screen.getByLabelText(/^Threshold/), {
    target: { value: "100" },
  });
};
const openEdit = async (index = 0) => {
  show();
  fireEvent.click(
    (await screen.findAllByRole("button", { name: "Edit budget" }))[index],
  );
};
const typeSlack = (value) =>
  fireEvent.change(screen.getByLabelText("Slack webhook address"), {
    target: { value },
  });
const press = (name) => fireEvent.click(screen.getByRole("button", { name }));

describe("The link to the budgets", () => {
  const scrollIntoView = vi.fn();
  const original = Element.prototype.scrollIntoView;

  beforeEach(() => {
    Element.prototype.scrollIntoView = scrollIntoView;
  });
  afterEach(() => {
    Element.prototype.scrollIntoView = original;
    window.location.hash = "";
  });

  it("leads to them once they are there", async () => {
    window.location.hash = "#budgets";
    show();
    expect(scrollIntoView).not.toHaveBeenCalled();

    const heading = await screen.findByText("Usage budgets");
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
    expect(scrollIntoView.mock.contexts[0]).toBe(
      document.getElementById("budgets"),
    );
    expect(document.getElementById("budgets")).toContainElement(heading);
  });

  it("moves nothing on a page that was opened without it", async () => {
    show();
    await screen.findByText("Usage budgets");
    expect(scrollIntoView).not.toHaveBeenCalled();
  });
});

describe("The Slack address of a budget", () => {
  it("is sent with a new budget", async () => {
    await openAdd();
    typeSlack(` ${SLACK} `);
    press("Create Budget");

    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith(
        "/budgets/",
        expect.objectContaining({ notify_slack_webhook: SLACK }),
      ),
    );
  });

  it("is left out of a new budget without one", async () => {
    await openAdd();
    press("Create Budget");

    await waitFor(() => expect(mocks.post).toHaveBeenCalled());
    expect(mocks.post.mock.calls[0][1]).toEqual({
      name: "New",
      scope: "gateway_requests",
      threshold_value: "100",
      action: "notify",
    });
  });

  it.each([
    "https://chat.example.org/hooks/x",
    "https://hooks.slack.com.example.org/x",
    "http://hooks.slack.com/services/x",
    "hooks.slack.com/services/x",
    `${SLACK}${"x".repeat(200)}`,
  ])("is refused before it is sent: %s", async (address) => {
    await openAdd();
    typeSlack(address);

    expect(
      screen.getByText(/Enter the address of an incoming webhook in Slack/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Create Budget" }),
    ).toBeDisabled();
  });

  it("is sent alone when nothing else of a saved budget changes", async () => {
    await openEdit();
    typeSlack(SLACK);
    press("Save Changes");

    await waitFor(() =>
      expect(mocks.put).toHaveBeenCalledWith("/budgets/1/", {
        notify_slack_webhook: SLACK,
      }),
    );
  });

  it("stays as it is saved when the field is empty, also after a failed save", async () => {
    mocks.put.mockRejectedValueOnce({});
    await openEdit();
    expect(
      screen.getByText(/An address that is saved is not shown here/),
    ).toBeInTheDocument();
    typeSlack(SLACK);
    press("Save Changes");
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Save Changes" }),
      ).toBeEnabled(),
    );

    typeSlack("");
    fireEvent.change(screen.getByLabelText(/^Threshold/), {
      target: { value: "20" },
    });
    press("Save Changes");

    await waitFor(() => expect(mocks.put).toHaveBeenCalledTimes(2));
    expect(mocks.put.mock.calls[1][1]).toEqual({ threshold_value: "20" });
  });
});

describe("What is already used, in the budget form", () => {
  const dimension = (key, current_usage) => ({ key, current_usage });
  const used = () => screen.queryByText(/^Used so far this month/);
  const choose = async (label) => {
    fireEvent.mouseDown(screen.getAllByRole("combobox")[0]);
    fireEvent.click(await screen.findByRole("option", { name: label }));
  };

  it("shows it and says when the threshold is already reached", async () => {
    usage = { dimensions: [dimension("gateway_requests", 57)] };
    await openAdd();

    expect(
      await screen.findByText("Used so far this month: 57 requests."),
    ).toBeInTheDocument();
    const threshold = screen.getByLabelText(/^Threshold/);
    expect(threshold).toHaveAccessibleDescription(/57 requests/);

    fireEvent.change(threshold, { target: { value: "57" } });
    expect(used()).toHaveTextContent("This threshold is already reached.");
    fireEvent.change(threshold, { target: { value: "" } });
    expect(used()).not.toHaveTextContent("already reached");
  });

  it("follows the scope, and keeps a small amount above zero", async () => {
    usage = {
      dimensions: [dimension("observe_ingest_gb", 0.00042)],
      total_estimated_cost: 12.5,
    };
    await openAdd();
    await choose("Total Spend");
    expect(
      await screen.findByText("Used so far this month: $12.50."),
    ).toBeInTheDocument();

    await choose("Observe Ingest");
    expect(used()).toHaveTextContent("0.00042 GB");
  });

  it("takes the usage that the plan counts under the other name", async () => {
    usage = { dimensions: [dimension("text_sim_tokens", 2000)] };
    await openAdd();
    await choose("Text Simulation");
    expect(
      await screen.findByText(/^Used so far this month: 2,000 tokens\./),
    ).toBeInTheDocument();
  });

  it.each([
    ["it was not read", "Total Spend", () => new Error("no answer")],
    [
      "the amounts are not known",
      "Total Spend",
      () => ({ amounts_unavailable: true, total_estimated_cost: 5 }),
    ],
    [
      "a part was not measured",
      "Total Spend",
      () => ({ kept_data_not_measured: ["2026-03"], total_estimated_cost: 5 }),
    ],
    ["there is no figure for it", "Observe Ingest", () => ({ dimensions: [] })],
    [
      "it is counted in two parts",
      "Text Simulation",
      () => ({
        dimensions: [
          dimension("text_sim_tokens", 5),
          dimension("simulate_text_tokens", 7),
        ],
      }),
    ],
  ])("shows no figure when %s", async (_, label, answer) => {
    usage = answer();
    await openAdd();
    await choose(label);
    await waitFor(() =>
      expect(mocks.get).toHaveBeenCalledWith("/usage-overview/"),
    );
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    expect(used()).toBeNull();
  });

  it("shows no figure for a budget that is compared with no usage", async () => {
    usage = { dimensions: [dimension("ai_credits", 57)] };
    await openEdit(1);
    await waitFor(() =>
      expect(mocks.get).toHaveBeenCalledWith("/usage-overview/"),
    );
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    expect(used()).toBeNull();
  });

  it("is asked for only when the form is open", async () => {
    show();
    await screen.findByText("Usage budgets");
    expect(mocks.get).not.toHaveBeenCalledWith("/usage-overview/");
  });
});
