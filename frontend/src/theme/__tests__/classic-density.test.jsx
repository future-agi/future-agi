import React, { forwardRef, useImperativeHandle } from "react";
import PropTypes from "prop-types";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import {
  Alert,
  Button,
  Chip,
  ThemeProvider,
  Typography,
  createTheme,
  useTheme,
} from "@mui/material";
import { palette } from "src/theme/palette";
import { shadows } from "src/theme/shadows";
import { customShadows } from "src/theme/custom-shadows";
import { typography } from "src/theme/typography";
import { spacing } from "src/theme/spacing";
import { dsShape } from "src/theme/ds-tokens";
import { componentsOverrides } from "src/theme/overrides";
import DataTable from "src/components/data-table/DataTable";
import {
  ClassicDensity,
  createClassicTheme,
  useClassicDensity,
  withClassicDensity,
} from "src/theme/classic-density";

// Built the same way as src/theme/index.jsx, so the test sees the real type
// roles and component overrides, not a bare theme.
function appTheme() {
  const theme = createTheme({
    palette: palette("light"),
    customShadows: customShadows("light"),
    shadows: shadows("light"),
    shape: dsShape,
    spacing,
    typography,
  });
  theme.components = componentsOverrides(theme);
  return theme;
}

const APP_THEME = appTheme();

function Probe() {
  const theme = useTheme();
  const classic = useClassicDensity();
  return (
    <span data-testid="probe">
      {`${theme.spacing(2)}|${theme.spacing(1.5)}|${String(classic)}|${theme.palette.primary.main}`}
    </span>
  );
}

function Surface({ classic }) {
  const body = (
    <>
      <Probe />
      <Typography variant="m1">Future AGI</Typography>
      <Typography variant="s1">Loading text</Typography>
      <Button size="small">Small</Button>
      <Chip size="small" label="Chip" />
      <Alert severity="error">Could not load</Alert>
      <DataTable
        columns={[{ id: "name", header: "Name", accessorKey: "name" }]}
        data={[{ id: "1", name: "Row" }]}
        getRowId={(row) => row.id}
      />
    </>
  );
  return (
    <ThemeProvider theme={APP_THEME}>
      {classic ? <ClassicDensity>{body}</ClassicDensity> : body}
    </ThemeProvider>
  );
}

Surface.propTypes = { classic: PropTypes.bool };

const fontSizeOf = (el) => window.getComputedStyle(el).fontSize;
const heightOf = (el) => window.getComputedStyle(el).height;
const gridRowHeight = (container) =>
  container.querySelector(".MuiDataGrid-row")?.style.minHeight;
const gridHeaderHeight = (container) =>
  container.querySelector(".MuiDataGrid-columnHeader")?.style.height;

// jsdom ignores the specificity of the nested icon rule, so read the
// checkbox icon size from the theme the component renders with.
const checkboxIconSize = (theme) => {
  const root = [theme.components.MuiCheckbox.styleOverrides.root]
    .flat()
    .map((part) => (typeof part === "function" ? part({ theme }) : part))
    .find((part) => part?.["& .MuiSvgIcon-root"]);
  return root["& .MuiSvgIcon-root"].fontSize;
};
const alertMessage = () =>
  screen.getByText("Could not load").closest(".MuiAlert-message");

describe("ClassicDensity under the real app theme", () => {
  it("the app outside the wrapper uses the compact scale", () => {
    const { container } = render(<Surface />);
    expect(screen.getByTestId("probe").textContent).toMatch(
      /^12px\|10px\|false/,
    );
    expect(fontSizeOf(screen.getByText("Future AGI"))).toBe("0.875rem"); // 14px
    expect(fontSizeOf(screen.getByText("Loading text"))).toBe("0.6875rem"); // 11px
    expect(heightOf(screen.getByRole("button", { name: "Small" }))).toBe(
      "26px",
    );
    expect(heightOf(screen.getByText("Chip").closest(".MuiChip-root"))).toBe(
      "16px",
    );
    expect(gridRowHeight(container)).toBe("32px");
    expect(gridHeaderHeight(container)).toBe("28px");
    expect(checkboxIconSize(APP_THEME)).toBe(16);
    expect(fontSizeOf(alertMessage())).toBe("11px");
  });

  it("inside the wrapper keeps the pre-density spacing, type, controls and table", () => {
    const { container } = render(<Surface classic />);
    expect(screen.getByTestId("probe").textContent).toBe(
      `16px|12px|true|${APP_THEME.palette.primary.main}`,
    );
    expect(fontSizeOf(screen.getByText("Future AGI"))).toBe("0.9375rem"); // 15px
    expect(fontSizeOf(screen.getByText("Loading text"))).toBe("0.75rem"); // 12px
    expect(heightOf(screen.getByRole("button", { name: "Small" }))).toBe(
      "28px",
    );
    expect(heightOf(screen.getByText("Chip").closest(".MuiChip-root"))).toBe(
      "18px",
    );
    expect(gridRowHeight(container)).toBe("36px");
    expect(gridHeaderHeight(container)).toBe("32px");
    expect(checkboxIconSize(createClassicTheme(APP_THEME))).toBe(18);
    expect(fontSizeOf(alertMessage())).toBe("12px");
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
      <ThemeProvider theme={APP_THEME}>
        <Wrapped ref={ref} />
      </ThemeProvider>,
    );
    expect(screen.getByTestId("probe").textContent).toMatch(
      /^16px\|12px\|true/,
    );
    expect(ref.current.ping()).toBe("pong");
    expect(Wrapped.displayName).toBe("withClassicDensity(Inner)");
  });
});
