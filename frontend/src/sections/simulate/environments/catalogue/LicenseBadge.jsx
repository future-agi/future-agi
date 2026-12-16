import PropTypes from "prop-types";
import { Chip, Stack, Tooltip, Typography } from "@mui/material";

export const HOSTABLE_CORPUS_LICENSES = new Set([
  "Apache-2.0",
  "MIT",
  "CC0-1.0",
  "CC-BY-4.0",
  "CC-BY-SA-4.0",
]);

/**
 * Returns true iff the entry's license is commercially clean and hostable.
 * Mirrors Platform's ``HOSTABLE_CORPUS_LICENSES`` legal gate.
 */
export function isCommerciallyCleanHosted({ spdx, commercialUse }) {
  const cleaned = typeof spdx === "string" ? spdx.trim() : "";
  return Boolean(
    commercialUse === true && cleaned && HOSTABLE_CORPUS_LICENSES.has(cleaned),
  );
}

/**
 * Formats exact backed task count, showing ``N of M upstream`` whenever the
 * hosted/backed subset is smaller than ``upstreamTotalTasks``.
 */
export function formatBackedTaskCount(backedTaskCount, upstreamTotalTasks) {
  if (typeof backedTaskCount !== "number" || !Number.isFinite(backedTaskCount)) {
    return null;
  }
  const formattedBacked = backedTaskCount.toLocaleString("en-US");
  if (
    typeof upstreamTotalTasks === "number" &&
    Number.isFinite(upstreamTotalTasks) &&
    upstreamTotalTasks > 0 &&
    backedTaskCount < upstreamTotalTasks
  ) {
    return `${formattedBacked} of ${upstreamTotalTasks.toLocaleString("en-US")} upstream`;
  }
  return `${formattedBacked} ${backedTaskCount === 1 ? "task" : "tasks"}`;
}

/**
 * License classification badge for catalog cards, entry drawers, and benchmark releases.
 * Renders green ``Commercially Clean Hosted`` when ``commercialUse && spdx`` is in
 * ``HOSTABLE_CORPUS_LICENSES``, otherwise amber ``BYO Required``, with SPDX ID and
 * attribution tooltip.
 */
export default function LicenseBadge({
  spdx,
  commercialUse = false,
  attribution = null,
  size = "small",
}) {
  const cleanedSpdx = typeof spdx === "string" ? spdx.trim() : "";
  if (!cleanedSpdx) {
    return null;
  }

  const hosted = isCommerciallyCleanHosted({
    spdx: cleanedSpdx,
    commercialUse,
  });
  const label = hosted ? "Commercially Clean Hosted" : "BYO Required";
  const tooltipParts = [
    `${label} (${cleanedSpdx})`,
    typeof attribution === "string" && attribution.trim()
      ? attribution.trim()
      : null,
  ].filter(Boolean);
  const tooltipTitle = tooltipParts.join(" — ");

  return (
    <Tooltip title={tooltipTitle} arrow>
      <Stack
        component="span"
        direction="row"
        alignItems="center"
        spacing={0.75}
        flexWrap="wrap"
        useFlexGap
        data-testid="license-badge"
        data-license-tier={hosted ? "hosted" : "byo"}
        data-license-spdx={cleanedSpdx}
        sx={{ display: "inline-flex" }}
      >
        <Chip
          size={size}
          color={hosted ? "success" : "warning"}
          variant="outlined"
          label={label}
          sx={{
            height: 20,
            fontSize: 11,
            fontWeight: 600,
            "& .MuiChip-label": { px: 0.75 },
          }}
        />
        <Typography
          component="span"
          variant="caption"
          data-testid="license-spdx"
          sx={{
            fontFamily: "ui-monospace, Menlo, monospace",
            color: "text.secondary",
            fontSize: 11,
          }}
        >
          {cleanedSpdx}
        </Typography>
      </Stack>
    </Tooltip>
  );
}

LicenseBadge.propTypes = {
  spdx: PropTypes.string,
  commercialUse: PropTypes.bool,
  attribution: PropTypes.string,
  size: PropTypes.oneOf(["small", "medium"]),
};
