/* Future AGI Design System v0.2.5 — MUI v5 mapping.
   Generated from frontend/design-system/tokens/tokens.json by `yarn tokens:build`.
   Do not edit by hand: change tokens.json and rebuild.

   Drop-in plan for frontend/src/theme:
     palette(mode)      -> dsPalette(mode)
     typography         -> dsTypography
     shape.borderRadius -> dsShape.borderRadius (6)
     customShadows      -> dsCustomShadows(mode)
   Every new typography role is also exposed as a variant, e.g. <Typography variant="body_sm">,
   and so are the product's own variants (s1 … l3, subheader) — a theme that drops them
   makes that text fall back to 14–16px. Component styling is not in this file: it
   lives in frontend/src/theme/overrides/components/. */

const palettes = {
  "light": {
    "mode": "light",
    "primary": {
      "lighter": "#F5F3FF",
      "light": "#D7D0FF",
      "main": "#7857FC",
      "dark": "#684BE3",
      "darker": "#573FCC",
      "contrastText": "#FFFFFF"
    },
    "secondary": {
      "lighter": "#F5F3FF",
      "light": "#D7D0FF",
      "main": "#7857FC",
      "dark": "#684BE3",
      "darker": "#573FCC",
      "contrastText": "#FFFFFF"
    },
    "success": {
      "lighter": "#F0FDF4",
      "light": "#BBF7D0",
      "main": "#15803D",
      "dark": "#15803D",
      "darker": "#15803D",
      "contrastText": "#FFFFFF"
    },
    "warning": {
      "lighter": "#FFFBEB",
      "light": "#FDE68A",
      "main": "#F59E0B",
      "dark": "#B45309",
      "darker": "#B45309",
      "contrastText": "#18181B"
    },
    "error": {
      "lighter": "#FEF2F2",
      "light": "#FECACA",
      "main": "#DC2626",
      "dark": "#B91C1C",
      "darker": "#B91C1C",
      "contrastText": "#FFFFFF"
    },
    "info": {
      "lighter": "#EFF6FF",
      "light": "#BFDBFE",
      "main": "#2563EB",
      "dark": "#1D4ED8",
      "darker": "#1D4ED8",
      "contrastText": "#FFFFFF"
    },
    "grey": {
      "0": "#FFFFFF",
      "50": "#FAFAFA",
      "100": "#F4F4F5",
      "150": "#EFEFF1",
      "200": "#E4E4E7",
      "300": "#D4D4D8",
      "400": "#A1A1AA",
      "450": "#8B8B94",
      "500": "#71717A",
      "550": "#6D6D76",
      "600": "#52525B",
      "700": "#3F3F46",
      "750": "#303036",
      "800": "#27272A",
      "825": "#232326",
      "850": "#1F1F23",
      "875": "#1C1C20",
      "880": "#19191C",
      "900": "#18181B",
      "925": "#141416",
      "940": "#111113",
      "950": "#09090B",
      "960": "#0A0A0B"
    },
    "text": {
      "primary": "#18181B",
      "secondary": "#52525B",
      "tertiary": "#6D6D76",
      "subtitle": "#6D6D76",
      "muted": "#52525B",
      "disabled": "#71717A",
      "link": "#573FCC"
    },
    "background": {
      "default": "#FAFAFA",
      "paper": "#FFFFFF",
      "neutral": "#FAFAFA",
      "subtle": "#FAFAFA",
      "accent": "#F4F4F5",
      "muted": "#F4F4F5",
      "overlay": "#FFFFFF",
      "inverse": "#18181B"
    },
    "divider": "#E4E4E7",
    "border": {
      "subtle": "#EFEFF1",
      "default": "#E4E4E7",
      "hover": "#D4D4D8",
      "strong": "#D4D4D8",
      "focus": "#7857FC",
      "selected": "#7857FC"
    },
    "action": {
      "active": "#6D6D76",
      "hover": "rgba(24, 24, 27, 0.04)",
      "selected": "rgba(24, 24, 27, 0.06)",
      "focus": "rgba(24, 24, 27, 0.08)",
      "disabled": "#A1A1AA",
      "disabledBackground": "#F4F4F5",
      "hoverOpacity": 0.04,
      "selectedOpacity": 0.06,
      "disabledOpacity": 0.48
    },
    "status": {
      "success": {
        "fg": "#15803D",
        "bg": "#F0FDF4",
        "border": "#BBF7D0",
        "solid": "#15803D",
        "onSolid": "#FFFFFF"
      },
      "warning": {
        "fg": "#B45309",
        "bg": "#FFFBEB",
        "border": "#FDE68A",
        "solid": "#F59E0B",
        "onSolid": "#18181B"
      },
      "danger": {
        "fg": "#B91C1C",
        "bg": "#FEF2F2",
        "border": "#FECACA",
        "solid": "#DC2626",
        "onSolid": "#FFFFFF"
      },
      "info": {
        "fg": "#1D4ED8",
        "bg": "#EFF6FF",
        "border": "#BFDBFE",
        "solid": "#2563EB",
        "onSolid": "#FFFFFF"
      },
      "neutral": {
        "fg": "#52525B",
        "bg": "#F4F4F5",
        "border": "#E4E4E7",
        "solid": "#71717A",
        "onSolid": "#FFFFFF"
      },
      "discovery": {
        "fg": "#573FCC",
        "bg": "#F5F3FF",
        "border": "#D7D0FF",
        "solid": "#7857FC",
        "onSolid": "#FFFFFF"
      }
    },
    "data": [
      "#7857FC",
      "#2563EB",
      "#0D9488",
      "#D97706",
      "#DB2777",
      "#EA580C",
      "#65A30D",
      "#71717A"
    ],
    "dataMono": [
      "#7857FC",
      "#B8AFFF",
      "#573FCC",
      "#A792FD",
      "#4531A6",
      "#D7D0FF",
      "#32247F",
      "#684BE3"
    ],
    "dataBrand": [
      "#7857FC",
      "#22C55E",
      "#EF4444",
      "#F59E0B"
    ],
    "control": {
      "checked": "#7857FC",
      "onChecked": "#FFFFFF",
      "track": "#D4D4D8",
      "thumb": "#FFFFFF"
    }
  },
  "dark": {
    "mode": "dark",
    "primary": {
      "lighter": "rgba(120, 87, 252, 0.14)",
      "light": "rgba(167, 146, 253, 0.26)",
      "main": "#EFEFF1",
      "dark": "#D4D4D8",
      "darker": "#B8AFFF",
      "contrastText": "#09090B"
    },
    "secondary": {
      "lighter": "rgba(120, 87, 252, 0.14)",
      "light": "rgba(167, 146, 253, 0.26)",
      "main": "#A792FD",
      "dark": "#B8AFFF",
      "darker": "#B8AFFF",
      "contrastText": "#09090B"
    },
    "success": {
      "lighter": "rgba(34, 197, 94, 0.10)",
      "light": "rgba(34, 197, 94, 0.22)",
      "main": "#22C55E",
      "dark": "#22C55E",
      "darker": "#22C55E",
      "contrastText": "#09090B"
    },
    "warning": {
      "lighter": "rgba(245, 158, 11, 0.10)",
      "light": "rgba(245, 158, 11, 0.22)",
      "main": "#FBBF24",
      "dark": "#F59E0B",
      "darker": "#F59E0B",
      "contrastText": "#09090B"
    },
    "error": {
      "lighter": "rgba(239, 68, 68, 0.10)",
      "light": "rgba(239, 68, 68, 0.24)",
      "main": "#DC2626",
      "dark": "#F87171",
      "darker": "#F87171",
      "contrastText": "#FFFFFF"
    },
    "info": {
      "lighter": "rgba(59, 130, 246, 0.10)",
      "light": "rgba(59, 130, 246, 0.24)",
      "main": "#2563EB",
      "dark": "#60A5FA",
      "darker": "#60A5FA",
      "contrastText": "#FFFFFF"
    },
    "grey": {
      "0": "#FFFFFF",
      "50": "#FAFAFA",
      "100": "#F4F4F5",
      "150": "#EFEFF1",
      "200": "#E4E4E7",
      "300": "#D4D4D8",
      "400": "#A1A1AA",
      "450": "#8B8B94",
      "500": "#71717A",
      "550": "#6D6D76",
      "600": "#52525B",
      "700": "#3F3F46",
      "750": "#303036",
      "800": "#27272A",
      "825": "#232326",
      "850": "#1F1F23",
      "875": "#1C1C20",
      "880": "#19191C",
      "900": "#18181B",
      "925": "#141416",
      "940": "#111113",
      "950": "#09090B",
      "960": "#0A0A0B"
    },
    "text": {
      "primary": "#EFEFF1",
      "secondary": "#A1A1AA",
      "tertiary": "#A1A1AA",
      "subtitle": "#A1A1AA",
      "muted": "#A1A1AA",
      "disabled": "#A1A1AA",
      "link": "#B8AFFF"
    },
    "background": {
      "default": "#0A0A0B",
      "paper": "#0A0A0B",
      "neutral": "#111113",
      "subtle": "#111113",
      "accent": "#19191C",
      "muted": "#19191C",
      "overlay": "#141416",
      "inverse": "#FAFAFA"
    },
    "divider": "#232326",
    "border": {
      "subtle": "#1F1F23",
      "default": "#232326",
      "hover": "#303036",
      "strong": "#303036",
      "focus": "#FFFFFF",
      "selected": "#FFFFFF"
    },
    "action": {
      "active": "#8B8B94",
      "hover": "rgba(255, 255, 255, 0.05)",
      "selected": "rgba(255, 255, 255, 0.08)",
      "focus": "rgba(255, 255, 255, 0.12)",
      "disabled": "#52525B",
      "disabledBackground": "#19191C",
      "hoverOpacity": 0.04,
      "selectedOpacity": 0.06,
      "disabledOpacity": 0.48
    },
    "status": {
      "success": {
        "fg": "#22C55E",
        "bg": "rgba(34, 197, 94, 0.10)",
        "border": "rgba(34, 197, 94, 0.22)",
        "solid": "#22C55E",
        "onSolid": "#09090B"
      },
      "warning": {
        "fg": "#F59E0B",
        "bg": "rgba(245, 158, 11, 0.10)",
        "border": "rgba(245, 158, 11, 0.22)",
        "solid": "#FBBF24",
        "onSolid": "#09090B"
      },
      "danger": {
        "fg": "#F87171",
        "bg": "rgba(239, 68, 68, 0.10)",
        "border": "rgba(239, 68, 68, 0.24)",
        "solid": "#DC2626",
        "onSolid": "#FFFFFF"
      },
      "info": {
        "fg": "#60A5FA",
        "bg": "rgba(59, 130, 246, 0.10)",
        "border": "rgba(59, 130, 246, 0.24)",
        "solid": "#2563EB",
        "onSolid": "#FFFFFF"
      },
      "neutral": {
        "fg": "#A1A1AA",
        "bg": "#1F1F23",
        "border": "#27272A",
        "solid": "#52525B",
        "onSolid": "#FFFFFF"
      },
      "discovery": {
        "fg": "#B8AFFF",
        "bg": "rgba(120, 87, 252, 0.14)",
        "border": "rgba(167, 146, 253, 0.26)",
        "solid": "#A792FD",
        "onSolid": "#09090B"
      }
    },
    "data": [
      "#A792FD",
      "#60A5FA",
      "#2DD4BF",
      "#FBBF24",
      "#F472B6",
      "#FB923C",
      "#A3E635",
      "#A1A1AA"
    ],
    "dataMono": [
      "#A792FD",
      "#573FCC",
      "#D7D0FF",
      "#7857FC",
      "#ECE8FF",
      "#4531A6",
      "#B8AFFF",
      "#684BE3"
    ],
    "dataBrand": [
      "#A792FD",
      "#22C55E",
      "#EF4444",
      "#F59E0B"
    ],
    "control": {
      "checked": "#EFEFF1",
      "onChecked": "#09090B",
      "track": "#3F3F46",
      "thumb": "#D4D4D8"
    }
  }
};

