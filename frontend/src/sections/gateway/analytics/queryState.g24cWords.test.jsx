import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import { analyticsReadLabel } from "./queryState";
import AnalyticsReadLabel from "./AnalyticsReadLabel";
import RangeToggle from "./RangeToggle";
import GroupByToggle from "./GroupByToggle";

const theme = createTheme({ palette: palette("light"), typography });
const wrap = (ui) => render(<ThemeProvider theme={theme}>{ui}</ThemeProvider>);
const STAMP = new Date(2026, 10, 24, 9, 6, 55).getTime();

describe("analytics read label (A13)", () => {
  it("prints the ruled time, never an ISO string", () => {
    const text = analyticsReadLabel({ dataUpdatedAt: STAMP });
    expect(text).not.toMatch(/\d{4}-\d{2}-\d{2}T/);
    expect(text).toMatch(/^Last successful read: .*\d{2}:\d{2} [AP]M$/);
  });

  it("renders the time in a <time> element titled with the full timestamp", () => {
    const { container } = wrap(
      <AnalyticsReadLabel
        query={{ dataUpdatedAt: STAMP }}
        prefix="Overview · "
        suffix="."
      />,
    );
    expect(container.textContent).not.toMatch(/\d{4}-\d{2}-\d{2}T/);
    const time = container.querySelector("time");
    expect(time).not.toBeNull();
    expect(time.getAttribute("title")).toMatch(/2026/);
    expect(container.textContent).toMatch(/^Overview · Last successful read: /);
  });

  it("says no read yet without a time", () => {
    const { container } = wrap(<AnalyticsReadLabel query={{}} />);
    expect(container.textContent).toBe("No successful read yet");
  });
});

describe("analytics segmented controls (32px / r6)", () => {
  it("range segments and group toggles are 32px with a 6px radius", () => {
    wrap(
      <>
        <RangeToggle
          value="24h"
          options={[
            { value: "24h", label: "24h" },
            { value: "7d", label: "7d" },
          ]}
          onChange={() => {}}
        />
        <GroupByToggle
          value="a"
          options={[
            { value: "a", label: "A" },
            { value: "b", label: "B" },
          ]}
          onChange={() => {}}
        />
      </>,
    );
    for (const button of [
      screen.getByRole("button", { name: "24h" }),
      screen.getByRole("button", { name: "A" }),
    ]) {
      const style = getComputedStyle(button);
      expect(style.height).toBe("32px");
      expect(style.borderTopLeftRadius).toBe("6px");
    }
    expect(
      getComputedStyle(screen.getByRole("button", { name: "7d" }))
        .borderTopRightRadius,
    ).toBe("6px");
  });
});
