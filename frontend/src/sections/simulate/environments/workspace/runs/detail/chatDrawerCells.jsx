import PropTypes from "prop-types";
import { Box, Skeleton, Stack, Typography } from "@mui/material";

// The three small primitives the ported chat call drawer paints with: a meta
// chip (right-pane header), an analytics grid cell and an attribute row. Kept
// together so the drawer frame and the transcript pane share one vocabulary.

export function Meta({ label, value }) {
  return (
    <Stack
      direction="row"
      spacing={0.5}
      sx={{ px: 1, py: 0.5, borderRadius: "4px", bgcolor: "action.selected" }}
    >
      <Typography sx={{ typography: "s3", color: "text.secondary" }}>
        {label} :
      </Typography>
      <Typography
        sx={{ typography: "s3", color: "text.primary", fontWeight: 500 }}
      >
        {value}
      </Typography>
    </Stack>
  );
}
Meta.propTypes = { label: PropTypes.string, value: PropTypes.node };

// Why the run counted this call as it did (a held trial, a skipped scenario, a stopped call), as the calls table says it.
export function OutcomeReason({ reason }) {
  if (!reason) return null;
  return (
    <Box
      sx={{
        mx: 2,
        mb: 1.5,
        p: 1.5,
        borderRadius: "8px",
        bgcolor: "status.warning.bg",
      }}
    >
      <Typography
        sx={{
          typography: "s2",
          color: "text.primary",
          wordBreak: "break-word",
        }}
      >
        {reason}
      </Typography>
    </Box>
  );
}
OutcomeReason.propTypes = { reason: PropTypes.string };

export function Cell({ label, value, valueColor, loading = false }) {
  return (
    <Box
      sx={{
        p: 1.75,
        borderBottom: "1px solid",
        borderRight: "1px solid",
        borderColor: "divider",
      }}
    >
      <Typography
        noWrap
        sx={{
          typography: "s3",
          fontWeight: 500,
          color: "text.subtitle",
        }}
      >
        {label}
      </Typography>
      <Typography
        sx={{
          typography: "m3",
          fontWeight: 500,
          fontVariantNumeric: "tabular-nums",
          ...(valueColor ? { color: valueColor } : {}),
        }}
      >
        {loading ? (
          <Skeleton
            variant="rounded"
            animation="wave"
            width={48}
            sx={{ bgcolor: "divider", display: "inline-block" }}
          />
        ) : (
          value
        )}
      </Typography>
    </Box>
  );
}
Cell.propTypes = {
  label: PropTypes.string,
  value: PropTypes.node,
  valueColor: PropTypes.string,
  loading: PropTypes.bool,
};

export function Attr({ label, value }) {
  return (
    <Stack
      direction="row"
      spacing={2}
      sx={{
        px: 2,
        py: 1.25,
        borderBottom: "1px solid",
        borderColor: "divider",
      }}
    >
      <Typography
        sx={{
          width: 96,
          flexShrink: 0,
          typography: "s3",
          color: "text.subtitle",
          fontFamily: "ui-monospace, Menlo, monospace",
        }}
      >
        {label}
      </Typography>
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {value || "-"}
      </Typography>
    </Stack>
  );
}
Attr.propTypes = { label: PropTypes.string, value: PropTypes.node };
