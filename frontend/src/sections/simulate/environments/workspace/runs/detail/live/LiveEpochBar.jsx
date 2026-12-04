import PropTypes from "prop-types";
import { Link, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";

import {
  LIVE_EPOCH_BAR_COPY,
  LIVE_EPOCH_ICON,
  resolveEpochStepLabel,
  sanitizeEpochUrl,
} from "./liveEpochBar.constants";

export default function LiveEpochBar({ epoch }) {
  if (!epoch || typeof epoch !== "object") {
    return null;
  }

  const issueId =
    typeof epoch.issue_id === "string" ? epoch.issue_id.trim() : "";
  const heading = issueId
    ? LIVE_EPOCH_BAR_COPY.headingForIssue(issueId)
    : LIVE_EPOCH_BAR_COPY.headingDefault;
  const stepLabel = resolveEpochStepLabel(epoch.step);
  const safeUrl = sanitizeEpochUrl(epoch.url);

  return (
    <Stack
      component="aside"
      direction="row"
      alignItems="center"
      spacing={0.75}
      role="region"
      aria-label={LIVE_EPOCH_BAR_COPY.regionLabel}
      data-testid="live-epoch-bar"
      sx={{
        px: 3,
        py: 0.875,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        flexShrink: 0,
      }}
    >
      <Iconify
        icon={LIVE_EPOCH_ICON}
        width={14}
        sx={{ color: "text.tertiary", flexShrink: 0 }}
      />
      <Typography
        component="p"
        data-testid="live-epoch-bar-text"
        sx={{
          typography: "s3",
          color: "text.secondary",
          minWidth: 0,
        }}
      >
        {heading}
        {stepLabel ? `${LIVE_EPOCH_BAR_COPY.separator}${stepLabel}` : ""}
        {safeUrl ? (
          <>
            {LIVE_EPOCH_BAR_COPY.separator}
            <Link
              component={RouterLink}
              href={safeUrl}
              variant="inherit"
              underline="hover"
              data-testid="live-epoch-progress-link"
              sx={{
                color: "text.primary",
                fontWeight: 600,
              }}
            >
              {LIVE_EPOCH_BAR_COPY.viewProgress}
            </Link>
          </>
        ) : null}
      </Typography>
    </Stack>
  );
}

LiveEpochBar.propTypes = {
  epoch: PropTypes.shape({
    fix_run_id: PropTypes.string,
    issue_id: PropTypes.string,
    step: PropTypes.string,
    url: PropTypes.string,
  }),
};
