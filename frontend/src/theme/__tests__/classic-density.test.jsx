import React, { forwardRef, useImperativeHandle } from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ThemeProvider, createTheme, useTheme } from "@mui/material/styles";
import { spacing } from "src/theme/spacing";
import {
  ClassicDensity,
  useClassicDensity,
  withClassicDensity,
} from "src/theme/classic-density";

function Probe() {
  const theme = useTheme();
  const classic = useClassicDensity();
  return (
    <span data-testid="probe">
      {`${theme.spacing(2)}|${theme.spacing(1.5)}|${String(classic)}|${theme.palette.primary.main}`}
    </span>
  );
}

const appTheme = createTheme({
  spacing,
  palette: { primary: { main: "#123456" } },
});

describe("ClassicDensity", () => {
  it("uses the app's compact spacing outside", () => {
    render(
      <ThemeProvider theme={appTheme}>
        <Probe />
      </ThemeProvider>,
    );
    expect(screen.getByTestId("probe").textContent).toBe(
      "12px|10px|false|#123456",
    );
  });

  it("restores the stock 8px step inside and keeps the rest of the theme", () => {
    render(
      <ThemeProvider theme={appTheme}>
        <ClassicDensity>
          <Probe />
        </ClassicDensity>
      </ThemeProvider>,
    );
    expect(screen.getByTestId("probe").textContent).toBe(
      "16px|12px|true|#123456",
    );
  });

  it("works with no app theme mounted", () => {
    render(
      <ClassicDensity>
        <Probe />
      </ClassicDensity>,
    );
    expect(screen.getByTestId("probe").textContent).toMatch(
      /^16px\|12px\|true/,
    );
  });

  it("withClassicDensity wraps a component and passes refs through", () => {
    const Inner = forwardRef(function Inner(props, ref) {
      useImperativeHandle(ref, () => ({ ping: () => "pong" }));
      return <Probe />;
    });
    const Wrapped = withClassicDensity(Inner);
    const ref = React.createRef();
    render(
      <ThemeProvider theme={appTheme}>
        <Wrapped ref={ref} />
      </ThemeProvider>,
    );
    expect(screen.getByTestId("probe").textContent).toBe(
      "16px|12px|true|#123456",
    );
    expect(ref.current.ping()).toBe("pong");
    expect(Wrapped.displayName).toBe("withClassicDensity(Inner)");
  });
});
