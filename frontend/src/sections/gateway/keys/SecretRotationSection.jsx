import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button } from "@mui/material";
import { enqueueSnackbar } from "notistack";

import ConfirmDialog from "../components/ConfirmDialog";
import EventTime from "../components/EventTime";
import { DetailRow, DetailSection } from "../providers/ui/DetailRows";
import { useEndApiKeyGracePeriod } from "./hooks/useApiKeys";
import { keyPrefixLabel } from "./key-format";
import { previousSecretActive } from "./secretRotation";

// A rotated key's switch-over (TH-14033): when the previous secret stops
// working, when it was last used and how many requests still used it since
// the rotation, so an admin sees when every app has moved to the new secret.
// End grace period now stops the previous secret at once, after a confirm.
export default function SecretRotationSection({
  keyData,
  live,
  canEndGrace,
  onChanged,
}) {
  const endGrace = useEndApiKeyGracePeriod();
  const [confirmOpen, setConfirmOpen] = useState(false);
  const graceActive = live && previousSecretActive(keyData);
  // Both usage fields come from the request logs. With no count, nothing says
  // whether the previous secret was used, so neither row may read as unused.
  const requestCount = keyData?.previousSecretRequestCount ?? null;
  const usageKnown = requestCount !== null;

  const confirmEndGrace = () => {
    if (!keyData?.id || endGrace.isPending) return;
    endGrace.mutate(keyData.id, {
      onSuccess: (reply) => {
        setConfirmOpen(false);
        enqueueSnackbar(
          reply?.warning || "The previous secret no longer works",
          { variant: reply?.warning ? "warning" : "success" },
        );
        onChanged?.();
      },
      onError: () => {
        enqueueSnackbar("The grace period could not be ended", {
          variant: "error",
        });
      },
    });
  };

  return (
    <DetailSection
      title="Secret rotation"
      action={
        graceActive && canEndGrace ? (
          <Button
            size="small"
            variant="outlined"
            onClick={() => setConfirmOpen(true)}
          >
            End grace period now
          </Button>
        ) : null
      }
    >
      <Box data-testid="key-secret-rotation">
        <DetailRow label="Rotated">
          <EventTime value={keyData.secretRotatedAt} fallback="—" />
        </DetailRow>
        <DetailRow label="Previous secret" mono>
          {keyPrefixLabel(keyData.previousKeyPrefix)}
        </DetailRow>
        <DetailRow
          label={
            graceActive
              ? "Previous secret valid until"
              : "Previous secret stopped"
          }
        >
          <EventTime value={keyData.previousKeyExpiresAt} fallback="—" />
        </DetailRow>
        <DetailRow label="Previous secret last used">
          <EventTime
            value={keyData.previousSecretLastUsedAt}
            fallback={usageKnown ? "Not since the rotation" : "Unknown"}
          />
        </DetailRow>
        <DetailRow label="Requests with the previous secret">
          {usageKnown
            ? `${Number(requestCount).toLocaleString()} since the rotation`
            : "Unknown"}
        </DetailRow>
      </Box>
      <ConfirmDialog
        open={confirmOpen}
        onClose={() => setConfirmOpen(false)}
        title="End the grace period now?"
        message="The previous secret stops working at once. Apps that still use it get 401 errors."
        confirmLabel="End grace period"
        confirmColor="error"
        isLoading={endGrace.isPending}
        onConfirm={confirmEndGrace}
        showClose
      />
    </DetailSection>
  );
}

SecretRotationSection.propTypes = {
  keyData: PropTypes.object.isRequired,
  live: PropTypes.bool,
  canEndGrace: PropTypes.bool,
  onChanged: PropTypes.func,
};
