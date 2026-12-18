// ----------------------------------------------------------------------

export function select(theme) {
  return {
    MuiSelect: {
      styleOverrides: {
        icon: {
          right: 10,
          width: 16,
          height: 16,
          top: "calc(50% - 9px)",
        },
      },
    },
    MuiFormControl: {
      styleOverrides: {
        root: {
          ".MuiFormLabel-root": {
            // Outlined labels sit above the field (textfield.js), so this
            // notch padding would only nudge them sideways on focus.
            "&.MuiInputLabel-shrink.Mui-focused:not(.MuiInputLabel-outlined)": {
              backgroundColor: theme.palette.background.paper,
              padding: "0 4px",
              borderColor:
                theme.palette.mode === "light"
                  ? theme.palette.black[500]
                  : theme.palette.grey[500],
            },
          },
        },
      },
    },
    MuiNativeSelect: {
      styleOverrides: {
        icon: {
          right: 10,
          width: 16,
          height: 16,
          top: "calc(50% - 9px)",
        },
      },
    },
  };
}
