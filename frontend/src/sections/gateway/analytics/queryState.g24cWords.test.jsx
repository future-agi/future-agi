import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { toggleButton } from "src/theme/overrides/components/toggle-button";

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

describe("analytics segmented controls (design system)", () => {
  // The toggles take the theme's segmented control as is: 22px options on
  // a muted track, the chosen one a surface pill with a hairline ring.
  const base = createTheme({ palette: palette("light"), typography });
  const dsTheme = createTheme(base, { components: toggleButton(base) });

  it("range segments and group toggles keep the theme's 22px options", () => {
    render(
      <ThemeProvider theme={dsTheme}>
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
      </ThemeProvider>,
    );
    for (const name of ["24h", "7d", "A", "B"]) {
      const style = getComputedStyle(screen.getByRole("button", { name }));
      expect(style.height).toBe("22px");
    }
  });
});
