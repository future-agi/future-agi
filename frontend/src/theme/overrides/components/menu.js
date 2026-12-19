import { listItemIconClasses } from "@mui/material/ListItemIcon";
import { menuItem } from "../../css";
import { darkElevatedStyles } from "../dark-elevated";

// ----------------------------------------------------------------------

export function menu(theme) {
  return {
    MuiMenu: {
      styleOverrides: {
        paper: {
          ...darkElevatedStyles(theme),
        },
      },
    },
    MuiMenuItem: {
      styleOverrides: {
        root: {
          ...menuItem(theme),
          [`& .${listItemIconClasses.root}`]: {
            minWidth: 16,
            marginRight: theme.spacing(0.75),
          },
          // Touch phones: a 44px tap target, as Button and IconButton have.
          "@media (max-width: 600px) and (pointer: coarse)": { minHeight: 44 },
        },
      },
    },
  };
}
