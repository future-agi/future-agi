// ----------------------------------------------------------------------

export function radio(theme) {
  return {
    // CHECKBOX, RADIO, SWITCH
    MuiFormControlLabel: {
      styleOverrides: {
        label: {
          fontSize: 11,
          lineHeight: "16px",
        },
      },
    },

    MuiRadio: {
      styleOverrides: {
        root: {
          padding: theme.spacing(1),
          // Same unchecked outline as the checkbox: 3:1 on every surface.
          color: theme.palette.action.active,
          "& .MuiSvgIcon-root": { fontSize: 16 },
          "&.Mui-checked": {
            color: theme.palette.control.checked,
          },
        },
      },
    },
  };
}
