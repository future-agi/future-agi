import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { CAPABILITY } from "src/hooks/useCapabilities";
import {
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

vi.mock("src/hooks/useCapabilities", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useFeatureAllowed: (cap) => ({
      allowed: mockAllowedCapabilities.has(cap),
      isLoading: false,
    }),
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
    mockAllowedCapabilities.add(CAPABILITY.ERROR_FEED);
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

  it("opens the four-step import wizard when Langfuse is selected from the catalog", () => {
    mockAllowedCapabilities.add(CAPABILITY.ERROR_FEED);
    renderWithProviders(
      <AddIntegrationWizard
        open
        onClose={vi.fn()}
        initialPlatform=""
        onSelectInstall={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByText("Langfuse"));

    expect(screen.getByText("Platform")).toBeInTheDocument();
    expect(screen.getByText("Credentials")).toBeInTheDocument();
    expect(screen.getByText("Project")).toBeInTheDocument();
    expect(screen.getByText("Sync Settings")).toBeInTheDocument();
    expect(
      screen.getByText("Enter your Langfuse API credentials"),
    ).toBeInTheDocument();
  });

  it("shows an honest capability notice and alternative when Langfuse import is unsupported", () => {
    expect(isLangfuseImportSupported(null)).toBe(false);
    expect(
      isLangfuseImportSupported({
        connections: { create: "/integrations/connections/", list: "/integrations/connections/" },
      }),
    ).toBe(true);

    const onUpdate = vi.fn();
    const onNext = vi.fn();
    renderWithProviders(
      <StepPlatformSelect
        data={{ platform: "" }}
        onUpdate={onUpdate}
        onNext={onNext}
        onSelectInstall={vi.fn()}
        langfuseImportSupported={false}
      />,
    );

    expect(
      screen.getByTestId("langfuse-unsupported-notice"),
    ).toHaveTextContent(LANGFUSE_UNSUPPORTED_NOTICE);

    fireEvent.click(screen.getByText("Langfuse"));
    expect(onUpdate).not.toHaveBeenCalled();
    expect(onNext).not.toHaveBeenCalled();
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
