import { describe, it, expect, vi, beforeEach } from "vitest";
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
    const { default: PaymentMethods } = await import("../PaymentMethods");
    renderWithQuery(<PaymentMethods />);

    await waitFor(() => {
      expect(screen.getByText("Visa •••• 4242")).toBeInTheDocument();
    });

    await userEvent.click(screen.getByTitle("Remove card"));
    expect(
      screen.getByText(
        /This is your default card\. Choose another default, or future payments may fail\./,
      ),
    ).toBeInTheDocument();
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
