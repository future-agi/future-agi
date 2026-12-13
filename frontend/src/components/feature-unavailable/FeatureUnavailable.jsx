import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Collapse, Stack, Typography } from "@mui/material";
import EmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";

/**
 * Shared role-aware unavailable / setup state for gated or unconfigured
 * capabilities across Future AGI.
 *
 * - Owners/Admins see setup guidance and a primary action (never "ask your admin").
 * - Members/Viewers see clear guidance naming their workspace admin or owner.
 * - Technical details (env vars, diagnostic codes) stay collapsed by default.
 */
export default function FeatureUnavailable({
  featureName,
  icon = "solar:lock-keyhole-minimalistic-linear",
  reason,
  isAdmin = false,
  adminName,
  ownerActionLabel,
  onOwnerAction,
  ownerGuidance,
  memberGuidance,
  technicalDetails,
  sx,
}) {
  const [detailsOpen, setDetailsOpen] = useState(false);

  const defaultOwnerCopy =
    ownerGuidance ||
    `${featureName} is not configured on this deployment yet. Enable it in workspace settings or deployment configuration to get started.`;

  const adminContact = adminName ? adminName : "your workspace owner or admin";
  const defaultMemberCopy =
    memberGuidance ||
    `${featureName} is not enabled for this workspace. Contact ${adminContact} to request access.`;

  const description = reason || (isAdmin ? defaultOwnerCopy : defaultMemberCopy);

  const action = (
    <Stack spacing={1.25} alignItems="center">
      {isAdmin && ownerActionLabel && onOwnerAction && (
        <Button
          variant="contained"
          color="primary"
          size="small"
          onClick={onOwnerAction}
        >
          {ownerActionLabel}
        </Button>
      )}
      {technicalDetails && (
        <Box sx={{ width: "100%", maxWidth: 480, textAlign: "center" }}>
          <Button
            variant="text"
            size="small"
            color="inherit"
            onClick={() => setDetailsOpen((prev) => !prev)}
            endIcon={
              <Iconify
                icon={
                  detailsOpen
                    ? "solar:alt-arrow-up-linear"
                    : "solar:alt-arrow-down-linear"
                }
                width={14}
              />
            }
            sx={{ color: "text.secondary" }}
          >
            {detailsOpen ? "Hide technical details" : "Technical details"}
          </Button>
          <Collapse in={detailsOpen}>
            <Box
              sx={{
                mt: 1,
                p: 1.5,
                borderRadius: 1,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.neutral",
                textAlign: "left",
              }}
            >
              <Typography
                variant="caption"
                component="pre"
                sx={{
                  m: 0,
                  fontFamily: "monospace",
                  whiteSpace: "pre-wrap",
                  wordBreak: "break-word",
                  color: "text.secondary",
                }}
              >
                {technicalDetails}
              </Typography>
            </Box>
          </Collapse>
        </Box>
      )}
    </Stack>
  );

  return (
    <EmptyState
      variant="first-run"
      icon={icon}
      title={`${featureName} is not available`}
      description={description}
      action={action}
      sx={sx}
    />
  );
}

FeatureUnavailable.propTypes = {
  featureName: PropTypes.string.isRequired,
  icon: PropTypes.string,
  reason: PropTypes.string,
  isAdmin: PropTypes.bool,
  adminName: PropTypes.string,
  ownerActionLabel: PropTypes.string,
  onOwnerAction: PropTypes.func,
  ownerGuidance: PropTypes.string,
  memberGuidance: PropTypes.string,
  technicalDetails: PropTypes.string,
  sx: PropTypes.object,
};
