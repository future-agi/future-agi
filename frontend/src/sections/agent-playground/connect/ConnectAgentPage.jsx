import { useState } from "react";
import { Helmet } from "react-helmet-async";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Box, Button, IconButton, Stack, Typography } from "@mui/material";
import { useConnectAvailability } from "src/api/agents/agentConnect";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import Iconify from "src/components/iconify";
import PageHeader from "src/components/page-header";
import SideDrawer from "src/sections/simulate/environments/components/SideDrawer";
import { CONNECTED_AGENTS_PATH } from "../agentsTabs";
import ConnectSection from "src/sections/simulate/environments/buildDrawer/ConnectSection";
import BrandLogoTile from "src/sections/simulate/environments/buildDrawer/LogoTile";
import GitHubConnectFlow from "./GitHubConnectFlow";
import PlatformConnectFlow from "./PlatformConnectFlow";
import SdkFrameworks from "./SdkFrameworks";
import UploadConnectFlow from "./UploadConnectFlow";
import UploadDropZone from "./UploadDropZone";
import {
  AGENT_CONNECT_ITEMS,
  COMING_SOON_FRAMEWORKS,
  GITHUB_SOURCE,
  LIVE_FRAMEWORKS,
  LIVE_FRAMEWORK_IDS,
  PLATFORM_SOURCES,
  UPLOAD_SOURCE,
  connectItemOf,
} from "./connectSources";
import {
  clearConnectDraft,
  hasConnectDraft,
  saveConnectDraft,
} from "./connectDraft";

export default function ConnectAgentPage() {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const source = params.get("source");
  const prefillProjectId = params.get("projectId") || null;
  const prefillProjectName = params.get("projectName") || null;
  const withPrefill = (next = {}) => ({
    ...(prefillProjectId ? { projectId: prefillProjectId } : {}),
    ...(prefillProjectName ? { projectName: prefillProjectName } : {}),
    ...next,
  });
  const onGitHub = source === GITHUB_SOURCE;
  const onUpload = source === UPLOAD_SOURCE;
  const onPlatform = PLATFORM_SOURCES.includes(source);
  const drawerOpen = onGitHub || onUpload || onPlatform;
  const opened = drawerOpen ? connectItemOf(source) : null;
  const [confirmClose, setConfirmClose] = useState(false);
  const close = () => {
    if (hasConnectDraft(source)) {
      setConfirmClose(true);
      return;
    }
    setParams(withPrefill());
  };
  // A folder dropped on the page is already uploaded and being read, so the
  // drawer opens with the agents it found listed under the folder.
  const openScanned = ({ folder, scanId }) => {
    saveConnectDraft({ stage: "pick", folder, scanId }, UPLOAD_SOURCE);
    setParams(withPrefill({ source: UPLOAD_SOURCE }));
  };
  const discard = () => {
    clearConnectDraft(source);
    setConfirmClose(false);
    setParams(withPrefill());
  };

  const {
    data: availability,
    isPending: availabilityPending,
    isError: availabilityError,
  } = useConnectAvailability();
  const readingAvailable =
    !availabilityPending &&
    !availabilityError &&
    availability?.readingEnabled === true;
  const readingNote = availabilityPending
    ? "Checking whether agent reading is available for code connections…"
    : availabilityError
      ? "Code connections are unavailable because agent reading could not be verified."
      : !readingAvailable
        ? "Code connections are unavailable because agent reading is turned off."
        : null;
  const pageItems = readingAvailable
    ? AGENT_CONNECT_ITEMS
    : AGENT_CONNECT_ITEMS.map((item) =>
        LIVE_FRAMEWORK_IDS.has(item.id)
          ? { ...item, disabled: true, next: readingNote }
          : item,
      );
  const pickSource = (item) => {
    if (LIVE_FRAMEWORK_IDS.has(item.id)) {
      if (!readingAvailable) return;
      setParams(withPrefill({ source: GITHUB_SOURCE }));
      return;
    }
    setParams(withPrefill({ source: item.id }));
  };

  return (
    <Box sx={{ height: "100%", overflow: "auto", px: 3, pt: 2, pb: 4 }}>
      <Helmet>
        <title>New agent · Agents</title>
      </Helmet>
      <PageHeader
        back={
          <IconButton
            size="small"
            aria-label="Back to agents"
            onClick={() => navigate(CONNECTED_AGENTS_PATH)}
          >
            <Iconify icon="solar:alt-arrow-left-linear" width={20} />
          </IconButton>
        }
        title="New agent"
        description="Connect it from where it runs today."
      />
      <ConnectSection
        head={false}
        items={pageItems}
        onPick={pickSource}
        sdkSlot={
          <SdkFrameworks
            liveItems={LIVE_FRAMEWORKS}
            comingSoonItems={COMING_SOON_FRAMEWORKS}
            onPick={pickSource}
            readingAvailable={readingAvailable}
            readingNote={readingNote}
          />
        }
        uploadSlot={
          <UploadDropZone onScanned={openScanned} disabled={drawerOpen} />
        }
      />
      <SideDrawer open={drawerOpen} onClose={close} width={960}>
        {drawerOpen && (
          <Box
            sx={{
              height: "100%",
              display: "flex",
              flexDirection: "column",
              minHeight: 0,
            }}
          >
            <Stack
              direction="row"
              alignItems="center"
              spacing={1.5}
              sx={{
                px: 2.5,
                py: 1.75,
                pr: 6,
                borderBottom: "1px solid",
                borderColor: "divider",
                flexShrink: 0,
              }}
            >
              <BrandLogoTile
                logo={opened?.logo}
                icon={opened?.icon}
                size={32}
              />
              <Typography noWrap sx={{ typography: "m2", fontWeight: 600 }}>
                {onUpload ? "Upload a folder" : opened?.name}
              </Typography>
            </Stack>
            <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
              {onPlatform ? (
                <PlatformConnectFlow
                  key={source}
                  platform={source}
                  prefillProjectId={prefillProjectId}
                  prefillProjectName={prefillProjectName}
                />
              ) : onUpload ? (
                <UploadConnectFlow
                  prefillProjectId={prefillProjectId}
                  prefillProjectName={prefillProjectName}
                />
              ) : (
                <GitHubConnectFlow
                  outcome={params.get("github") || undefined}
                  prefillProjectId={prefillProjectId}
                  prefillProjectName={prefillProjectName}
                />
              )}
            </Box>
          </Box>
        )}
      </SideDrawer>
      <ConfirmDialog
        open={confirmClose}
        onClose={() => setConfirmClose(false)}
        title="Discard this agent?"
        content={
          <Typography sx={{ typography: "s2_1", color: "text.secondary" }}>
            The scan results and anything you entered will be discarded.
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={discard}
          >
            Discard
          </Button>
        }
      />
    </Box>
  );
}
