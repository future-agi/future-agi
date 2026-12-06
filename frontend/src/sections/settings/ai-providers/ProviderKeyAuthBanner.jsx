import React from "react";
import PropTypes from "prop-types";
import { Alert, Stack } from "@mui/material";
import { fDateTime } from "src/utils/format-time";

// Saved provider keys whose latest call the provider rejected. Takes the
// provider-status rows as the AI Providers page lists them (after
// normalizeProviderStatus, which keeps `auth_failed_at`). `auth_failed_at` is
// null once the key is accepted again or replaced, and older backends omit
// it, so both mean "no failure".
export const rejectedProviderKeys = (providers) =>
  (providers || []).filter(
    (row) => Boolean(row?.hasKey) && Boolean(row?.auth_failed_at),
  );

const rejectionMessage = (row) => {
  // The label the provider cards on the page show.
  const name = row.display_name || row.provider;
  // fDateTime gives "" for a value it cannot read; leave the time out then.
  const failedAt = fDateTime(row.auth_failed_at);
  const when = failedAt ? ` (last failed ${failedAt})` : "";
  return (
    `${name} rejected the saved API key${when}. ` +
    `Prompt runs and evaluations that use this key may fail while ` +
    `${name} rejects it. Save a valid ${name} key to clear this message.`
  );
};

// One banner per saved provider key that the provider rejected on its latest
// call. Renders nothing when every key is healthy. Shows only the provider
// and the time of the failure, never key material.
export default function ProviderKeyAuthBanner({ providers }) {
  const rejected = rejectedProviderKeys(providers);

  if (!rejected.length) return null;

  return (
    <Stack spacing={1} mb={3}>
      {rejected.map((row) => (
        <Alert key={row.provider} severity="error">
          {rejectionMessage(row)}
        </Alert>
      ))}
    </Stack>
  );
}

ProviderKeyAuthBanner.propTypes = {
  providers: PropTypes.arrayOf(
    PropTypes.shape({
      provider: PropTypes.string,
      display_name: PropTypes.string,
      hasKey: PropTypes.bool,
      auth_failed_at: PropTypes.string,
    }),
  ),
};
