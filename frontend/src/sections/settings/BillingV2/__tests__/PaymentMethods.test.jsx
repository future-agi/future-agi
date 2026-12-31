import { afterEach, describe, it, expect, vi, beforeEach } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor } from "src/utils/test-utils";
import {
  MutationCache,
  QueryCache,
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
// The app's own global query/mutation error handler, so these tests exercise
// the same double-toast surface that prod users hit.
import { handleError } from "src/utils/queryErrorHandler";

const mockGet = vi.fn();
const mockPost = vi.fn();
const mockDelete = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
    delete: (...args) => mockDelete(...args),
  },
  endpoints: {
    settings: {
      v2: {
        paymentMethods: "/usage/v2/payment-methods/",
        paymentMethodSetupIntent: "/usage/v2/payment-methods/setup-intent/",
        paymentMethodDefault: (id) =>
          `/usage/v2/payment-methods/${id}/default/`,
        paymentMethodDelete: (id) => `/usage/v2/payment-methods/${id}/`,
      },
    },
  },
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: vi.fn(),
  };
});

function renderWithQuery(ui) {
  const qc = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

const MOCK_CARDS = {
  data: {
    result: [
      {
        id: "pm_abc",
        brand: "Visa",
        last4: "4242",
        exp_month: 12,
        exp_year: 2028,
        is_default: true,
      },
    ],
  },
};

describe("PaymentMethods — the automatic reload card follows the default card", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("makes the reload card read its card again after the default changes", async () => {
    let defaultCard = "pm_old";
    mockGet.mockImplementation((url) =>
      Promise.resolve({
        data: {
          result: url.includes("auto-reload")
            ? { available: true, default_payment_method_id: defaultCard }
            : [
                { id: "pm_old", brand: "visa", last4: "4242" },
                { id: "pm_new", brand: "mastercard", last4: "4444" },
              ].map((card) => ({
                ...card,
                is_default: card.id === defaultCard,
              })),
        },
      }),
    );
    mockPost.mockImplementation(async () => {
      defaultCard = "pm_new";
      return { data: { status: true } };
    });
    const reloadReads = () =>
      mockGet.mock.calls.filter(([url]) => url.includes("auto-reload")).length;

    const { default: PaymentMethods } = await import("../PaymentMethods");
    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    renderWithQuery(
      <>
        <AutoReloadSettingsCard />
        <PaymentMethods />
      </>,
    );
    await screen.findByText("Automatic Credit Reload");
    expect(reloadReads()).toBe(1);

    await userEvent.click(
      await screen.findByRole("button", { name: "Set default" }),
    );
    await waitFor(() => expect(reloadReads()).toBe(2));
  });
});

