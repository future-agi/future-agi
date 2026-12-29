import { tableRowClasses } from "@mui/material/TableRow";
import { ROW_HEIGHT } from "src/theme/sizes";

// ----------------------------------------------------------------------

export function table(theme) {
  return {
    MuiTableContainer: {
      styleOverrides: {
        root: {
          position: "relative",
        },
      },
    },
    MuiTableRow: {
      styleOverrides: {
        root: {
          [`&.${tableRowClasses.selected}`]: {
            backgroundColor: theme.palette.action.selected,
            "&:hover": {
              backgroundColor: theme.palette.action.selected,
            },
          },
          [`&.${tableRowClasses.hover}:hover`]: {
            backgroundColor: theme.palette.action.hover,
          },
        },
      },
    },
    MuiTableCell: {
      styleOverrides: {
        // Design system table: no outer box, 12px cells in fg.secondary in 32px
        // rows, a border.default line under every row; 32px header in 11px/500
        // fg.tertiary with no fill.
        root: {
          fontSize: 11,
          lineHeight: "16px",
          color: theme.palette.text.secondary,
          borderBottom: `1px solid ${theme.palette.border.default}`,
          paddingTop: (ROW_HEIGHT.default - 18) / 2,
          paddingBottom: (ROW_HEIGHT.default - 18) / 2,
          paddingLeft: 10,
          paddingRight: 10,
        },
        sizeSmall: {
          paddingTop: 4,
          paddingBottom: 4,
        },
        head: {
          fontSize: 10,
          lineHeight: "14px",
          height: 28,
          paddingTop: 0,
          paddingBottom: 0,
          color: theme.palette.text.subtitle,
          fontWeight: 500,
          backgroundColor: "transparent",
          borderBottom: `1px solid ${theme.palette.border.default}`,
        },
        stickyHeader: {
          backgroundColor: theme.palette.background.paper,
        },
        paddingCheckbox: {
          paddingLeft: theme.spacing(1),
        },
      },
    },
    MuiTablePagination: {
      styleOverrides: {
        root: {
          width: "100%",
        },
        toolbar: {
          minHeight: 40,
          height: 40,
          fontSize: 10,
          color: theme.palette.text.subtitle,
        },
        actions: {
          marginRight: 6,
        },
        select: {
          paddingLeft: 6,
          "&:focus": {
            borderRadius: theme.shape.borderRadius,
          },
        },
        selectIcon: {
          right: 4,
          width: 14,
          height: 14,
          top: "calc(50% - 8px)",
        },
      },
    },
  };
}
