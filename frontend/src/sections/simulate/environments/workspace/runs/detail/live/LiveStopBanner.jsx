import PropTypes from "prop-types";
import { Alert, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import StatusChip from "../../StatusChip";
import { stopTipOf } from "../../runStop";
import {
  LIVE_STOP_BANNER_VARIANT,
  RUN_STOP_PROP_TYPE,
  resolveLiveStopChipStatus,
  resolveStopBannerModel,
} from "./liveStop.constants";

export function LiveStopStatusChip({ runStatus = null, stop = null, label }) {
  const chipStatus = resolveLiveStopChipStatus(runStatus, stop);
  if (!chipStatus) return null;
  return (
    <StatusChip
      status={chipStatus}
      label={label}
      tip={stop ? stopTipOf(stop) : ""}
    />
  );
}

LiveStopStatusChip.propTypes = {
  runStatus: PropTypes.string,
  stop: RUN_STOP_PROP_TYPE,
  label: PropTypes.string,
};

export default function LiveStopBanner({
  stop = null,
  runStatus = null,
  voice = false,
  variant = null,
  sx,
}) {
  const banner = resolveStopBannerModel(stop, { runStatus, voice, variant });
  if (!banner) return null;

  if (!banner.useAlert) {
    return (
      <Typography
        role="status"
        data-testid="live-stop-banner"
        data-stop-status={stop.status}
        data-stop-kind={stop.kind}
        sx={{
          px: 1.5,
          py: 1,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
          typography: "s2",
          color: "text.secondary",
          flexShrink: 0,
          ...sx,
        }}
      >
        {banner.body}
      </Typography>
    );
  }

  return (
    <Alert
      data-testid="live-stop-banner"
      data-stop-status={stop.status}
      data-stop-kind={stop.kind}
      severity={banner.severity}
      icon={
        <Iconify
          icon={
            banner.isWarning
              ? "solar:danger-triangle-linear"
              : "solar:stop-circle-linear"
          }
          width={16}
        />
      }
      sx={{
        flexShrink: 0,
        ...sx,
      }}
    >
      {banner.title && (
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          {banner.title}
        </Typography>
      )}
      <Typography
        sx={{ typography: "s2", ...(banner.title ? { mt: 0.25 } : {}) }}
      >
        {banner.body}
      </Typography>
    </Alert>
  );
}

LiveStopBanner.propTypes = {
  stop: RUN_STOP_PROP_TYPE,
  runStatus: PropTypes.string,
  voice: PropTypes.bool,
  variant: PropTypes.oneOf(Object.values(LIVE_STOP_BANNER_VARIANT)),
  sx: PropTypes.object,
};
