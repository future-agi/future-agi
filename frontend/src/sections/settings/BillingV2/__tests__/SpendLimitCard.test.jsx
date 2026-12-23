import { MutationCache, QueryCache, QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import { handleError } from "src/utils/queryErrorHandler";
import SpendLimitCard from "../SpendLimitCard";

const mockGet = vi.fn();
const mockEnqueueSnackbar = vi.fn();

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return {
    ...actual,
    default: { ...actual.default, get: (...args) => mockGet(...args) },
  };
});

const MESSAGE =
  "The monthly spend limit is not available on your current plan. " +
  "Use a Total Spend budget instead.";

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
const NOT_ON_THIS_PLAN = refusal(400, "validation_error", "invalid", MESSAGE);
const UNVERIFIED = refusal(
  503,
  "service_unavailable",
  "service_unavailable",
  "Could not verify your subscription right now. Please try again shortly.",
);

// SpendLimitV2View.get for a free organization that has set no limit.
const NO_LIMIT_YET = {
  data: {
    status: true,
    result: {
      hard_cap_usd: null,
      alert_thresholds: [],
      default: { hard_cap_usd: null, alert_thresholds: [50, 80, 100] },
      plan: "developer",
    },
  },
};

let client;

async function renderCard(search = "") {
  window.history.replaceState({}, "", `/dashboard/settings/billing${search}`);
  render(<SpendLimitCard />, { queryClient: client });
  await waitFor(() =>
    expect(mockGet).toHaveBeenCalledWith("/usage/v2/spend-limit/"),
  );
  await waitFor(() => expect(client.isFetching()).toBe(0));
}

describe("SpendLimitCard", () => {
  beforeEach(() => {
    mockGet.mockReset();
    mockEnqueueSnackbar.mockReset();
    client = new QueryClient({
      queryCache: new QueryCache({ onError: handleError }),
      mutationCache: new MutationCache({ onError: handleError }),
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
  });

  afterEach(() => {
    window.history.replaceState({}, "", "/");
  });

  it.each([
    ["on a plain visit", ""],
    ["with a suggested limit in the address", "?suggested_hard_cap=700"],
  ])(
    "is absent, without an error toast, where the plan has no limit: %s",
    async (_name, search) => {
      mockGet.mockRejectedValue(NOT_ON_THIS_PLAN);

      await renderCard(search);

      await waitFor(() =>
        expect(screen.queryByTestId("spend-limit-card")).toBeNull(),
      );
      expect(
        screen.queryByRole("button", { name: "Save spend limit" }),
      ).toBeNull();
      expect(mockEnqueueSnackbar).not.toHaveBeenCalled();
    },
  );

  it("is shown where the server answers, also before a limit is set", async () => {
    mockGet.mockResolvedValue(NO_LIMIT_YET);

    await renderCard();

    expect(await screen.findByTestId("spend-limit-card")).toBeInTheDocument();
    expect(screen.getByLabelText("Monthly hard cap (USD)")).toHaveValue("");
  });

  it("still offers a suggested limit after a read that only failed", async () => {
    mockGet.mockRejectedValue(UNVERIFIED);

    await renderCard("?suggested_hard_cap=700");

    expect(await screen.findByTestId("spend-limit-card")).toBeInTheDocument();
    expect(screen.getByLabelText("Monthly hard cap (USD)")).toHaveValue("700");
  });
});
