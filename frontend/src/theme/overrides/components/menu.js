import { menuItem } from "../../css";
import { TOUCH_TARGET_MEDIA, TOUCH_TARGET_SIZE } from "../../sizes";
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
          [TOUCH_TARGET_MEDIA]: { minHeight: TOUCH_TARGET_SIZE },
        },
      },
    },
  };
}
