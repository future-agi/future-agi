import { MutationCache, QueryCache, QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { handleError } from "src/utils/queryErrorHandler";
import SpendLimitCard from "../SpendLimitCard";

const mockGet = vi.fn();
const mockPut = vi.fn();
const mockEnqueueSnackbar = vi.fn();

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => mockGet(...args),
      put: (...args) => mockPut(...args),
    },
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
    mockPut.mockReset();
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
    ["Developer", "developer", null],
    ["an old Pay-as-you-go plan", "team", 87],
    ["an old Boost plan", "business", 450],
  ])("saves the first limit on %s", async (_name, plan, defaultCap) => {
    const unset = noLimitYet(plan, defaultCap);
    mockGet.mockResolvedValue(unset);
    // SpendLimitV2View.put answers with the limit in force, warnings included.
    mockPut.mockImplementation(async (_url, body) => {
      const saved = {
        data: {
          status: true,
          result: {
            hard_cap_usd: body.hard_cap_usd,
            alert_thresholds: [50, 80, 100],
          },
        },
      };
      mockGet.mockResolvedValue(saved);
      return saved;
    });

    await renderCard();

    expect(await screen.findByTestId("spend-limit-card")).toHaveTextContent(
      "Plan and add-on fees do not count toward it.",
    );
    const input = screen.getByLabelText("Monthly hard cap (USD)");
    expect(input).toHaveValue("");
    fireEvent.change(input, { target: { value: "250" } });
    fireEvent.click(screen.getByRole("button", { name: "Save spend limit" }));

    await waitFor(() =>
      expect(mockPut).toHaveBeenCalledWith("/usage/v2/spend-limit/", {
        hard_cap_usd: 250,
      }),
    );
    await waitFor(() =>
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
        "Monthly spend limit updated",
        { variant: "success" },
      ),
    );
    expect(input).toHaveValue("250");
  });

  it("says why a limit was not saved, and claims no success", async () => {
    mockGet.mockResolvedValue(noLimitYet("team", 87));
    mockPut.mockRejectedValue(
      refusal(
        400,
        "validation_error",
        "invalid",
        "hard_cap_usd must be between $1 and $1000000",
      ),
    );

    await renderCard();
    fireEvent.change(await screen.findByLabelText("Monthly hard cap (USD)"), {
      target: { value: "2000000" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save spend limit" }));

    expect(
      await screen.findByText("hard_cap_usd must be between $1 and $1000000"),
    ).toBeInTheDocument();
    expect(mockEnqueueSnackbar).not.toHaveBeenCalledWith(
      "Monthly spend limit updated",
      expect.anything(),
    );
  });

  it("still offers a suggested limit after a read that only failed", async () => {
    mockGet.mockRejectedValue(FAILED);

    await renderCard("?suggested_hard_cap=700");

    expect(await screen.findByTestId("spend-limit-card")).toBeInTheDocument();
    expect(screen.getByLabelText("Monthly hard cap (USD)")).toHaveValue("700");
  });
});
