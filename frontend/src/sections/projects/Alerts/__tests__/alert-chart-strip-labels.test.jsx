import React, { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  render,
  screen,
  userEvent,
  within,
} from "src/utils/test-utils";
import AlertsChart from "../components/AlertsChart";

// OME-146 item 11: on a phone the Create Alerts wizard moves the chart's
// resize controls into a strip above the date range. They were two bare icon
// boxes. Each keeps its screen-reader name, shows the same words as a tooltip,
// and the strip carries a visible "Chart height" caption so a touch user can
// tell what the boxes do without hovering.

vi.mock("src/components/svg-color", () => ({ default: () => null }));
// The icons render nothing here, so any text must come from the controls.
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("react-apexcharts", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ className, id }) => <div className={className} id={id} />,
}));

const setWidth = (width) => {
  window.matchMedia.mockImplementation((query) => ({
    matches: width < 600 && /max-width:\s*599\.95px/.test(query),
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
};

function WizardChart() {
  const [strip, setStrip] = useState(null);
  return (
    <>
      <div ref={setStrip} data-testid="strip" />
      {strip && (
        <AlertsChart series={[]} options={{}} controlsContainer={strip} />
      )}
    </>
  );
}

afterEach(() => {
  cleanup();
  window.matchMedia.mockReset();
});

describe("OME-146 alerts chart strip control labels at 390", () => {
  it("shows a visible Chart height caption next to the strip controls", async () => {
    setWidth(390);
    render(<WizardChart />);
    const strip = screen.getByTestId("strip");
    const toggle = await within(strip).findByRole("button", {
      name: "Toggle chart height",
    });
    const grip = within(strip).getByRole("slider", { name: "Chart height" });
    const caption = within(strip).getByText("Chart height");
    expect(caption).toBeVisible();
    // The caption sits in the same strip as both controls.
    expect(caption.parentElement).toBe(toggle.parentElement);
    expect(caption.parentElement).toBe(grip.parentElement);
  });

  it("shows each control's name as a tooltip on hover", async () => {
    setWidth(390);
    const user = userEvent.setup();
    render(<WizardChart />);
    const strip = screen.getByTestId("strip");
    const toggle = await within(strip).findByRole("button", {
      name: "Toggle chart height",
    });
    await user.hover(toggle);
    expect(
      await screen.findByRole("tooltip", {}, { timeout: 3000 }),
    ).toHaveTextContent("Toggle chart height");
    await user.unhover(toggle);

    const grip = within(strip).getByRole("slider", { name: "Chart height" });
    await user.hover(grip);
    const tips = await screen.findAllByRole("tooltip", {}, { timeout: 3000 });
    expect(tips.some((tip) => tip.textContent === "Chart height")).toBe(true);
    // Hovering does not rename either control.
    expect(toggle).toHaveAccessibleName("Toggle chart height");
    expect(grip).toHaveAccessibleName("Chart height");
  });

  it("adds no caption on desktop but shows the toggle tooltip there", async () => {
    setWidth(1440);
    const user = userEvent.setup();
    render(<AlertsChart series={[]} options={{}} />);
    expect(screen.queryByText("Chart height")).toBeNull();
    const toggle = screen.getByRole("button", { name: "Toggle chart height" });
    await user.hover(toggle);
    expect(
      await screen.findByRole("tooltip", {}, { timeout: 3000 }),
    ).toHaveTextContent("Toggle chart height");
  });
});
