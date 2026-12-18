import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CAPABILITY } from "src/hooks/useCapabilities";
import axios, { endpoints } from "src/utils/axios";
import {
  LANGFUSE_IMPORT_CAPABILITY,
  LANGFUSE_UNSUPPORTED_NOTICE,
  PLATFORMS,
  UNLISTED_DESTINATIONS,
  isDestinationListed,
  isLangfuseImportSupported,
  offeredPlatforms,
} from "../constants";
import StepPlatformSelect from "../AddIntegrationWizard/StepPlatformSelect";
import AddIntegrationWizard from "../AddIntegrationWizard";

const mockAllowedCapabilities = new Set([CAPABILITY.ERROR_FEED]);
const mockCapabilityOverrides = new Map();

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn(),
    },
  };
});

vi.mock("src/hooks/useCapabilities", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useFeatureAllowed: (cap) => {
      if (mockCapabilityOverrides.has(cap)) {
        return mockCapabilityOverrides.get(cap);
      }
      return {
        allowed: mockAllowedCapabilities.has(cap),
        isKnown: cap === CAPABILITY.ERROR_FEED,
        isLoading: false,
      };
    },
  };
});

vi.mock("../PlatformLogo", () => ({
  default: ({ platform }) => <span data-testid={`logo-${platform}`} />,
}));

const OFFERED_INTEGRATIONS = [
  { id: "langfuse", name: "Langfuse", installFlow: false },
  { id: "datadog", name: "Datadog", installFlow: false },
  { id: "posthog", name: "PostHog", installFlow: false },
  { id: "mixpanel", name: "Mixpanel", installFlow: false },
  { id: "cloud_storage", name: "Cloud Storage", installFlow: false },
  { id: "slack", name: "Slack", installFlow: true },
  { id: "github", name: "GitHub", installFlow: true },
  { id: "linear", name: "Linear", installFlow: false },
];

const renderWithProviders = (ui) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={createTheme()}>{ui}</ThemeProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
};

