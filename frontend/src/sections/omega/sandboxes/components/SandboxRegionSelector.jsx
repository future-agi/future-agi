import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Typography from "@mui/material/Typography";

import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";

import { currentScope } from "../../code/target";
import {
  getActiveRegion,
  getComingSoonRegions,
  getSandboxRegions,
  loadRequestedRegions,
} from "../lib/regions";
import MultiRegionRequestDialog from "./MultiRegionRequestDialog";

function useRequestedRegions() {
  const { currentOrganizationId } = useOrganization();
  const { currentWorkspaceId } = useWorkspace();
  const fallbackScope = currentScope();
  const organizationId = currentOrganizationId || fallbackScope.organizationId;
  const workspaceId = currentWorkspaceId || fallbackScope.workspaceId;
  const [requestedIds, setRequestedIds] = useState(() =>
    loadRequestedRegions(organizationId, workspaceId),
  );

  useEffect(() => {
    setRequestedIds(loadRequestedRegions(organizationId, workspaceId));
  }, [organizationId, workspaceId]);

  return [requestedIds, setRequestedIds];
}

/**
 * Region picker shown inside CreateSandboxForm.
 * Keeps the active region selected (no invalid payload changes) and lets users
 * click any upcoming region to open the PostHog-tracked access request dialog.
 */
export function SandboxRegionSelector({ surface = "create_drawer" }) {
  const regions = useMemo(() => getSandboxRegions(), []);
  const [requestedIds, setRequestedIds] = useRequestedRegions();
  const [dialogOpen, setDialogOpen] = useState(false);
  const [preselectedRegion, setPreselectedRegion] = useState(null);

  const openFor = (regionId) => {
    setPreselectedRegion(regionId);
    setDialogOpen(true);
  };

  return (
    <Box
      data-testid="create-region"
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          justifyContent: "space-between",
          gap: 1,
          flexWrap: "wrap",
        }}
      >
        <Box>
          <Typography
            typography="s1"
            fontWeight="fontWeightMedium"
            color="text.primary"
          >
            Region
          </Typography>
          <Typography typography="s2" color="text.secondary">
            Sandboxes launch in your active region. Request access for upcoming
            multi-region and BYOC zones.
          </Typography>
        </Box>
        <Button
          size="small"
          variant="text"
          onClick={() => openFor(null)}
          data-testid="create-region-request-all"
          sx={{ typography: "s2", minWidth: 0, flexShrink: 0 }}
        >
          Request region access
        </Button>
      </Box>

      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", sm: "repeat(2, 1fr)" },
          gap: 1,
        }}
      >
        {regions.map((region) => {
          const isActive = region.status === "active";
          const isRequested = requestedIds.includes(region.id);
          const cardContent = (
            <>
              <Box sx={{ minWidth: 0 }}>
                <Typography
                  typography="s2"
                  fontWeight={isActive ? 600 : 500}
                  color="text.primary"
                  noWrap
                >
                  {region.name}
                </Typography>
                <Typography typography="s3" color="text.secondary" noWrap>
                  {region.location}
                </Typography>
              </Box>
              {isActive ? (
                <Chip
                  size="small"
                  label="Active"
                  color="success"
                  variant="outlined"
                  sx={{ flexShrink: 0 }}
                />
              ) : (
                <Chip
                  size="small"
                  label={isRequested ? "Requested" : "Coming soon"}
                  color={isRequested ? "info" : "default"}
                  variant="outlined"
                  sx={{ flexShrink: 0 }}
                />
              )}
            </>
          );
          if (isActive) {
            return (
              <Box
                key={region.id}
                data-testid={`region-card-${region.id}`}
                aria-label={`${region.name} (${region.location}), Active region`}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 1,
                  px: 1.5,
                  py: 1,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "primary.main",
                  bgcolor: "action.selected",
                  width: "100%",
                }}
              >
                {cardContent}
              </Box>
            );
          }
          return (
            <Box
              key={region.id}
              component="button"
              type="button"
              onClick={() => openFor(region.id)}
              data-testid={`region-card-${region.id}`}
              aria-label={`${region.name} (${region.location}), ${isRequested ? "Requested" : "Coming soon"} — request access`}
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 1,
                px: 1.5,
                py: 1,
                borderRadius: 1,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.paper",
                color: "inherit",
                font: "inherit",
                textAlign: "left",
                width: "100%",
                cursor: "pointer",
                transition:
                  "border-color 120ms ease, background-color 120ms ease",
                "&:hover": {
                  borderColor: "primary.light",
                  bgcolor: "background.neutral",
                },
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "primary.main",
                  outlineOffset: 1,
                },
              }}
            >
              {cardContent}
            </Box>
          );
        })}
      </Box>

      <MultiRegionRequestDialog
        open={dialogOpen}
        onClose={() => setDialogOpen(false)}
        preselectedRegion={preselectedRegion}
        surface={surface}
        onSubmitted={(updated) => setRequestedIds(updated)}
      />
    </Box>
  );
}

SandboxRegionSelector.propTypes = {
  surface: PropTypes.string,
};

/**
 * Compact banner for SandboxesListPage and SandboxSettingsPage highlighting
 * active + upcoming regions with a PostHog-tracked Request Access CTA.
 */
export function MultiRegionBanner({ surface = "list_page", sx = undefined }) {
  const activeRegion = useMemo(() => getActiveRegion(), []);
  const comingSoonRegions = useMemo(() => getComingSoonRegions(), []);
  const [requestedIds, setRequestedIds] = useRequestedRegions();
  const [dialogOpen, setDialogOpen] = useState(false);

  const previewNames = comingSoonRegions
    .slice(0, 6)
    .map((r) => r.name.replace("Asia Pacific ", ""))
    .join(" · ");

  return (
    <Box
      data-testid={`multi-region-banner-${surface}`}
      sx={[
        {
          px: 2,
          py: 1.25,
          borderRadius: 1,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.neutral",
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1.5,
        },
        ...(Array.isArray(sx) ? sx : [sx]),
      ]}
    >
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: 0.25,
          minWidth: 0,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            flexWrap: "wrap",
          }}
        >
          <Typography typography="s2" fontWeight={600} color="text.primary">
            Multi-region sandboxes
          </Typography>
          <Chip size="small" label="Coming soon" variant="outlined" />
          <Chip
            size="small"
            label={`Active: ${activeRegion.name}`}
            color="success"
            variant="outlined"
          />
          {requestedIds.length > 0 && (
            <Chip
              size="small"
              label={`Requested (${requestedIds.length})`}
              color="info"
              variant="outlined"
              data-testid="multi-region-banner-requested"
            />
          )}
        </Box>
        <Typography typography="s3" color="text.secondary">
          Planned zones: {previewNames} · Private VPC / BYOC
        </Typography>
      </Box>

      <Button
        size="small"
        variant="outlined"
        color="inherit"
        onClick={() => setDialogOpen(true)}
        data-testid={`multi-region-request-btn-${surface}`}
        sx={{ flexShrink: 0 }}
      >
        Request access
      </Button>

      <MultiRegionRequestDialog
        open={dialogOpen}
        onClose={() => setDialogOpen(false)}
        surface={surface}
        onSubmitted={(updated) => setRequestedIds(updated)}
      />
    </Box>
  );
}

MultiRegionBanner.propTypes = {
  surface: PropTypes.string,
  sx: PropTypes.oneOfType([PropTypes.object, PropTypes.array]),
};

export default SandboxRegionSelector;
