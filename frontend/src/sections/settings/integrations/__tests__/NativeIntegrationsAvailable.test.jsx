import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import { CAPABILITY } from "src/hooks/useCapabilities";
import {
  PLATFORMS,
  UNLISTED_DESTINATIONS,
  isDestinationListed,
  offeredPlatforms,
} from "../constants";
import StepPlatformSelect from "../AddIntegrationWizard/StepPlatformSelect";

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
  { id: "datadog", name: "Datadog", installFlow: false },
  { id: "posthog", name: "PostHog", installFlow: false },
  { id: "mixpanel", name: "Mixpanel", installFlow: false },
  { id: "cloud_storage", name: "Cloud Storage", installFlow: false },
  { id: "slack", name: "Slack", installFlow: true },
  { id: "github", name: "GitHub", installFlow: true },
  { id: "linear", name: "Linear", installFlow: false },
];

const renderStep = (props) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={createTheme()}>
        <StepPlatformSelect {...props} />
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

describe("Native observability and alerting integrations availability", () => {
  it("offers supported platforms, lists GitHub once, hides unlisted destinations, and gates Linear on ERROR_FEED", () => {
    const githubEntries = PLATFORMS.filter((p) => p.id === "github");
    expect(githubEntries).toHaveLength(1);

    expect(UNLISTED_DESTINATIONS).toEqual(
      expect.arrayContaining([
        "langfuse",
        "pagerduty",
        "message_queue",
        "cloud_storage/azure_blob",
        "cloud_storage/gcs",
      ]),
    );
    expect(isDestinationListed("cloud_storage", "s3")).toBe(true);
    expect(isDestinationListed("cloud_storage", "azure_blob")).toBe(false);
    expect(isDestinationListed("cloud_storage", "gcs")).toBe(false);

    const withErrorFeed = offeredPlatforms(() => true).map((p) => p.id);
    expect(withErrorFeed).toEqual(OFFERED_INTEGRATIONS.map((p) => p.id));

    const withoutErrorFeed = offeredPlatforms(() => false).map((p) => p.id);
    expect(withoutErrorFeed).not.toContain("linear");
    expect(withoutErrorFeed).toContain("datadog");
  });

  it("renders offered platforms clickable in StepPlatformSelect without Coming Soon and hides unlisted destinations", () => {
    mockAllowedCapabilities.add(CAPABILITY.ERROR_FEED);
    const onUpdate = vi.fn();
    const onNext = vi.fn();
    const onSelectInstall = vi.fn();

    renderStep({
      data: { platform: "" },
      onUpdate,
      onNext,
      onSelectInstall,
    });

    expect(screen.queryByText("Langfuse")).toBeNull();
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

  it("hides Linear in StepPlatformSelect when ERROR_FEED capability is denied", () => {
    mockAllowedCapabilities.delete(CAPABILITY.ERROR_FEED);
    try {
      renderStep({
        data: { platform: "" },
        onUpdate: vi.fn(),
        onNext: vi.fn(),
        onSelectInstall: vi.fn(),
      });
      expect(screen.queryByText("Linear")).toBeNull();
      expect(screen.getByText("Datadog")).toBeInTheDocument();
    } finally {
      mockAllowedCapabilities.add(CAPABILITY.ERROR_FEED);
    }
  });
});
