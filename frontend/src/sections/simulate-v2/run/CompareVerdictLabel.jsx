import PropTypes from "prop-types";
import { Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";

/**
 * The verdict's label pill — Improved, Regressed, No meaningful change… —
 * with what decided it on hover. Shared by simulation and training Compare.
 */
export default function CompareVerdictLabel({ label, tip }) {
  return (
    <Tooltip arrow title={tip}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.5}
        sx={{
          px: 0.875,
          py: 0.25,
          borderRadius: "4px",
          border: "1px solid",
          cursor: "default",
          borderColor: (t) =>
            label.id === "regressed"
              ? "status.danger.border"
              : t.palette.divider,
          bgcolor: (t) =>
            label.id === "regressed"
              ? t.palette.status.danger.bg
              : "transparent",
        }}
      >
        <Iconify
          icon={
            {
              improved: "solar:arrow-up-linear",
              regressed: "solar:arrow-down-linear",
              same: "solar:minus-circle-linear",
            }[label.id] || "solar:question-circle-linear"
          }
          width={14}
          sx={{
            color:
              label.id === "regressed" ? "status.danger.fg" : "text.secondary",
          }}
        />
        <Typography
          sx={{
            typography: "s2",
            fontWeight: 600,
            color:
              label.id === "regressed" ? "status.danger.fg" : "text.primary",
          }}
        >
          {label.label}
        </Typography>
      </Stack>
    </Tooltip>
  );
}
CompareVerdictLabel.propTypes = {
  label: PropTypes.shape({ id: PropTypes.string, label: PropTypes.string })
    .isRequired,
  tip: PropTypes.node,
};
