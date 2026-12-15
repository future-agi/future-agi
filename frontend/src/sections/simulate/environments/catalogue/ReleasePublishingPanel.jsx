import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import { enqueueSnackbar } from "notistack";
import { Button, MenuItem, Stack, TextField, Typography } from "@mui/material";

import {
  useHarnessReleaseInstalls,
  useHarnessReleaseVersions,
  useInstallHarnessReleaseVersion,
  usePublishHarnessRelease,
} from "src/api/harness/releasePublishing";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { BTN_SX, T12 } from "../buildDrawer/drawerStyles";

// Publish an organization environment version to the organization, and install an exact
// published version. Each installed version is pinned and kept alongside the others.
export default function ReleasePublishingPanel({
  release,
  activeReleaseId = null,
  onUseInstall = null,
  canEdit = true,
  canPublish = false,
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

  useEffect(() => {
    if (selected === "" && published.length) {
      setSelected(published[published.length - 1].version);
    }
  }, [published, selected]);

  if (!release || release.system) return null;

  const isPrivate = (current?.visibility || release.visibility) !== "org";

  const handlePublish = () =>
    publish.mutate(release.id, {
      onSuccess: (data) =>
        enqueueSnackbar(
          `Version ${data.version} published to your organization`,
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

  return (
    <Stack spacing={1.5} data-testid="release-publishing-panel">
      {canPublish && isPrivate && (
        <Stack direction="row" spacing={1} alignItems="center">
          <Typography sx={{ ...T12, color: "text.secondary", flex: 1 }}>
            Private to you. Publishing shares this version with your
            organization; a published version cannot be changed.
          </Typography>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            sx={{ ...BTN_SX, borderColor: "divider" }}
            disabled={publish.isPending}
            onClick={handlePublish}
          >
            Publish to organization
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
                  variant={isActive ? "contained" : "outlined"}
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
}

ReleasePublishingPanel.propTypes = {
  release: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    system: PropTypes.bool,
    visibility: PropTypes.string,
  }),
  activeReleaseId: PropTypes.string,
  onUseInstall: PropTypes.func,
  canEdit: PropTypes.bool,
  canPublish: PropTypes.bool,
};
