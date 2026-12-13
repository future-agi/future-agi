// ----------------------------------------------------------------------

export function skeleton(theme) {
  return {
    MuiSkeleton: {
      styleOverrides: {
        root: {
          // A visible step from the page surface in both themes.
          backgroundColor:
            theme.palette.mode === "light" ? "#E4E4E7" : "#3F3F46",
        },
        rounded: {
          borderRadius: theme.shape.borderRadius * 2,
        },
      },
    },
  };
}
