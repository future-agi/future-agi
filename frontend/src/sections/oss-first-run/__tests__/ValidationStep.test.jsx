import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import ValidationStep from "../ValidationStep";
import { LAUNCH_MODE } from "../constants";

const mockRefetch = vi.fn();
let mockData = null;
// The signed-in SDK URLs (useSdkUrls): null before sign-in and while loading.
const NO_SDK_URLS = { isLoading: false, apiUrl: null, tracesUrl: null };
let mockSdkUrls = NO_SDK_URLS;
let mockIsCloud = false;
// A bare spy, so a config that resets mock implementations cannot drop the
// returned value.
const mockUseSdkUrls = vi.fn();

vi.mock("src/api/ossSetup/oss-setup", () => ({
  useSetupChecks: () => ({
    data: mockData,
    isError: false,
    refetch: mockRefetch,
    errorUpdatedAt: 0,
  }),
}));

vi.mock("src/hooks/useSdkUrls", () => ({
  useSdkUrls: (options) => {
    mockUseSdkUrls(options);
    return mockSdkUrls;
  },
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: mockIsCloud }),
}));

// The URL the browser reaches the API on: FI_BASE_URL before sign-in, and
// until the signed-in SDK URLs arrive.
vi.mock("src/config-global", async (importOriginal) => ({
  ...(await importOriginal()),
  HOST_API: "http://localhost:8100/",
}));

const theme = createTheme({ palette: { amber: { 600: "#CA8A04" } } });

const check = (over) => ({
  id: "database",
  label: "Core application database",
  status: "passed",
  required: true,
  detail: "",
  fix: "",
  docs_url: "",
  ...over,
});

const STORAGE_DOWN = check({
  id: "storage",
  label: "Object storage service",
  status: "failed",
  detail: "Dataset uploads, exports and media will fail",
  fix: "Start it: `docker compose up -d minio`.",
  docs_url: "https://example.test/object-storage",
});

function renderStep(
  mode = LAUNCH_MODE.LIVE,
  onSwitchMode = vi.fn(),
  { authenticated = false, onContinue = vi.fn() } = {},
) {
  render(
    <ThemeProvider theme={theme}>
      <ValidationStep
        mode={mode}
        onSwitchMode={onSwitchMode}
        onContinue={onContinue}
        authenticated={authenticated}
      />
    </ThemeProvider>,
  );
  return onSwitchMode;
}

const SSL_LOCAL = check({
  id: "ssl",
  label: "SSL/TLS certificate",
  status: "skipped",
  required: false,
  detail:
    "Not needed on a local install: it is only reachable from this machine or a private network",
});

beforeEach(() => {
  vi.clearAllMocks();
  mockSdkUrls = NO_SDK_URLS;
  mockIsCloud = false;
  mockData = {
    status: "issues",
    mode: "live",
    checks: [check(), STORAGE_DOWN],
  };
});

