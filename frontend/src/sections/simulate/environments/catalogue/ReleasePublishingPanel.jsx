import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  Button,
  Collapse,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  useHarnessReleaseInstalls,
  useHarnessReleaseVersions,
  useInstallHarnessReleaseVersion,
  usePublishHarnessRelease,
} from "src/api/harness/releasePublishing";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { BTN_SX, T12, T13 } from "../buildDrawer/drawerStyles";

// Share an organization environment version with the organization, and install
// an exact shared version. Each installed version is pinned alongside the others.
export default function ReleasePublishingPanel({
  release,
  entry = null,
  activeReleaseId = null,
  onUseInstall = null,
  canEdit = true,
  canPublish = false,
  collapsible = false,
  defaultExpanded = false,
}) {
  const name = release?.name;
  const versionsQuery = useHarnessReleaseVersions(name);
  const installsQuery = useHarnessReleaseInstalls(name);
  const publish = usePublishHarnessRelease(name);
  const install = useInstallHarnessReleaseVersion(name);

  const versions = useMemo(
    () => versionsQuery.data?.results || [],
    [versionsQuery.data],
  );
  const published = versions.filter((one) => one.published);
  const installs = useMemo(
    () => installsQuery.data?.results || [],
    [installsQuery.data],
  );
  const installed = new Set(installs.map((one) => one.version));
  const current = versions.find((one) => one.release_id === release?.id);
  const [selected, setSelected] = useState("");
  const [expanded, setExpanded] = useState(defaultExpanded);

  useEffect(() => {
    if (selected === "" && published.length) {
      setSelected(published[published.length - 1].version);
    }
  }, [published, selected]);

  if (!release || release.system) return null;

  const isPrivate = (current?.visibility || release.visibility) !== "org";
  const isCreator =
    entry?.created_by_me !== false &&
    entry?.is_creator !== false &&
    release?.created_by_me !== false &&
    release?.is_creator !== false &&
    current?.created_by_me !== false &&
    current?.is_creator !== false;
  const canShare = Boolean(canPublish && isPrivate && isCreator);

  const handlePublish = () =>
    publish.mutate(release.id, {
      onSuccess: (data) =>
        enqueueSnackbar(
          `Version ${data.version} shared with your organization`,
          {
            variant: "success",
          },
        ),
      onError: (error) =>
        enqueueSnackbar(errorMessage(error), { variant: "error" }),
    });

  const handleInstall = () =>
    install.mutate(
      { name, version: Number(selected) },
      {
        onSuccess: (data) =>
          enqueueSnackbar(`Version ${data.version} installed`, {
            variant: "success",
          }),
        onError: (error) =>
          enqueueSnackbar(errorMessage(error), { variant: "error" }),
      },
    );

  const queriesSettled = !versionsQuery.isLoading && !installsQuery.isLoading;
  const hasAnyContent = canShare || published.length > 0 || installs.length > 0;
  if (collapsible && queriesSettled && !hasAnyContent) {
    return null;
  }

  const content = (
    <Stack spacing={1.5} data-testid="release-publishing-panel">
      {canShare && (
        <Stack direction="row" spacing={1} alignItems="center">
          <Typography sx={{ ...T12, color: "text.secondary", flex: 1 }}>
            Everyone in your organization can use this exact version. It
            can&apos;t be changed after sharing.
          </Typography>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            sx={{ ...BTN_SX, borderColor: "divider", flexShrink: 0 }}
            disabled={publish.isPending}
            onClick={handlePublish}
          >
            Share with organization
          </Button>
        </Stack>
      )}
      {published.length > 0 && (
        <Stack direction="row" spacing={1} alignItems="center">
          <TextField
            select
            size="small"
            label="Version"
            value={selected}
            onChange={(event) => setSelected(event.target.value)}
            sx={{ minWidth: 160 }}
            inputProps={{ "data-testid": "release-version-picker" }}
          >
            {published.map((one) => (
              <MenuItem key={one.release_id} value={one.version}>
                {`Version ${one.version}${
                  installed.has(one.version) ? " (installed)" : ""
                }`}
              </MenuItem>
            ))}
          </TextField>
          <Button
            size="small"
            variant="contained"
            color="primary"
            sx={BTN_SX}
            disabled={
              !canEdit ||
              selected === "" ||
              installed.has(Number(selected)) ||
              install.isPending
            }
            onClick={handleInstall}
          >
            Install version
          </Button>
        </Stack>
      )}
      {installs.length > 0 && (
        <Stack spacing={0.75} data-testid="installed-release-versions">
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            Installed in this workspace
          </Typography>
          <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
            {installs.map((one) => {
              const isActive = activeReleaseId === one.release_id;
              return onUseInstall && one.can_run !== false && one.release ? (
                <Button
                  key={one.id || `${one.version}`}
                  size="small"
                  variant="outlined"
                  color={isActive ? "primary" : "inherit"}
                  disabled={isActive}
                  onClick={() => onUseInstall(one)}
                  sx={{
                    ...BTN_SX,
                    ...(isActive ? {} : { borderColor: "divider" }),
                  }}
                >
                  {isActive ? `Using v${one.version}` : `Use v${one.version}`}
                </Button>
              ) : (
                <Typography
                  key={one.id || `${one.version}`}
                  sx={{ ...T12, color: "text.secondary" }}
                >
                  {`Version ${one.version} (installed)`}
                </Typography>
              );
            })}
          </Stack>
        </Stack>
      )}
    </Stack>
  );

  if (!collapsible) return content;

  return (
    <Box
      data-testid="sharing-and-versions-section"
      sx={{
        pt: 2,
        mt: 2,
        borderTop: "1px solid",
        borderColor: "divider",
      }}
    >
      <Button
        size="small"
        color="inherit"
        aria-expanded={expanded ? "true" : "false"}
        data-testid="sharing-and-versions-toggle"
        onClick={() => setExpanded((prev) => !prev)}
        endIcon={
          <Iconify
            icon={
              expanded
                ? "solar:alt-arrow-up-linear"
                : "solar:alt-arrow-down-linear"
            }
            width={14}
          />
        }
        sx={{
          ...T13,
          fontWeight: 500,
          color: "text.secondary",
          px: 0,
          "&:hover": { bgcolor: "transparent", color: "text.primary" },
        }}
      >
        Sharing &amp; versions
      </Button>
      <Collapse in={expanded} unmountOnExit>
        <Box sx={{ pt: 1.5 }}>{content}</Box>
      </Collapse>
    </Box>
  );
}

ReleasePublishingPanel.propTypes = {
  release: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    system: PropTypes.bool,
    visibility: PropTypes.string,
    is_creator: PropTypes.bool,
    created_by_me: PropTypes.bool,
  }),
  entry: PropTypes.shape({
    is_creator: PropTypes.bool,
    created_by_me: PropTypes.bool,
  }),
  activeReleaseId: PropTypes.string,
  onUseInstall: PropTypes.func,
  canEdit: PropTypes.bool,
  canPublish: PropTypes.bool,
  collapsible: PropTypes.bool,
  defaultExpanded: PropTypes.bool,
};
