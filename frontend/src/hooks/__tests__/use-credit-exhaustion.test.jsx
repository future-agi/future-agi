import { afterEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "src/utils/test-utils";
import { paths } from "src/routes/paths";
import { useCreditExhaustion } from "../use-credit-exhaustion";

const navigate = vi.hoisted(() => vi.fn());

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => navigate,
}));
vi.mock("src/utils/PostHog/posthog", () => ({ trackPostHogEvent: vi.fn() }));

describe("useCreditExhaustion upgrade click", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    navigate.mockClear();
  });

  it("navigates in the current tab by default", () => {
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    const { result } = renderHook(() => useCreditExhaustion({ feature: "x" }));
    act(() => result.current.handleUpgradeClick());
    expect(navigate).toHaveBeenCalledWith(paths.dashboard.settings.pricing);
    expect(open).not.toHaveBeenCalled();
  });

  it("leads to the budgets when a budget has paused the usage", () => {
    const { result } = renderHook(() => useCreditExhaustion({ feature: "x" }));
    act(() => {
      result.current.handleError({ statusCode: 403, code: "BUDGET_PAUSED" });
    });
    act(() => result.current.handleUpgradeClick());
    expect(navigate).toHaveBeenCalledWith(paths.dashboard.settings.billing);
  });

  it("opens pricing in a new tab when asked to", () => {
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    const { result } = renderHook(() =>
      useCreditExhaustion({ feature: "x", openUpgradeInNewTab: true }),
    );
    act(() => result.current.handleUpgradeClick());
    expect(open).toHaveBeenCalledWith(
      paths.dashboard.settings.pricing,
      "_blank",
      "noopener,noreferrer",
    );
    expect(navigate).not.toHaveBeenCalled();
  });
});
