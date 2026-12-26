// ----------------------------------------------------------------------

export function skeleton(theme) {
  return {
    MuiSkeleton: {
      styleOverrides: {
        root: {
          // The divider token: the same quiet step from the page as a row
          // line, in both themes. A brighter fill makes a loading table look
          // heavier than the loaded one.
          backgroundColor: theme.palette.divider,
        },
        rounded: {
          borderRadius: theme.shape.borderRadius * 2,
        },
      },
    },
  };
}
