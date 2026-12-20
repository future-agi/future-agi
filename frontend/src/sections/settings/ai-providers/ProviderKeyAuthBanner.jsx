import { Alert, AlertTitle, Stack, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import { fDateTimeLocal } from "src/utils/format-time";

const NEXT_STEP =
  "Runs and evaluations that use this key may fail until you replace it.";

// One warning per saved key the provider rejected, from the full provider
// status list. It reads only the provider's name and the rejection time, so
// the key, the masked key, the error class and any provider message never
// reach the page.
export default function ProviderKeyAuthBanner({ providers }) {
  const rejected = (providers ?? []).filter((p) => p?.auth_failed_at);
  if (rejected.length === 0) return null;

  return (
    <Stack
      spacing={2}
      role="region"
      aria-label="Rejected API keys"
      sx={{ mb: 2, flexShrink: 0, maxHeight: 240, overflowY: "auto" }}
    >
      {rejected.map((p) => {
        // Empty when the time can't be read; the raw value is never shown.
        const failedAt = fDateTimeLocal(p.auth_failed_at);
        return (
          <Alert key={p.provider} severity="warning" role="alert">
            <AlertTitle>
              {`${p.display_name || p.provider} rejected the saved API key`}
            </AlertTitle>
            <Typography sx={{ typography: "s1", color: "inherit" }}>
              {failedAt
                ? `Last rejected ${failedAt}. ${NEXT_STEP}`
                : NEXT_STEP}
            </Typography>
          </Alert>
        );
      })}
    </Stack>
  );
}

ProviderKeyAuthBanner.propTypes = {
  providers: PropTypes.arrayOf(
    PropTypes.shape({
      provider: PropTypes.string,
      display_name: PropTypes.string,
      auth_failed_at: PropTypes.string,
    }),
  ),
};