export function dsPalette(mode) {
  return palettes[mode === "dark" ? "dark" : "light"];
}

export const dsTypography = {
  "fontFamily": "Inter, ui-sans-serif, system-ui, -apple-system, \"Segoe UI\", sans-serif",
  "fontWeightRegular": 400,
  "fontWeightMedium": 500,
  "fontWeightSemiBold": 600,
  "fontWeightBold": 600,
  "h1": {
    "fontSize": "1.375rem",
    "lineHeight": "29px",
    "fontWeight": 600,
    "letterSpacing": "-0.01em"
  },
  "h2": {
    "fontSize": "1.125rem",
    "lineHeight": "25px",
    "fontWeight": 600,
    "letterSpacing": "-0.01em"
  },
  "h3": {
    "fontSize": "0.875rem",
    "lineHeight": "20px",
    "fontWeight": 600
  },
  "h4": {
    "fontSize": "0.875rem",
    "lineHeight": "20px",
    "fontWeight": 600
  },
  "h5": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px",
    "fontWeight": 500
  },
  "h6": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px",
    "fontWeight": 500
  },
  "subtitle1": {
    "fontSize": "0.875rem",
    "lineHeight": "16px",
    "fontWeight": 500
  },
  "subtitle2": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px",
    "fontWeight": 500
  },
  "body1": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px",
    "fontWeight": 400
  },
  "body2": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px",
    "fontWeight": 400
  },
  "caption": {
    "fontSize": "0.625rem",
    "lineHeight": "14px",
    "fontWeight": 400
  },
  "overline": {
    "fontSize": "0.625rem",
    "lineHeight": "14px",
    "fontWeight": 500,
    "letterSpacing": "0.04em",
    "textTransform": "uppercase"
  },
  "button": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px",
    "fontWeight": 500,
    "textTransform": "none"
  },
  "display": {
    "fontSize": "1.8125rem",
    "lineHeight": "36px",
    "fontWeight": 600,
    "letterSpacing": "-0.02em"
  },
  "title_lg": {
    "fontSize": "1.375rem",
    "lineHeight": "29px",
    "fontWeight": 600,
    "letterSpacing": "-0.01em"
  },
  "title_md": {
    "fontSize": "1.125rem",
    "lineHeight": "25px",
    "fontWeight": 600,
    "letterSpacing": "-0.01em"
  },
  "title_sm": {
    "fontSize": "0.875rem",
    "lineHeight": "20px",
    "fontWeight": 600
  },
  "title_xs": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px",
    "fontWeight": 500
  },
  "body_md": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px",
    "fontWeight": 400
  },
  "body_sm": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px",
    "fontWeight": 400
  },
  "label_md": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px",
    "fontWeight": 500
  },
  "label_sm": {
    "fontSize": "0.625rem",
    "lineHeight": "14px",
    "fontWeight": 500
  },
  "code_sm": {
    "fontSize": "0.625rem",
    "lineHeight": "14px",
    "fontWeight": 400,
    "fontFamily": "ui-monospace, \"SF Mono\", SFMono-Regular, Menlo, \"JetBrains Mono\", monospace"
  },
  "code_md": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px",
    "fontWeight": 400,
    "fontFamily": "ui-monospace, \"SF Mono\", SFMono-Regular, Menlo, \"JetBrains Mono\", monospace"
  },
  "metric_lg": {
    "fontSize": "1.375rem",
    "lineHeight": "29px",
    "fontWeight": 600,
    "letterSpacing": "-0.01em"
  },
  "metric_md": {
    "fontSize": "0.875rem",
    "lineHeight": "20px",
    "fontWeight": 600
  },
  "s1": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px"
  },
  "s1_2": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px"
  },
  "s2": {
    "fontSize": "0.625rem",
    "lineHeight": "14px"
  },
  "s2_1": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px"
  },
  "s3": {
    "fontSize": "0.625rem",
    "lineHeight": "14px"
  },
  "m1": {
    "fontSize": "0.875rem",
    "lineHeight": "20px"
  },
  "m2": {
    "fontSize": "0.875rem",
    "lineHeight": "20px"
  },
  "m3": {
    "fontSize": "0.6875rem",
    "lineHeight": "16px"
  },
  "l1": {
    "fontSize": "1.375rem",
    "lineHeight": "29px"
  },
  "l2": {
    "fontSize": "1.375rem",
    "lineHeight": "29px"
  },
  "l3": {
    "fontSize": "1.125rem",
    "lineHeight": "25px"
  },
  "subheader": {
    "fontSize": "0.625rem",
    "lineHeight": "14px",
    "fontWeight": 500,
    "letterSpacing": "0.04em"
  }
};

