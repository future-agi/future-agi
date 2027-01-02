import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  MutationCache,
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import { handleError } from "src/utils/queryErrorHandler";
import SpendLimitCard from "../SpendLimitCard";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  orgLevel: 15,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mocks.orgLevel }),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mocks.get(...args),
    put: (...args) => mocks.put(...args),
  },
  endpoints: {
    settings: {
      v2: {
        deploymentInfo: "/usage/v2/deployment-info/",
        budgets: "/usage/v2/budgets/",
        usageOverview: "/usage/v2/usage-overview/",
      },
    },
  },
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: vi.fn(),
  };
});

// The server's error envelope (tfc/utils/api_errors.py build_error_envelope)
// as the shared client rejects it: the body itself, plus its status.
const refusal = (statusCode, type, code, message) => ({
  status: false,
  type,
  code,
  detail: message,
  message,
  error: message,
  result: message,
  statusCode,
  transportCode: statusCode >= 500 ? "ERR_BAD_RESPONSE" : "ERR_BAD_REQUEST",
});
const FAILED = refusal(
  503,
  "service_unavailable",
  "service_unavailable",
  "Service unavailable.",
);

// SpendLimitV2View.get for an organization that has set no limit. An old
// Pay-as-you-go plan answers with the name of the plan that replaces it.
const noLimitYet = (plan, defaultCap) => ({
  data: {
    status: true,
    result: {
      hard_cap_usd: null,
      alert_thresholds: [],
      default: { hard_cap_usd: defaultCap, alert_thresholds: [50, 80, 100] },
      plan,
    },
  },
});

// The card reads the limit, and before a new one is saved this month's spend.
const answerLimit = (reply) =>
  mocks.get.mockImplementation(async (url) =>
    url.includes("usage-overview")
      ? { data: { result: { total_estimated_cost: 0 } } }
      : reply,
  );

function renderCard() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
  const view = render(
    <QueryClientProvider client={queryClient}>
      <SpendLimitCard />
    </QueryClientProvider>,
  );
  return { ...view, queryClient, invalidateSpy };
}

async function renderCardWithErrorHandler(search = "") {
  const client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  window.history.replaceState({}, "", `/dashboard/settings/billing${search}`);
  render(<SpendLimitCard />, { queryClient: client });
  await waitFor(() =>
    expect(mocks.get).toHaveBeenCalledWith("/usage/v2/spend-limit/"),
  );
  await waitFor(() => expect(client.isFetching()).toBe(0));
  return client;
}

