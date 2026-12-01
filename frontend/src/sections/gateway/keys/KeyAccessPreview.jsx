import React from "react";
import PropTypes from "prop-types";
import { Alert, Chip, Stack, Typography } from "@mui/material";
import { useKeyAccessPreview } from "./hooks/useApiKeys";

const DeniedChips = ({ title, items, field }) => {
  if (!items?.length) return null;
  return (
    <Stack direction="row" spacing={0.5} flexWrap="wrap" useFlexGap>
      <Typography variant="caption" sx={{ mr: 0.5, alignSelf: "center" }}>
        {title}
      </Typography>
      {items.map((item) => (
        <Chip
          key={item[field]}
          size="small"
          variant="outlined"
          label={`${item[field]} (${item.count})`}
        />
      ))}
    </Stack>
  );
};

DeniedChips.propTypes = {
  title: PropTypes.string.isRequired,
  items: PropTypes.array,
  field: PropTypes.string.isRequired,
};

// Shows how many of this key's recent logged requests the rules being edited
// would deny, before they are saved.
const KeyAccessPreview = ({ keyId, allowedModels, allowedProviders }) => {
  const { data, isLoading, isPlaceholderData, isError, error } =
    useKeyAccessPreview({
      keyId,
      allowedModels,
      allowedProviders,
    });

  // Placeholder data is the result for the previous rules; never show it as
  // the result for the rules being edited.
  if (isLoading || isPlaceholderData) {
    return (
      <Typography variant="caption" color="text.secondary">
        Checking this key&apos;s recent requests...
      </Typography>
    );
  }
  if (isError) {
    return (
      <Alert severity="error">
        {error?.message || "Could not preview these rules"}
      </Alert>
    );
  }
  if (!data) return null;

  const { windowDays, totalRequests, deniedRequests } = data;
  if (totalRequests === 0) {
    return (
      <Alert severity="info">
        No requests from this key in the last {windowDays} days to check these
        rules against.
      </Alert>
    );
  }
  if (deniedRequests === 0) {
    return (
      <Alert severity="success">
        None of the {totalRequests} requests from this key in the last{" "}
        {windowDays} days would be denied by these rules.
      </Alert>
    );
  }
  return (
    <Alert severity="warning">
      <Stack spacing={1}>
        <span>
          {deniedRequests} of {totalRequests} requests from this key in the
          last {windowDays} days would be denied by these rules.
        </span>
        <DeniedChips title="Models:" items={data.deniedModels} field="model" />
        <DeniedChips
          title="Providers:"
          items={data.deniedProviders}
          field="provider"
        />
      </Stack>
    </Alert>
  );
};

KeyAccessPreview.propTypes = {
  keyId: PropTypes.string.isRequired,
  allowedModels: PropTypes.arrayOf(PropTypes.string).isRequired,
  allowedProviders: PropTypes.arrayOf(PropTypes.string).isRequired,
};

export default KeyAccessPreview;
