import { alertClasses } from "@mui/material/Alert";

// ----------------------------------------------------------------------

const COLORS = ["info", "success", "warning", "error"];
const ROLE = {
  info: "info",
  success: "success",
  warning: "warning",
  error: "danger",
};

// Design system banner: status tint fill, matching tint border, icon in the
// status text colour, 12px message in fg.default, radius.lg. Every variant
// (standard / outlined / filled) renders the same calm banner.
// Alert sizes per density. "compact" is the app-wide 90% scale; "classic" is
// the pre-density size that <ClassicDensity> keeps (projects list banner).
const SIZES = {
  compact: {
    padding: "8px 10px",
    iconGap: 8,
    icon: 14,
    font: 11,
    line: "16px",
  },
  classic: {
    padding: "10px 12px",
    iconGap: 10,
    icon: 16,
    font: 12,
    line: "18px",
  },
};

export function alert(theme, density = "compact") {
  const sizes = SIZES[density];
  const rootStyles = (ownerState) => {
    const role = ROLE[ownerState.severity] || "info";
    const s = theme.palette.status[role];
    return {
      padding: sizes.padding,
      borderRadius: 8,
      alignItems: "flex-start",
      color: theme.palette.text.primary,
      backgroundColor: s.bg,
      border: `1px solid ${s.border}`,
      [`& .${alertClasses.icon}`]: {
        padding: 0,
        marginRight: sizes.iconGap,
        // A 16px icon centred on the message's first 18px line.
        marginTop: 1,
        fontSize: sizes.icon,
        opacity: 1,
        color: s.fg,
      },
      [`& .${alertClasses.message}`]: {
        padding: 0,
        fontSize: sizes.font,
        lineHeight: sizes.line,
        fontWeight: 400,
      },
      [`& .${alertClasses.action}`]: {
        paddingTop: 0,
        marginRight: -4,
      },
    };
  };

  return {
    MuiAlert: {
      styleOverrides: {
        root: ({ ownerState }) => rootStyles(ownerState),
        icon: {
          opacity: 1,
        },
      },
    },
    MuiAlertTitle: {
      styleOverrides: {
        root: {
          marginTop: 0,
          marginBottom: 2,
          fontSize: sizes.font,
          lineHeight: sizes.line,
          fontWeight: 600,
        },
      },
    },
  };
}

export { COLORS };
