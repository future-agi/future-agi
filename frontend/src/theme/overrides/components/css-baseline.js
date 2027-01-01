// ----------------------------------------------------------------------

// regression L-37: the Connectors grid is Gateway code, which this build may not
// edit, so its phone Status cell is styled here, scoped to that one cell.
const CONNECTORS_STATUS =
  '[data-testid="integrations-grid"] .ag-cell[col-id="status"]';

export function cssBaseline(theme) {
  return {
    MuiCssBaseline: {
      styleOverrides: {
        "*": {
          boxSizing: "border-box",
        },
        html: {
          margin: 0,
          padding: 0,
          width: "100%",
          height: "100%",
          WebkitOverflowScrolling: "touch",
        },
        body: {
          margin: 0,
          padding: 0,
          width: "100%",
          height: "100%",
        },
        // Design system: row actions show on row hover or keyboard focus,
        // so a table doesn't carry a button on every row. Mark the action
        // with className="row-hover-action".
        ".row-hover-action": {
          opacity: 0,
          pointerEvents: "none",
          transition: "opacity 120ms",
        },
        [[
          "tr:hover .row-hover-action",
          "tr:focus-within .row-hover-action",
          ".MuiDataGrid-row:hover .row-hover-action",
          ".MuiDataGrid-row:focus-within .row-hover-action",
          ".ag-row-hover .row-hover-action",
          ".ag-row-focus .row-hover-action",
          ".row-hover-action:focus-visible",
        ].join(", ")]: {
          opacity: 1,
          pointerEvents: "auto",
        },
        "@media (hover: none)": {
          ".row-hover-action": { opacity: 1, pointerEvents: "auto" },
        },
        "#root, #__next": {
          width: "100%",
          height: "100%",
        },
        input: {
          "&[type=number]": {
            MozAppearance: "textfield",
            "&::-webkit-outer-spin-button": {
              margin: 0,
              WebkitAppearance: "none",
            },
            "&::-webkit-inner-spin-button": {
              margin: 0,
              WebkitAppearance: "none",
            },
          },
        },
        img: {
          maxWidth: "100%",
          display: "inline-block",
          verticalAlign: "bottom",
        },
        // Below sm the Status column is narrow, so "Connectors off" was cut
        // to "Connector…". Let the label wrap to two short lines in the
        // Connectors grid only; column widths and the shared badge elsewhere
        // stay as they are.
        [theme.breakpoints.down("sm")]: {
          [CONNECTORS_STATUS]: {
            paddingLeft: "6px",
            paddingRight: "6px",
          },
          [`${CONNECTORS_STATUS} span:has(> .MuiTypography-root)`]: {
            height: "auto",
            minHeight: "20px",
            paddingTop: "2px",
            paddingBottom: "2px",
          },
          [`${CONNECTORS_STATUS} .MuiTypography-root`]: {
            whiteSpace: "normal",
            textOverflow: "clip",
            overflow: "visible",
          },
        },
      },
    },
  };
}