export const dsShape = { borderRadius: 6 };

export const dsRadius = {"none": 0, "xs": 2, "sm": 4, "md": 6, "lg": 8, "xl": 12, "full": 9999};

export const dsSize = {
  "control": {
    "xs": 22,
    "sm": 26,
    "md": 28,
    "lg": 32
  },
  "controlPaddingX": {
    "xs": 6,
    "sm": 8,
    "md": 10,
    "lg": 12
  },
  "icon": {
    "xs": 11,
    "sm": 13,
    "md": 14,
    "lg": 18
  },
  "row": {
    "compact": 26,
    "default": 32,
    "twoLine": 44
  },
  "tableHeader": {
    "compact": 26,
    "default": 28
  },
  "badge": {
    "sm": 16,
    "md": 18
  },
  "avatar": {
    "sm": 18,
    "md": 22,
    "lg": 28
  },
  "drawer": {
    "sm": 480,
    "md": 640,
    "lg": 960
  },
  "dialog": {
    "sm": 400,
    "md": 560,
    "lg": 720,
    "xl": 960
  },
  "sidebar": {
    "expanded": 200,
    "collapsed": 52
  }
};

const shadows = {
  "light": {
    "raised": "0 1px 2px rgba(0, 0, 0, 0.05)",
    "overlay": "0 0 0 1px #E4E4E7, 0 4px 8px -2px rgba(0, 0, 0, 0.05), 0 12px 24px -6px rgba(0, 0, 0, 0.08)",
    "modal": "0 0 0 1px #E4E4E7, 0 24px 48px -12px rgba(0, 0, 0, 0.18)",
    "drawer": "-12px 0 24px -12px rgba(0, 0, 0, 0.12)",
    "focus": "0 0 0 2px #7857FC",
    "focusInput": "0 0 0 3px rgba(120, 87, 252, 0.20)"
  },
  "dark": {
    "raised": "0 1px 2px rgba(0, 0, 0, 0.40)",
    "overlay": "0 0 0 1px rgba(255, 255, 255, 0.08), 0 8px 24px -4px rgba(0, 0, 0, 0.60)",
    "modal": "0 0 0 1px rgba(255, 255, 255, 0.08), 0 24px 64px -8px rgba(0, 0, 0, 0.70)",
    "drawer": "-8px 0 32px rgba(0, 0, 0, 0.50)",
    "focus": "0 0 0 2px #FFFFFF",
    "focusInput": "0 0 0 3px rgba(255, 255, 255, 0.20)"
  }
};

export function dsCustomShadows(mode) {
  const s = shadows[mode === "dark" ? "dark" : "light"];
  return {
    z1: s.raised, z4: s.overlay, z8: s.overlay, z12: s.overlay, z16: s.modal, z20: s.modal, z24: s.modal,
    card: "none", dropdown: s.overlay, dialog: s.modal, drawer: s.drawer,
    focus: s.focus, focusInput: s.focusInput,
    primary: "none", secondary: "none", info: "none", success: "none", warning: "none", error: "none",
  };
}

export const dsMotion = {
  "duration": {
    "instant": 0,
    "fast": 100,
    "base": 150,
    "moderate": 200,
    "slow": 300
  },
  "easing": {
    "enter": "cubic-bezier(0.3, 0.8, 0.6, 1)",
    "exit": "cubic-bezier(0.7, 0.1, 0.75, 0.9)",
    "move": "cubic-bezier(0.6, 0, 0.2, 1)",
    "linear": "linear"
  }
};
