// ----------------------------------------------------------------------

export function radio(theme) {
  return {
    // CHECKBOX, RADIO, SWITCH
    MuiFormControlLabel: {
      styleOverrides: {
        label: {
          fontSize: 10,
          lineHeight: "15px",
        },
      },
    },

    MuiRadio: {
      styleOverrides: {
        root: {
          padding: theme.spacing(1),
          // Same unchecked outline as the checkbox: 3:1 on every surface.
          color: theme.palette.action.active,
          "& .MuiSvgIcon-root": { fontSize: 15 },
          "&.Mui-checked": {
            color: theme.palette.control.checked,
          },
        },
      },
    },
  };
}
