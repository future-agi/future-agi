/*
  The strip above a call log or a terminal: the counts, a live dot while the
  run is going, and the controls. Mirrors the call player's header.
*/
import PropTypes from "prop-types";
import { alpha, useTheme } from "@mui/material/styles";
import { Box, Button, Stack, Typography } from "@mui/material";
import { livePulse } from "./logStyles";

export default function LogBar({ counts, errors, errorLabel, live, children }) {
  const theme = useTheme();
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{
        px: 2.5,
        py: 1.25,
        flexShrink: 0,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
      }}
    >
      <Typography
        sx={{
          typography: "s3",
          color: "text.secondary",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {counts}
      </Typography>
      {errors > 0 && (
        <Typography
          sx={{
            typography: "s3",
            fontWeight: 600,
            color: "error.main",
            px: 1,
            borderRadius: 10,
            bgcolor: alpha(theme.palette.error.main, 0.1),
          }}
        >
          {errors === 1 ? `1 ${errorLabel}` : `${errors} ${errorLabel}s`}
        </Typography>
      )}
      {live && (
        <Stack direction="row" alignItems="center" spacing={0.5}>
          <Box
            sx={{
              width: 8,
              height: 8,
              borderRadius: "50%",
              bgcolor: "status.success.solid",
              animation: livePulse,
            }}
          />
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            Live
          </Typography>
        </Stack>
      )}
      <Box sx={{ flex: 1 }} />
      {children}
    </Stack>
  );
}
LogBar.propTypes = {
  counts: PropTypes.string,
  errors: PropTypes.number,
  errorLabel: PropTypes.string,
  live: PropTypes.bool,
  children: PropTypes.node,
};

export function BarButton({ active, onClick, children }) {
  return (
    <Button
      size="small"
      color="inherit"
      variant={active ? "contained" : "outlined"}
      onClick={onClick}
      aria-pressed={active}
      sx={{
        typography: "s3",
        ...(active && {
          bgcolor: "action.selected",
          color: "text.primary",
          boxShadow: "none",
          "&:hover": { bgcolor: "action.selected", boxShadow: "none" },
        }),
      }}
    >
      {children}
    </Button>
  );
}
BarButton.propTypes = {
  active: PropTypes.bool,
  onClick: PropTypes.func,
  children: PropTypes.node,
};