describe("PaymentMethods — single-toast on remove (TH-4510)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGet.mockResolvedValue(MOCK_CARDS);
  });

  it("shows exactly one warning toast when delete fails", async () => {
    // Axios interceptor flattens errors; mimic that rejection shape.
    mockDelete.mockRejectedValue({
      result: "Cannot remove the only payment method on a paid plan.",
      statusCode: 400,
    });

    const { default: PaymentMethods } = await import("../PaymentMethods");
    renderWithQuery(<PaymentMethods />);

    await waitFor(() => {
      expect(screen.getByText("Visa •••• 4242")).toBeInTheDocument();
    });

    await userEvent.click(screen.getByTitle("Remove card"));
    await userEvent.click(screen.getByRole("button", { name: "Remove" }));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Cannot remove the only payment method on a paid plan.",
      { variant: "error" },
    );
  });

  it("shows the backend reason, not a generic fallback, when available", async () => {
    mockDelete.mockRejectedValue({
      result: "Stripe error: card already detached.",
      statusCode: 400,
    });

    const { default: PaymentMethods } = await import("../PaymentMethods");
    renderWithQuery(<PaymentMethods />);

    await waitFor(() => {
      expect(screen.getByText("Visa •••• 4242")).toBeInTheDocument();
    });

    await userEvent.click(screen.getByTitle("Remove card"));
    await userEvent.click(screen.getByRole("button", { name: "Remove" }));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Stripe error: card already detached.",
        { variant: "error" },
      );
    });
  });

  it("warns in the confirm dialog when removing the default card", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: [
          ...MOCK_CARDS.data.result,
          { id: "pm_other", brand: "Mastercard", last4: "1111" },
        ],
      },
    });
    const { default: PaymentMethods } = await import("../PaymentMethods");
    renderWithQuery(<PaymentMethods />);

    await waitFor(() => {
      expect(screen.getByText("Visa •••• 4242")).toBeInTheDocument();
    });

    await userEvent.click(screen.getAllByTitle("Remove card")[0]);
    expect(
      screen.getByText(
        "Remove Visa •••• 4242? This is your default card. Choose another default, or future payments may fail. This cannot be undone.",
      ),
    ).toBeInTheDocument();
  });

  it.each([false, undefined])(
    "offers no other default for the only card (paid plan: %s)",
    async (isPaidPlan) => {
      const { default: PaymentMethods } = await import("../PaymentMethods");
      renderWithQuery(<PaymentMethods isPaidPlan={isPaidPlan} />);
      await userEvent.click(await screen.findByTitle("Remove card"));

      expect(
        screen.getByText(
          "Remove Visa •••• 4242? This is your only card, so future payments may fail. This cannot be undone.",
        ),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Remove" })).toBeEnabled();
    },
  );

  it("asks for another card before the only one of a paid plan is removed", async () => {
    const { default: PaymentMethods } = await import("../PaymentMethods");
    renderWithQuery(<PaymentMethods isPaidPlan />);
    await userEvent.click(await screen.findByTitle("Remove card"));

    expect(
      screen.getByText(
        "Visa •••• 4242 is your only card, and a paid plan needs one. Add another card, then remove this one.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Remove" }),
    ).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Add card" }));

    expect(await screen.findByText("Add Payment Method")).toBeInTheDocument();
    expect(mockDelete).not.toHaveBeenCalled();
  });

  it("omits the default-card warning when removing a non-default card", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: [
          {
            id: "pm_default",
            brand: "Visa",
            last4: "4242",
            exp_month: 12,
            exp_year: 2028,
            is_default: true,
          },
          {
            id: "pm_other",
            brand: "Mastercard",
            last4: "1111",
            exp_month: 6,
            exp_year: 2029,
            is_default: false,
          },
        ],
      },
    });

    const { default: PaymentMethods } = await import("../PaymentMethods");
    renderWithQuery(<PaymentMethods />);

    await waitFor(() => {
      expect(screen.getByText("Mastercard •••• 1111")).toBeInTheDocument();
    });

    const removeButtons = screen.getAllByTitle("Remove card");
    await userEvent.click(removeButtons[1]);
    expect(screen.getByText(/Remove Mastercard •••• 1111\?/)).toBeInTheDocument();
    expect(
      screen.queryByText(/This is your default card/),
    ).not.toBeInTheDocument();
  });

  it("shows a notice when cards exist without a default and does not auto-switch", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: [
          {
            id: "pm_1",
            brand: "Visa",
            last4: "4242",
            exp_month: 12,
            exp_year: 2028,
            is_default: false,
          },
        ],
      },
    });

    const { default: PaymentMethods } = await import("../PaymentMethods");
    renderWithQuery(<PaymentMethods />);

    expect(
      await screen.findByText("No default card. Choose one to use for payments."),
    ).toBeInTheDocument();
    expect(mockPost).not.toHaveBeenCalled();
  });

  it.each([
    ["removed", "Remove card"],
    ["made the default", "Set default"],
  ])("reads reload again when a card was %s", async (_how, action) => {
    mockGet.mockResolvedValue({
      data: {
        result: [{ ...MOCK_CARDS.data.result[0], is_default: false }],
      },
    });
    mockPost.mockResolvedValue({});
    mockDelete.mockResolvedValue({});
    const readReload = vi.fn().mockResolvedValue({});
    const Reload = () => {
      useQuery({ queryKey: ["v2-auto-reload"], queryFn: readReload });
      useQuery({ queryKey: ["gateway-credits"], queryFn: readReload });
      return null;
    };
    const { default: PaymentMethods } = await import("../PaymentMethods");
    renderWithQuery(
      <>
        <Reload />
        <PaymentMethods />
      </>,
    );
    await screen.findByText("Visa •••• 4242");
    expect(readReload).toHaveBeenCalledTimes(2);

    if (action === "Remove card") {
      await userEvent.click(screen.getByTitle(action));
      await userEvent.click(screen.getByRole("button", { name: "Remove" }));
    } else {
      await userEvent.click(screen.getByRole("button", { name: action }));
    }

    await waitFor(() => expect(readReload).toHaveBeenCalledTimes(4));
  });
});

describe("PaymentMethods — a card past its date", () => {
  const card = (id, expiry, isDefault) => ({
    id,
    brand: "visa",
    last4: id,
    exp_month: expiry?.[0],
    exp_year: expiry?.[1],
    is_default: isDefault,
  });
  const show = async (...cards) => {
    mockGet.mockResolvedValue({ data: { result: cards } });
    const { default: PaymentMethods } = await import("../PaymentMethods");
    renderWithQuery(<PaymentMethods />);
    await screen.findByText(`Visa •••• ${cards[0].id}`);
  };
  const notice = () => screen.queryByTestId("expired-default-card-notice");

  beforeEach(() => {
    vi.clearAllMocks();
    vi.useFakeTimers({
      toFake: ["Date"],
      now: new Date("2026-12-31T12:00:00Z"),
    });
  });
  afterEach(() => vi.useRealTimers());

  it("warns when the only card, the default one, has expired", async () => {
    await show(card("1111", [11, 2026], true));

    expect(screen.getByText("Expired")).toBeInTheDocument();
    expect(notice()).toHaveTextContent(
      "Your default card, Visa •••• 1111, has expired, so payments may fail. Add a new card.",
    );
  });

  it.each([
    [
      "Choose another default card, or add a new one.",
      "a good card",
      [1, 2028],
    ],
    ["Add a new card.", "only expired cards", [2, 2020]],
  ])("says %s with %s besides it", async (advice, _, expiry) => {
    await show(card("1111", [11, 2026], true), card("2222", expiry, false));

    expect(notice()).toHaveTextContent(`so payments may fail. ${advice}`);
  });

  it("marks another expired card and gives no warning about payments", async () => {
    await show(card("1111", [1, 2028], true), card("2222", [2, 2020], false));

    expect(screen.getAllByText("Expired")).toHaveLength(1);
    expect(notice()).not.toBeInTheDocument();
  });

  it.each([
    ["in its last month", [12, 2026]],
    ["without a date", undefined],
  ])("does not call a card %s expired", async (_, expiry) => {
    await show(card("1111", expiry, true));

    expect(screen.queryByText("Expired")).not.toBeInTheDocument();
    expect(notice()).not.toBeInTheDocument();
  });
});
