import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Stack,
  Typography,
  Popover,
} from "@mui/material";
import Iconify from "src/components/iconify";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { fDateTime } from "src/utils/format-time";
import {
  canMakeDefault,
  isDiscarded,
  isVersioningDisabled,
  useEnvironmentVersions,
  useMoveDefault,
} from "src/api/simulate-environments/versions";
import { named, numbered } from "./agents/agentVersionStatus";
import {
  REVIEW_COPY,
  VERSIONS_COPY,
  WORKSPACE_COPY,
} from "./workspace.constants";
import { refusalText } from "./evals/refusalText";
import MakeDefaultConfirm from "./versions/MakeDefaultConfirm";
import { VersionBadge } from "./versions/VersionBadge";
import ViewerLock from "../components/ViewerLock";
import useSimulationAccess from "../hooks/useSimulationAccess";

// The environment-version pin: the header names the default environment version,
// and clicking it lists every version of the world, where another active one
// can be made the default. Shown once the server has answered (a failed refresh
// keeps the last answer); hidden when versioning is off, has just been switched
// off, or the environment has no versions.
export default function EnvVersionPin({ env, onHistory, onReview }) {
  const [anchor, setAnchor] = useState(null);
  // The version waiting on the user's confirmation, with the default shown
  // when they picked it.
  const [confirming, setConfirming] = useState(null);
  const move = useMoveDefault(env?.id);
  const { canEdit } = useSimulationAccess();
  const enabled = Boolean(env?.versioning?.enabled);
  const { data, error } = useEnvironmentVersions(env?.id, {
    enabled,
  });
  const versions = (data?.environment || []).filter((v) => !isDiscarded(v));
  const current = data?.defaults?.environment;

  if (!enabled || !data || isVersioningDisabled(error) || !current) {
    return null;
  }
  const currentLabel = named(current);

  const open = (e) => setAnchor(e.currentTarget);
  const close = () => {
    setAnchor(null);
    move.reset();
  };
  const { pin } = WORKSPACE_COPY;
  const { makeDefault } = VERSIONS_COPY;
  const confirmMove = () =>
    move.mutate(
      {
        piece: "environment",
        versionId: confirming.version.id,
        expectedDefaultId: confirming.expectedDefaultId,
      },
      { onSettled: () => setConfirming(null) },
    );

  return (
    <>
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.625}
        role="button"
        tabIndex={0}
        aria-label={`${pin.prefix} ${currentLabel}`}
        aria-haspopup="dialog"
        aria-expanded={Boolean(anchor)}
        aria-controls={anchor ? "env-version-list" : undefined}
        onClick={open}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            open(e);
          }
        }}
        sx={{
          px: 0.875,
          height: 22,
          borderRadius: "4px",
          cursor: "pointer",
          border: "1px solid",
          color: "text.secondary",
          borderColor: "divider",
          bgcolor: "transparent",
          "&:hover": { borderColor: "text.disabled" },
        }}
      >
        <Iconify icon="solar:code-linear" width={11} sx={{ opacity: 0.75 }} />
        <OverflowTooltip title={`${pin.prefix} ${currentLabel}`}>
          <Typography
            noWrap
            sx={{ typography: "s3", fontWeight: 500, maxWidth: 240 }}
          >
            {pin.prefix} {currentLabel}
          </Typography>
        </OverflowTooltip>
        <Iconify
          data-testid="env-version-chevron"
          icon="solar:alt-arrow-down-linear"
          width={10}
          sx={{ opacity: 0.65 }}
        />
      </Stack>

      <Popover
        id="env-version-list"
        anchorEl={anchor}
        open={!!anchor}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: {
            role: "dialog",
            "aria-labelledby": "env-version-list-heading",
            sx: {
              minWidth: 336,
              maxWidth: 420,
              mt: 0.5,
              p: 0.75,
              borderRadius: "8px",
            },
          },
        }}
      >
        <Box sx={{ px: 1.25, pt: 0.75, pb: 1 }}>
          <Typography
            id="env-version-list-heading"
            sx={{
              typography: "s1",
              fontWeight: 500,
              color: "text.primary",
            }}
          >
            {pin.heading}
          </Typography>
          <Typography
            sx={{ typography: "s3", color: "text.subtitle", mt: 0.25 }}
          >
            {pin.subtitle}
          </Typography>
          {move.isError && (
            <Typography
              role="alert"
              sx={{ typography: "s3", color: "status.danger.fg", mt: 0.75 }}
            >
              {refusalText(move.error, makeDefault.error)}
            </Typography>
          )}
        </Box>

        <Stack
          spacing={0.5}
          component="ul"
          aria-labelledby="env-version-list-heading"
          sx={{ listStyle: "none", m: 0, p: 0 }}
        >
          {versions.map((v) => (
            <Box
              component="li"
              key={v.id}
              data-testid="env-version-item"
              sx={{
                px: 1.25,
                py: 1.125,
                borderRadius: "4px",
                bgcolor: v.isDefault ? "action.selected" : "transparent",
              }}
            >
              <Stack
                direction="row"
                alignItems="center"
                spacing={0.625}
                flexWrap="wrap"
                rowGap={0.375}
              >
                <Typography
                  sx={{
                    typography: "s1",
                    fontWeight: 500,
                    fontFamily: "ui-monospace, Menlo, monospace",
                  }}
                >
                  {v.label || VERSIONS_COPY.unlabelled}
                  {v.name && (
                    <Box component="span" sx={{ fontFamily: "fontFamily" }}>
                      {` · ${v.name}`}
                    </Box>
                  )}
                </Typography>
                {v.isDefault && <VersionBadge label={pin.default} />}
                {VERSIONS_COPY.status[v.status] && (
                  <VersionBadge label={VERSIONS_COPY.status[v.status]} />
                )}
              </Stack>
              {v.summary && v.summary !== v.name && (
                <Typography
                  sx={{ typography: "s3", color: "text.secondary", mt: 0.375 }}
                >
                  {v.summary}
                </Typography>
              )}
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.subtitle",
                  mt: 0.25,
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {[
                  fDateTime(v.createdAt),
                  v.createdBy && VERSIONS_COPY.by(v.createdBy),
                ]
                  .filter(Boolean)
                  .join(" · ")}
              </Typography>
              {v.status === "draft" && (
                <>
                  <Typography
                    sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}
                  >
                    {pin.draftNote}
                  </Typography>
                  {onReview && (
                    <Button
                      size="small"
                      variant="outlined"
                      color="inherit"
                      onClick={() => {
                        close();
                        onReview();
                      }}
                      sx={{ mt: 0.75 }}
                    >
                      {REVIEW_COPY.reviewAndSave}
                    </Button>
                  )}
                </>
              )}
              {canMakeDefault("environment", v) && (
                <ViewerLock
                  locked={!canEdit}
                  title={WORKSPACE_COPY.viewer.versions}
                >
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    disabled={!canEdit || move.isPending}
                    onClick={() =>
                      // The default shown now, so a refresh before the
                      // confirm can't change what the server checks against.
                      setConfirming({
                        version: v,
                        expectedDefaultId: current.id,
                      })
                    }
                    sx={{ mt: 0.75 }}
                  >
                    {pin.rollBack(numbered(v))}
                  </Button>
                </ViewerLock>
              )}
            </Box>
          ))}
        </Stack>
        {onHistory && (
          <Box
            sx={{
              px: 1.25,
              pt: 1,
              pb: 0.25,
              mt: 0.75,
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            <ButtonBase
              onClick={() => {
                close();
                onHistory();
              }}
              sx={{
                typography: "s3",
                fontWeight: 500,
                color: "primary.main",
                borderRadius: "4px",
                "&.Mui-focusVisible": {
                  outline: "2px solid",
                  outlineColor: "primary.main",
                  outlineOffset: 2,
                },
              }}
            >
              {pin.fullHistory}
            </ButtonBase>
          </Box>
        )}
      </Popover>
      <MakeDefaultConfirm
        piece="environment"
        version={confirming?.version ?? null}
        pending={move.isPending}
        rollBack
        onConfirm={confirmMove}
        onClose={() => setConfirming(null)}
      />
    </>
  );
}

EnvVersionPin.propTypes = {
  env: PropTypes.shape({
    id: PropTypes.string,
    versioning: PropTypes.shape({ enabled: PropTypes.bool }),
  }).isRequired,
  // Opens the History tab; no link without it.
  onHistory: PropTypes.func,
  // Opens the Review and save drawer, offered on the draft row.
  onReview: PropTypes.func,
};

// Small tag. Neutral by default (11/500 secondary on action.selected); a status
// role (`role`, or a role name passed as `tone`) tints it with the status tokens.