describe("SpendLimitCard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.orgLevel = 15;
  });

  afterEach(() => {
    window.history.replaceState({}, "", "/");
  });

  it("allows clearing an existing monthly spend limit by emptying the field and saving", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { hard_cap_usd: 500, alert_thresholds: [50, 80, 100] } },
    });
    mocks.put.mockResolvedValue({
      data: { result: { hard_cap_usd: null, alert_thresholds: [50, 80, 100] } },
    });

    const { invalidateSpy } = renderCard();

    const input = await screen.findByLabelText("Monthly spend limit (USD)");
    expect(input).toHaveValue("500");

    fireEvent.change(input, { target: { value: "" } });
    const saveBtn = screen.getByRole("button", { name: /Save spend limit/i });
    expect(saveBtn).toBeEnabled();

    fireEvent.click(saveBtn);
    expect(mocks.put).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole("button", { name: "Remove" }));

    await waitFor(() => {
      expect(mocks.put).toHaveBeenCalledWith("/usage/v2/spend-limit/", {
        hard_cap_usd: null,
      });
    });

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["v2-spend-limit"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["v2-budgets"],
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Monthly spend limit removed",
      { variant: "success" },
    );
  });

  it("provides a Remove limit button when a limit is set and invalidates v2-budgets", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { hard_cap_usd: 250, alert_thresholds: [80] } },
    });
    mocks.put.mockResolvedValue({
      data: { result: { hard_cap_usd: null, alert_thresholds: [80] } },
    });

    const { invalidateSpy } = renderCard();

    const removeBtn = await screen.findByRole("button", {
      name: /Remove limit/i,
    });
    fireEvent.click(removeBtn);
    expect(mocks.put).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole("button", { name: "Remove" }));

    await waitFor(() => {
      expect(mocks.put).toHaveBeenCalledWith("/usage/v2/spend-limit/", {
        hard_cap_usd: null,
      });
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["v2-budgets"],
    });
  });

  it("keeps Save disabled and hides Remove limit when no limit is set and input is empty", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { hard_cap_usd: null, alert_thresholds: [] } },
    });

    renderCard();

    const input = await screen.findByLabelText("Monthly spend limit (USD)");
    expect(input).toHaveValue("");
    expect(
      screen.getByRole("button", { name: /Save spend limit/i }),
    ).toBeDisabled();
    expect(
      screen.queryByRole("button", { name: /Remove limit/i }),
    ).not.toBeInTheDocument();
  });

  it("invalidates v2-budgets immediately after saving a new spend limit", async () => {
    answerLimit({
      data: { result: { hard_cap_usd: null, alert_thresholds: [] } },
    });
    mocks.put.mockResolvedValue({
      data: { result: { hard_cap_usd: 750, alert_thresholds: [] } },
    });

    const { invalidateSpy } = renderCard();

    const input = await screen.findByLabelText("Monthly spend limit (USD)");
    fireEvent.change(input, { target: { value: "750" } });
    fireEvent.click(screen.getByRole("button", { name: /Save spend limit/i }));

    await waitFor(() => {
      expect(mocks.put).toHaveBeenCalledWith("/usage/v2/spend-limit/", {
        hard_cap_usd: "750",
      });
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["v2-spend-limit"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["v2-budgets"],
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Monthly spend limit updated",
      { variant: "success" },
    );
  });

  const usual = { hard_cap_usd: null, alert_thresholds: [50, 80, 100] };

  it("names the early warnings of the saved limit", async () => {
    mocks.get.mockResolvedValue({
      data: {
        result: {
          hard_cap_usd: 40,
          alert_thresholds: [50, 80, 100],
          default: usual,
        },
      },
    });

    renderCard();

    expect(
      await screen.findByText(
        "Early warnings are set at 50% and 80% of this limit.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Warn at/ })).toBeNull();
  });

  const noWarning = {
    hard_cap_usd: 40,
    alert_thresholds: [100],
    default: usual,
  };

  // What the server has now: the limit, and its row in the budgets list.
  function serve(limit, { action = "pause", ...row } = {}) {
    mocks.get.mockImplementation(async (url) => ({
      data: {
        result: url.includes("/budgets/")
          ? {
              budgets: [
                { name: "My own", action: "pause", is_active: true },
                ...(limit.hard_cap_usd == null
                  ? []
                  : [
                      {
                        name: "Spend limit (hard cap)",
                        is_active: true,
                        action,
                        ...row,
                      },
                    ]),
              ],
            }
          : limit,
      },
    }));
    mocks.put.mockImplementation(async (_, body) => {
      const saved = { ...limit, ...body };
      serve(saved, { action });
      return { data: { result: saved } };
    });
  }
  const warnButton = () => screen.findByRole("button", { name: /^Warn at/ });
  const noButton = () =>
    expect(screen.queryByRole("button", { name: /^Warn at/ })).toBeNull();
  const NOTHING_ADDED = [
    "The limit was changed after this page was opened. No warnings were added.",
    { variant: "info" },
  ];

  it("adds the usual warnings and keeps an amount that changed after the page was read", async () => {
    serve(noWarning);
    renderCard();
    const button = await screen.findByRole("button", {
      name: "Warn at 50% and 80%",
    });
    expect(
      screen.getByText("No early warning is set for this limit."),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Monthly spend limit (USD)")).toHaveValue(
      "40",
    );

    // Somebody raised the limit meanwhile. The server keeps what is left out.
    serve({ ...noWarning, hard_cap_usd: 100 });
    fireEvent.click(button);

    expect(
      await screen.findByText(
        "Early warnings are set at 50% and 80% of this limit.",
      ),
    ).toBeInTheDocument();
    expect(mocks.put.mock.calls).toEqual([
      ["/usage/v2/spend-limit/", { alert_thresholds: [50, 80, 100] }],
    ]);
    expect(screen.getByLabelText("Monthly spend limit (USD)")).toHaveValue(
      "100",
    );
    expect(enqueueSnackbar.mock.calls).toEqual([
      ["Early warnings added", { variant: "success" }],
    ]);
  });

  it.each([
    ["is set to notices only", { action: "notify" }],
    ["is switched off", { is_active: false }],
  ])(
    "offers no button for a limit that %s, which saving warnings would turn into a pause",
    async (_, row) => {
      serve(noWarning, row);
      renderCard();

      expect(
        await screen.findByText("No early warning is set for this limit."),
      ).toBeInTheDocument();
      await waitFor(() =>
        expect(mocks.get).toHaveBeenCalledWith("/usage/v2/budgets/"),
      );
      noButton();
    },
  );

  it.each([
    [
      "set the limit to notices only",
      () => serve(noWarning, { action: "notify" }),
    ],
    [
      "chose other warnings",
      () => serve({ ...noWarning, alert_thresholds: [25, 90, 100] }),
    ],
    [
      "removed the limit",
      () => serve({ ...usual, alert_thresholds: [], default: usual }),
    ],
  ])("saves nothing when somebody %s meanwhile", async (_, change) => {
    serve(noWarning);
    renderCard();
    const button = await warnButton();

    change();
    fireEvent.click(button);

    await waitFor(() =>
      expect(enqueueSnackbar.mock.calls).toEqual([NOTHING_ADDED]),
    );
    expect(mocks.put).not.toHaveBeenCalled();
    await waitFor(noButton);
  });

  it("sends one request for two presses", async () => {
    serve(noWarning);
    renderCard();
    const button = await warnButton();

    fireEvent.click(button);
    fireEvent.click(button);

    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    expect(mocks.put).toHaveBeenCalledTimes(1);
  });

  it("saves nothing and shows the reason when the limit cannot be read again", async () => {
    serve(noWarning);
    renderCard();
    const button = await warnButton();

    mocks.get.mockRejectedValue(new Error("offline"));
    fireEvent.click(button);

    expect(await screen.findByText("offline")).toBeVisible();
    expect(mocks.put).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Monthly spend limit (USD)")).toHaveValue(
      "40",
    );
    await waitFor(() => expect(button).toBeEnabled());
  });

  it("shows why the server refused the warnings and reads the limit again", async () => {
    serve(noWarning);
    const { invalidateSpy } = renderCard();
    const button = await warnButton();

    mocks.put.mockRejectedValue({
      response: { data: { result: "Set a hard cap first." } },
    });
    fireEvent.click(button);

    expect(await screen.findByText("Set a hard cap first.")).toBeVisible();
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["v2-spend-limit"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["v2-budgets"] });
  });

  it("offers a member no button that the server refuses", async () => {
    mocks.orgLevel = 3;
    serve(noWarning);
    renderCard();

    expect(
      await screen.findByText("No early warning is set for this limit."),
    ).toBeInTheDocument();
    noButton();
  });

  describe("who may change it", () => {
    const reason =
      "Only an organization Owner or Admin can change the spend limit.";
    const controls = async () => [
      await screen.findByLabelText("Monthly spend limit (USD)"),
      screen.getByRole("button", { name: "Save spend limit" }),
      screen.getByRole("button", { name: "Remove limit" }),
    ];

    beforeEach(() => {
      mocks.get.mockResolvedValue({ data: { result: { hard_cap_usd: 500 } } });
    });
    afterEach(() => window.history.replaceState(null, "", "/"));

    it("tells a member before anything is typed", async () => {
      mocks.orgLevel = 3;
      renderCard();

      for (const control of await controls()) {
        expect(control).toBeDisabled();
        expect(control).toHaveAccessibleDescription(reason);
      }
      expect(screen.getByText(reason)).toBeVisible();
    });

    it.each([8, 15])("says nothing to level %s", async (level) => {
      mocks.orgLevel = level;
      renderCard();

      for (const control of await controls()) expect(control).toBeEnabled();
      expect(screen.queryByText(reason)).toBeNull();
    });

    it.each([
      [3, /Ask an organization Owner or Admin to save it/],
      [15, /Save below to apply this limit/],
    ])(
      "gives level %s the next step for a suggested limit",
      async (level, step) => {
        mocks.orgLevel = level;
        window.history.replaceState(null, "", "/?suggested_hard_cap=750");
        renderCard();

        expect(
          await screen.findByTestId("suggested-hard-cap-banner"),
        ).toHaveTextContent(step);
      },
    );
  });

  it.each([[[100]], [[50, 80, 100]]])(
    "claims no warning where notices are not sent (%s)",
    async (thresholds) => {
      mocks.get.mockImplementation(async (url) => ({
        data: {
          result: url.includes("deployment-info")
            ? { budget_notices_delivered: false }
            : { ...noWarning, alert_thresholds: thresholds },
        },
      }));
      renderCard();

      await screen.findByLabelText("Monthly spend limit (USD)");
      await waitFor(() =>
        expect(screen.queryByText(/early warning/i)).toBeNull(),
      );
    },
  );

  it.each([
    ["no limit", { hard_cap_usd: null, alert_thresholds: [] }],
    [
      "a contract's cap",
      { hard_cap_usd: 40, alert_thresholds: [], source: "contract" },
    ],
  ])("says nothing about warnings for %s", async (_, limit) => {
    mocks.get.mockResolvedValue({
      data: { result: { ...limit, default: usual } },
    });

    renderCard();

    await screen.findByLabelText("Monthly spend limit (USD)");
    expect(screen.queryByText(/early warning/i)).toBeNull();
  });

  it.each([
    ["Developer", "developer", null],
    ["an old Pay-as-you-go plan", "team", 87],
    ["an old Boost plan", "business", 450],
  ])("saves the first limit on %s", async (_name, plan, defaultCap) => {
    const unset = noLimitYet(plan, defaultCap);
    answerLimit(unset);
    // SpendLimitV2View.put answers with the limit in force, warnings included.
    mocks.put.mockImplementation(async (_url, body) => {
      const saved = {
        data: {
          status: true,
          result: {
            hard_cap_usd: body.hard_cap_usd,
            alert_thresholds: [50, 80, 100],
          },
        },
      };
      answerLimit(saved);
      return saved;
    });

    await renderCardWithErrorHandler();

    expect(await screen.findByTestId("spend-limit-card")).toHaveTextContent(
      "Plan and add-on fees do not count toward it.",
    );
    const input = screen.getByLabelText("Monthly spend limit (USD)");
    expect(input).toHaveValue("");
    fireEvent.change(input, { target: { value: "250" } });
    fireEvent.click(screen.getByRole("button", { name: "Save spend limit" }));

    await waitFor(() =>
      expect(mocks.put).toHaveBeenCalledWith("/usage/v2/spend-limit/", {
        hard_cap_usd: "250",
      }),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Monthly spend limit updated",
        { variant: "success" },
      ),
    );
    expect(input).toHaveValue("250");
  });

  it("says why a limit was not saved, and claims no success", async () => {
    answerLimit(noLimitYet("team", 87));
    mocks.put.mockRejectedValue(
      refusal(
        400,
        "validation_error",
        "invalid",
        "hard_cap_usd must be between $1 and $1000000",
      ),
    );

    await renderCardWithErrorHandler();
    fireEvent.change(
      await screen.findByLabelText("Monthly spend limit (USD)"),
      {
        target: { value: "2000000" },
      },
    );
    fireEvent.click(screen.getByRole("button", { name: "Save spend limit" }));

    expect(
      await screen.findByText("hard_cap_usd must be between $1 and $1000000"),
    ).toBeInTheDocument();
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      "Monthly spend limit updated",
      expect.anything(),
    );
  });

  it("still offers a suggested limit after a read that only failed", async () => {
    mocks.get.mockRejectedValue(FAILED);

    await renderCardWithErrorHandler("?suggested_hard_cap=700");

    expect(await screen.findByTestId("spend-limit-card")).toBeInTheDocument();
    expect(screen.getByLabelText("Monthly spend limit (USD)")).toHaveValue(
      "700",
    );
  });
});
