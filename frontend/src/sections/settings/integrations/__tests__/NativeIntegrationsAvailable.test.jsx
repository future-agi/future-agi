import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import { PLATFORMS } from "../constants";
import StepPlatformSelect from "../AddIntegrationWizard/StepPlatformSelect";

vi.mock("../PlatformLogo", () => ({
  default: ({ platform }) => <span data-testid={`logo-${platform}`} />,
}));

const NATIVE_WORKING_INTEGRATIONS = [
  { id: "langfuse", name: "Langfuse", installFlow: false },
  { id: "datadog", name: "Datadog", installFlow: false },
  { id: "posthog", name: "PostHog", installFlow: false },
  { id: "pagerduty", name: "PagerDuty", installFlow: false },
  { id: "mixpanel", name: "Mixpanel", installFlow: false },
  { id: "cloud_storage", name: "Cloud Storage", installFlow: false },
  { id: "message_queue", name: "Message Queue", installFlow: false },
  { id: "slack", name: "Slack", installFlow: true },
  { id: "linear", name: "Linear", installFlow: false },
  { id: "github", name: "GitHub", installFlow: true },
];

describe("Native observability and alerting integrations availability", () => {
  it("lists all 9 native integrations plus a single GitHub entry as available", () => {
    const githubEntries = PLATFORMS.filter((p) => p.id === "github");
    expect(githubEntries).toHaveLength(1);
    expect(githubEntries[0].available).toBe(true);

    for (const expected of NATIVE_WORKING_INTEGRATIONS) {
      const entry = PLATFORMS.find((p) => p.id === expected.id);
      expect(entry, `Missing platform ${expected.id}`).toBeDefined();
      expect(entry.available, `${expected.id} must be available`).toBe(true);
    }
  });

  it("renders all 9 native integrations active and clickable in StepPlatformSelect without Coming Soon", () => {
    const onUpdate = vi.fn();
    const onNext = vi.fn();
    const onSelectInstall = vi.fn();

    render(
      <ThemeProvider theme={createTheme()}>
        <StepPlatformSelect
          data={{ platform: "" }}
          onUpdate={onUpdate}
          onNext={onNext}
          onSelectInstall={onSelectInstall}
        />
      </ThemeProvider>,
    );

    for (const expected of NATIVE_WORKING_INTEGRATIONS) {
      onUpdate.mockClear();
      onNext.mockClear();
      onSelectInstall.mockClear();

      const label = screen.getByText(expected.name);
      const card = label.closest('[class*="MuiBox-root"]')?.parentElement?.parentElement;
      expect(card).toBeTruthy();
      expect(card.textContent).not.toContain("Coming Soon");

      fireEvent.click(label);

      if (expected.installFlow) {
        expect(onSelectInstall).toHaveBeenCalledWith(expected.id);
      } else {
        expect(onUpdate).toHaveBeenCalledWith({ platform: expected.id });
        expect(onNext).toHaveBeenCalledTimes(1);
      }
    }
  });
});