describe("Native observability and alerting integrations availability", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockAllowedCapabilities.add(CAPABILITY.ERROR_FEED);
    mockCapabilityOverrides.clear();
    axios.get.mockResolvedValue({
      data: { status: true, result: { connections: [], metadata: {} } },
    });
  });

  it("exposes Langfuse and supported platforms, hides unlisted destinations, and gates Linear on ERROR_FEED", () => {
    const githubEntries = PLATFORMS.filter((p) => p.id === "github");
    expect(githubEntries).toHaveLength(1);

    expect(UNLISTED_DESTINATIONS).not.toContain("langfuse");
    expect(UNLISTED_DESTINATIONS).toEqual(
      expect.arrayContaining([
        "pagerduty",
        "message_queue",
        "cloud_storage/azure_blob",
        "cloud_storage/gcs",
      ]),
    );
    expect(isDestinationListed("langfuse")).toBe(true);
    expect(isDestinationListed("cloud_storage", "s3")).toBe(true);
    expect(isDestinationListed("cloud_storage", "azure_blob")).toBe(false);
    expect(isDestinationListed("cloud_storage", "gcs")).toBe(false);

    const withErrorFeed = offeredPlatforms(() => true).map((p) => p.id);
    expect(withErrorFeed).toEqual(OFFERED_INTEGRATIONS.map((p) => p.id));

    const withoutErrorFeed = offeredPlatforms(() => false).map((p) => p.id);
    expect(withoutErrorFeed).not.toContain("linear");
    expect(withoutErrorFeed).toContain("langfuse");
    expect(withoutErrorFeed).toContain("datadog");
  });

  it("renders Langfuse and offered platforms clickable in StepPlatformSelect without Coming Soon and hides unlisted destinations", () => {
    const onUpdate = vi.fn();
    const onNext = vi.fn();
    const onSelectInstall = vi.fn();

    renderWithProviders(
      <StepPlatformSelect
        data={{ platform: "" }}
        onUpdate={onUpdate}
        onNext={onNext}
        onSelectInstall={onSelectInstall}
        langfuseImportSupported
      />,
    );

    expect(screen.getByText("Langfuse")).toBeInTheDocument();
    expect(screen.queryByText("PagerDuty")).toBeNull();
    expect(screen.queryByText("Message Queue")).toBeNull();
    expect(screen.queryByText("Coming Soon")).toBeNull();

    for (const expected of OFFERED_INTEGRATIONS) {
      onUpdate.mockClear();
      onNext.mockClear();
      onSelectInstall.mockClear();

      const label = screen.getByText(expected.name);
      fireEvent.click(label);

      if (expected.installFlow) {
        expect(onSelectInstall).toHaveBeenCalledWith(expected.id);
      } else {
        expect(onUpdate).toHaveBeenCalledWith({ platform: expected.id });
        expect(onNext).toHaveBeenCalledTimes(1);
      }
    }
  });

  it("opens the four-step import wizard when runtime probe confirms Langfuse import is available", async () => {
    renderWithProviders(
      <AddIntegrationWizard
        open
        onClose={vi.fn()}
        initialPlatform=""
        onSelectInstall={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(axios.get).toHaveBeenCalledWith(
        endpoints.integrations.connections.list,
        expect.objectContaining({
          params: { platform: "langfuse", page_size: 1 },
        }),
      );
    });

    await waitFor(() => {
      fireEvent.click(screen.getByText("Langfuse"));
      expect(
        screen.getByText("Enter your Langfuse API credentials"),
      ).toBeInTheDocument();
    });

    expect(screen.getByText("Platform")).toBeInTheDocument();
    expect(screen.getByText("Credentials")).toBeInTheDocument();
    expect(screen.getByText("Project")).toBeInTheDocument();
    expect(screen.getByText("Sync Settings")).toBeInTheDocument();
  });

  it("never treats static client endpoint paths as runtime Langfuse support", () => {
    expect(isLangfuseImportSupported(null)).toBe(false);
    expect(isLangfuseImportSupported(endpoints.integrations)).toBe(false);
    expect(
      isLangfuseImportSupported({
        features: { [LANGFUSE_IMPORT_CAPABILITY]: { allowed: false } },
      }),
    ).toBe(false);
    expect(
      isLangfuseImportSupported({
        features: { [LANGFUSE_IMPORT_CAPABILITY]: { allowed: true } },
      }),
    ).toBe(true);
    expect(isLangfuseImportSupported({ supported: true })).toBe(true);
  });

  it("shows the unsupported-deployment notice in AddIntegrationWizard when Langfuse import routes return 404 at runtime", async () => {
    axios.get.mockRejectedValue({
      response: { status: 404, data: { detail: "Not found." } },
    });

    renderWithProviders(
      <AddIntegrationWizard
        open
        onClose={vi.fn()}
        initialPlatform=""
        onSelectInstall={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(
        screen.getByTestId("langfuse-unsupported-notice"),
      ).toHaveTextContent(LANGFUSE_UNSUPPORTED_NOTICE);
    });

    fireEvent.click(screen.getByText("Langfuse"));
    expect(
      screen.queryByText("Enter your Langfuse API credentials"),
    ).not.toBeInTheDocument();
  });

  it("shows the unsupported-deployment notice when AddIntegrationWizard opens directly on Langfuse and the deployment lacks the route", async () => {
    axios.get.mockRejectedValue({
      response: { status: 501, data: { detail: "Not implemented." } },
    });

    renderWithProviders(
      <AddIntegrationWizard
        open
        onClose={vi.fn()}
        initialPlatform="langfuse"
        onSelectInstall={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(
        screen.getByTestId("langfuse-unsupported-notice"),
      ).toHaveTextContent(LANGFUSE_UNSUPPORTED_NOTICE);
    });
    expect(
      screen.queryByText("Enter your Langfuse API credentials"),
    ).not.toBeInTheDocument();
  });

  it("respects an explicit server capability denial without probing the route", async () => {
    mockCapabilityOverrides.set(LANGFUSE_IMPORT_CAPABILITY, {
      allowed: false,
      isKnown: true,
      isLoading: false,
    });

    renderWithProviders(
      <AddIntegrationWizard
        open
        onClose={vi.fn()}
        initialPlatform=""
        onSelectInstall={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(
        screen.getByTestId("langfuse-unsupported-notice"),
      ).toHaveTextContent(LANGFUSE_UNSUPPORTED_NOTICE);
    });
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("hides Linear in StepPlatformSelect when ERROR_FEED capability is denied", () => {
    mockAllowedCapabilities.delete(CAPABILITY.ERROR_FEED);
    try {
      renderWithProviders(
        <StepPlatformSelect
          data={{ platform: "" }}
          onUpdate={vi.fn()}
          onNext={vi.fn()}
          onSelectInstall={vi.fn()}
          langfuseImportSupported
        />,
      );

      expect(screen.queryByText("Linear")).toBeNull();
      expect(screen.getByText("Langfuse")).toBeInTheDocument();
      expect(screen.getByText("Datadog")).toBeInTheDocument();
    } finally {
      mockAllowedCapabilities.add(CAPABILITY.ERROR_FEED);
    }
  });
});