describe("ValidationStep", () => {
  it("offers no way back once a launch mode is picked", async () => {
    renderStep();
    await waitFor(() =>
      expect(screen.getByText("Object storage service")).toBeInTheDocument(),
    );
    expect(screen.queryByRole("button", { name: "Back" })).toBeNull();
  });

  it("shows a one line remedy for a down check, linked to its docs", async () => {
    renderStep();
    const link = await screen.findByRole("link", {
      name: "Object storage service",
    });
    expect(link).toHaveAttribute("href", "https://example.test/object-storage");
    expect(
      await screen.findByText(/docker compose up -d minio/),
    ).toBeInTheDocument();
  });

  it("carries the remedy for a warning too, not only a failure", async () => {
    mockData = {
      status: "ok",
      mode: "experiment",
      checks: [
        check(),
        { ...STORAGE_DOWN, status: "warning", required: false },
      ],
    };
    renderStep(LAUNCH_MODE.EXPERIMENT);
    expect(
      await screen.findByText(/docker compose up -d minio/),
    ).toBeInTheDocument();
  });

  it("offers Test flight when a live launch is blocked, and switches mode", async () => {
    const onSwitchMode = renderStep();
    const button = await screen.findByRole("button", {
      name: "Continue with Test flight",
    });
    expect(screen.getByRole("button", { name: "Continue" })).toBeDisabled();
    fireEvent.click(button);
    expect(onSwitchMode).toHaveBeenCalledWith(LAUNCH_MODE.EXPERIMENT);
  });

  it("offers the way back to Production from a test flight", async () => {
    mockData = { status: "ok", mode: "experiment", checks: [check()] };
    const onSwitchMode = renderStep(LAUNCH_MODE.EXPERIMENT);
    const button = await screen.findByRole("button", {
      name: "Switch to Production",
    });
    fireEvent.click(button);
    expect(onSwitchMode).toHaveBeenCalledWith(LAUNCH_MODE.LIVE);
  });

  it("opens the operator's own mail client, not Gmail on the web", async () => {
    renderStep();
    const support = await screen.findByRole("link", {
      name: "Contact support",
    });
    expect(support.getAttribute("href")).toMatch(
      /^mailto:support@futureagi\.com\?/,
    );
  });

  it.each([
    ["standalone", "Standalone setup.", /one app container/],
    ["distributed", "Distributed setup.", /in its own container/],
    ["helm", "Helm setup.", /on Kubernetes/],
  ])("names the setup that is running (%s)", async (setup, title, phrase) => {
    mockData = { ...mockData, setup };
    renderStep();
    expect(await screen.findByText(title)).toBeInTheDocument();
    expect(screen.getByText(phrase)).toBeInTheDocument();
  });

  it("says nothing about the setup when an older server does not report it", async () => {
    renderStep();
    await screen.findByText("Object storage service");
    expect(screen.queryByTestId("oss-setup-kind")).toBeNull();
  });

  it.each(["nomad", "constructor"])(
    "says nothing about a setup this build does not know (%s)",
    async (setup) => {
      mockData = { ...mockData, setup };
      renderStep();
      await screen.findByText("Object storage service");
      expect(screen.queryByTestId("oss-setup-kind")).toBeNull();
    },
  );

  it("lets a local production launch through with SSL skipped", async () => {
    mockData = {
      status: "ok",
      mode: "live",
      setup: "standalone",
      checks: [check(), SSL_LOCAL],
    };
    renderStep();
    expect(
      await screen.findByText(/Not needed on a local install/),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Continue" })).toBeEnabled(),
    );
    expect(
      screen.queryByRole("button", { name: "Continue with Test flight" }),
    ).toBeNull();
  });

  it("folds the passing checks into the summary and keeps the rest in view", async () => {
    mockData = {
      status: "issues",
      mode: "live",
      checks: [check(), STORAGE_DOWN, SSL_LOCAL],
    };
    renderStep();
    await screen.findByText(
      "Fix the failed systems to continue with a production launch.",
    );
    expect(
      screen.getByText("1 ready · 1 failed · 1 optional"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Core application database")).toBeNull();
    expect(screen.getByText(STORAGE_DOWN.detail)).toBeInTheDocument();
    expect(
      screen.getByText(/Not needed on a local install/),
    ).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: /Onboard systems/, expanded: false }),
    );
    expect(screen.getByText("Core application database")).toBeInTheDocument();
  });

  it("shows the next steps once pre-flight is clear", async () => {
    mockData = { status: "ok", mode: "live", checks: [check(), SSL_LOCAL] };
    renderStep();
    expect(await screen.findByText("Next up")).toBeInTheDocument();
    expect(
      screen.getByText(/Create your account on the next screen/),
    ).toBeInTheDocument();
    expect(screen.getByText(/Open Keys in the sidebar/)).toBeInTheDocument();
    expect(
      screen.getByText("FI_BASE_URL=http://localhost:8100"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("FI_TRACES_URL=http://localhost:4318"),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Tracing guide" })).toHaveAttribute(
      "href",
      "https://docs.futureagi.com/docs/observe",
    );
  });

  it("sends the first trace to the collector the server reports", async () => {
    mockData = {
      status: "ok",
      mode: "live",
      setup: "standalone",
      collector_http_url: "http://localhost:4320",
      checks: [check()],
    };
    renderStep();
    expect(
      await screen.findByText("FI_TRACES_URL=http://localhost:4320"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("FI_BASE_URL=http://localhost:8100"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/localhost:4318/)).toBeNull();
  });

  it("asks the backend for the SDK URLs only once signed in", async () => {
    mockData = { status: "ok", mode: "live", checks: [check()] };
    renderStep();
    expect(await screen.findByText("Next up")).toBeInTheDocument();
    expect(mockUseSdkUrls).toHaveBeenCalledWith({ enabled: false });
    expect(mockUseSdkUrls).not.toHaveBeenCalledWith({ enabled: true });
  });

  it("takes both SDK URLs from the backend once signed in", async () => {
    mockSdkUrls = {
      isLoading: false,
      apiUrl: "https://api.example.com",
      tracesUrl: "https://otlp.example.com",
    };
    mockData = {
      status: "ok",
      mode: "live",
      collector_http_url: "http://localhost:4320",
      checks: [check()],
    };
    renderStep(LAUNCH_MODE.LIVE, vi.fn(), { authenticated: true });
    expect(
      await screen.findByText("FI_BASE_URL=https://api.example.com"),
    ).toBeInTheDocument();
    expect(mockUseSdkUrls).toHaveBeenCalledWith({ enabled: true });
    expect(
      screen.getByText("FI_TRACES_URL=https://otlp.example.com"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/localhost:8100|localhost:4320/)).toBeNull();
  });

  it("falls back to this page's API and the reported collector until the backend answers", async () => {
    mockSdkUrls = { ...NO_SDK_URLS, isLoading: true };
    mockData = {
      status: "ok",
      mode: "live",
      collector_http_url: "http://localhost:4320",
      checks: [check()],
    };
    renderStep(LAUNCH_MODE.LIVE, vi.fn(), { authenticated: true });
    expect(
      await screen.findByText("FI_BASE_URL=http://localhost:8100"),
    ).toBeInTheDocument();
    expect(mockUseSdkUrls).toHaveBeenCalledWith({ enabled: true });
    expect(
      screen.getByText("FI_TRACES_URL=http://localhost:4320"),
    ).toBeInTheDocument();
  });

  it("shows neither SDK URL on Future AGI Cloud", async () => {
    mockIsCloud = true;
    mockData = { status: "ok", mode: "live", checks: [check()] };
    renderStep(LAUNCH_MODE.LIVE, vi.fn(), { authenticated: true });
    expect(await screen.findByText("Next up")).toBeInTheDocument();
    expect(screen.getByText(/Send your first trace/)).toBeInTheDocument();
    expect(screen.queryByText(/FI_BASE_URL/)).toBeNull();
    expect(screen.queryByText(/FI_TRACES_URL/)).toBeNull();
  });

  it("does not ask a signed-in operator to create an account", async () => {
    mockData = { status: "ok", mode: "live", checks: [check()] };
    renderStep(LAUNCH_MODE.LIVE, vi.fn(), { authenticated: true });
    expect(
      await screen.findByText("Continue to your workspace."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Create your account/)).toBeNull();
  });

  it("sends people to sign in once the install has made an account", async () => {
    mockData = {
      status: "ok",
      mode: "live",
      account_exists: true,
      checks: [check()],
    };
    const onContinue = vi.fn();
    renderStep(LAUNCH_MODE.LIVE, vi.fn(), { onContinue });
    expect(
      await screen.findByText(/already has an account: sign in with it/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Create your account/)).toBeNull();
    const button = screen.getByRole("button", { name: "Continue" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    expect(onContinue).toHaveBeenCalledWith({ accountExists: true });
  });

  it("holds the next steps back while a production launch is blocked", async () => {
    renderStep();
    await screen.findByRole("button", { name: "Continue with Test flight" });
    expect(screen.queryByText("Next up")).toBeNull();
  });
});
