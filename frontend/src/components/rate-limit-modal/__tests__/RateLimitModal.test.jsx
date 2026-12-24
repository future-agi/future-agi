import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import UploadLimitNotification from "../RateLimitModal";

const mocks = vi.hoisted(() => ({
  socket: new EventTarget(),
  navigate: vi.fn(),
  get: vi.fn(),
  post: vi.fn(),
  deploymentMode: "cloud",
}));

vi.mock("src/hooks/use-socket", () => ({
  useSocket: () => ({ socket: mocks.socket }),
}));

vi.mock("react-router", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
  };
});

vi.mock("src/utils/axios", () => ({
  default: {
    get: (url, ...args) =>
      url === "/api/deployment-info/"
        ? Promise.resolve({ data: { result: { mode: mocks.deploymentMode } } })
        : mocks.get(url, ...args),
    post: (...args) => mocks.post(...args),
  },
  endpoints: {
    settings: {
      v2: {
        deploymentInfo: "/api/deployment-info/",
        plansAndAddons: "/usage/v2/plans-and-addons/",
        upgradeToPayg: "/usage/v2/upgrade-to-payg/",
      },
    },
  },
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));

const theme = createTheme({
  palette: {
    primary: {
      main: "#6f4ef2",
      lighter: "#ede8ff",
    },
    red: {
      500: "#f04438",
    },
    pink: {
      500: "#ec4899",
    },
  },
});

describe("UploadLimitNotification", () => {
  beforeEach(() => {
    mocks.socket = new EventTarget();
    mocks.deploymentMode = "cloud";
    mocks.navigate.mockReset();
    mocks.get.mockResolvedValue({
      data: {
        result: {
          current_plan: "free",
          tiers: [
            {
              key: "free",
              display_name: "Free",
              platform_fee_monthly: 0,
              features: {
                monitors: 3,
                retention_traces_days: 30,
              },
            },
            {
              key: "payg",
              display_name: "Pay-as-you-go",
              platform_fee_monthly: 0,
              features: {
                monitors: -1,
                has_agentic_eval: true,
              },
            },
          ],
          addons: [
            {
              key: "enterprise",
              display_name: "Enterprise",
              platform_fee_monthly: 2000,
              features: {
                monitors: -1,
                has_scim: true,
              },
            },
          ],
        },
      },
    });
    mocks.post.mockResolvedValue({
      data: {
        result: {
          checkout_url: "https://checkout.stripe.test/session",
        },
      },
    });
  });

  it("renders a notification safely for an older worker's structured title and description", async () => {
    const qc = new QueryClient();
    render(
      <QueryClientProvider client={qc}>
        <UploadLimitNotification />
      </QueryClientProvider>,
      { theme },
    );
    act(() => {
      mocks.socket.dispatchEvent(
        new MessageEvent("message", {
          data: JSON.stringify({
            alert_title: { label: "Synthetic" },
            alert_description: { detail: "Structured description" },
          }),
        }),
      );
    });
    expect(await screen.findByText("Notification")).toBeInTheDocument();
  });

  // As usage_entries.py sends them: a rate limit names its type, a reached
  // resource limit does not.
  const rateLimit = (window, duration) => ({
    type: "rate_limit_notification",
    alert_title: `${window} Turing large evaluator limit reached.`,
    alert_description: `You have reached the ${window.toLowerCase()} turing large evaluator limit. Please Try again in 1 ${duration}.`,
    subscription_title: `Want to process more data per ${duration}?`,
    subscription_description:
      "Upgrade your plan or contact sales to increase your API limits.",
  });
  const datasetLimit = {
    alert_title: "Dataset limit reached.",
    alert_description:
      "Error occured while uploading. Your current plan supports only 3 dataset. To add more, please upgrade your plan. ",
    subscription_title: "Want to add more dataset?",
    subscription_description: "Upgrade your plan to add more dataset.",
  };

  const showNotices = () =>
    render(
      <QueryClientProvider client={new QueryClient()}>
        <UploadLimitNotification />
      </QueryClientProvider>,
      { theme },
    );
  const report = (message) =>
    act(() => {
      mocks.socket.dispatchEvent(
        new MessageEvent("message", { data: JSON.stringify(message) }),
      );
    });
  // The alert opens 500 ms after its message.
  const afterTheDelay = () =>
    act(() => new Promise((done) => setTimeout(done, 700)));
  const close = async (message) => {
    await screen.findByText(message.alert_title);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("alert")).toBeNull();
  };

  it("keeps closed rate limits closed while their refused calls go on", async () => {
    const minutely = rateLimit("Minutely", "minute");
    const hourly = rateLimit("Hourly", "hour");
    showNotices();
    report(minutely);
    await close(minutely);

    // Another limit is news.
    report(hourly);
    await close(hourly);

    // One message comes per refused call, and the two limits take turns.
    report(minutely);
    report(hourly);
    await afterTheDelay();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("does not bring back an alert closed while more of its messages wait to show", async () => {
    const hourly = rateLimit("Hourly", "hour");
    showNotices();
    report(hourly);
    await screen.findByText(hourly.alert_title);
    report(hourly);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await afterTheDelay();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows a reached resource limit again every time a person runs into it", async () => {
    showNotices();
    report(datasetLimit);
    await close(datasetLimit);

    report(datasetLimit);
    expect(await screen.findByText("Dataset limit reached.")).toBeVisible();
  });

  it.each(["oss", "ee"])(
    "offers no upgrade on a self-hosted install (%s)",
    async (mode) => {
      mocks.deploymentMode = mode;
      // lazyWithRetry counts the dialogs being fetched ahead here. Let those of
      // the tests before this one finish, then forget them.
      await waitFor(() => expect(window.__fagiHoverPreloads || 0).toBe(0));
      delete window.__fagiHoverPreloads;
      showNotices();
      report(rateLimit("Hourly", "hour"));
      expect(
        await screen.findByText("Hourly Turing large evaluator limit reached."),
      ).toBeInTheDocument();
      await afterTheDelay();
      expect(screen.queryByText("Upgrade now")).toBeNull();
      // Nobody can open the pricing dialog there, so it is not fetched ahead.
      expect(window.__fagiHoverPreloads).toBeUndefined();
    },
  );

  const openUpgradeDialog = async () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <UploadLimitNotification />
      </QueryClientProvider>,
      { theme },
    );
    act(() => {
      mocks.socket.dispatchEvent(
        new MessageEvent("message", {
          data: JSON.stringify({
            type: "rate_limit_notification",
            alert_title: "Limit reached.",
            alert_description: "You have reached a limit.",
            subscription_title: "Want to process more data per minute?",
            subscription_description: "Upgrade to continue immediately.",
          }),
        }),
      );
    });
    fireEvent.click(await screen.findByText("Upgrade now"));
  };

  it("sends a Developer organization to the plans page instead of showing the old plans", async () => {
    mocks.post.mockClear();
    mocks.get.mockResolvedValue({
      data: {
        result: {
          current_plan: "developer",
          tiers: [
            { key: "developer", display_name: "Developer", features: {} },
            { key: "team", display_name: "Team", features: {} },
            { key: "business", display_name: "Business", features: {} },
            { key: "enterprise", display_name: "Enterprise", features: {} },
          ],
          addons: [],
        },
      },
    });
    await openUpgradeDialog();

    expect(
      await screen.findByText(
        "Compare Developer, Team, Business, Enterprise and choose the plan that fits your usage.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("Free plan")).not.toBeInTheDocument();
    expect(screen.queryByText("Pay-as-you-go")).not.toBeInTheDocument();
    expect(screen.queryByText("Upgrade to PAYG")).not.toBeInTheDocument();
    expect(screen.getByText("Contact us")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "See plans" }));
    expect(mocks.navigate).toHaveBeenCalledWith("/dashboard/settings/pricing");
    // The old button starts the old Pay-as-you-go checkout.
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("offers no purchase when the current plan could not be read", async () => {
    mocks.get.mockRejectedValue({ message: "Network Error" });
    await openUpgradeDialog();

    expect(
      await screen.findByRole("button", { name: "See plans" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Upgrade to PAYG")).not.toBeInTheDocument();
  });

  it("opens pricing dialog from upgrade CTA without routing away", async () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <UploadLimitNotification />
      </QueryClientProvider>,
      { theme },
    );

    act(() => {
      mocks.socket.dispatchEvent(
        new MessageEvent("message", {
          data: JSON.stringify({
            type: "rate_limit_notification",
            alert_title: "Minutely Turing large evaluator limit reached.",
            alert_description:
              "You have reached the minutely turing large evaluator limit.",
            subscription_title: "Want to process more data per minute?",
            subscription_description: "Upgrade to continue immediately.",
          }),
        }),
      );
    });

    const upgradeLink = await screen.findByText("Upgrade now");

    fireEvent.click(upgradeLink);

    expect(
      await screen.findByText("Want to process more data per minute?"),
    ).toBeInTheDocument();
    expect(screen.getByText("Upgrade to PAYG")).toBeInTheDocument();
    expect(screen.getByText("Usage-based")).toBeInTheDocument();
    expect(screen.getByText("No monthly platform fee")).toBeInTheDocument();
    expect(mocks.get).toHaveBeenCalledWith("/usage/v2/plans-and-addons/");
    await waitFor(() => expect(mocks.navigate).not.toHaveBeenCalled());
  });
});
