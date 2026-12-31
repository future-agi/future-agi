import { useRef, useState } from "react";
import { Helmet } from "react-helmet-async";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import PageHeader from "src/components/page-header";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import SideDrawer from "src/sections/simulate/environments/components/SideDrawer";
import {
  UploadLockContext,
  useUploadLock,
} from "src/sections/simulate/environments/components/uploadLock";
import ReturnToTopicBanner from "src/sections/simulate/environments/workspace/ReturnToTopicBanner";
import { CONNECTING_AGENT } from "src/sections/simulate/environments/workspace/returnToTopic";
import { CONNECTED_AGENTS_PATH } from "../agentsTabs";
import ConnectSection from "src/sections/simulate/environments/buildDrawer/ConnectSection";
import BrandLogoTile from "src/sections/simulate/environments/buildDrawer/LogoTile";
import useConnectWays, {
  requiresReading,
} from "src/sections/simulate/environments/buildDrawer/useConnectWays";
import GitHubConnectFlow from "./GitHubConnectFlow";
import PlatformConnectFlow from "./PlatformConnectFlow";
import SdkFrameworks from "./SdkFrameworks";
import UploadConnectFlow from "./UploadConnectFlow";
import UploadDropZone from "./UploadDropZone";
import DraftStrip from "src/sections/common/agents/DraftStrip";
import DiscardChangesDialog from "src/sections/common/agents/DiscardChangesDialog";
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
  connectDraftRow,
  readConnectDraft,
  saveConnectDraft,
  useDraftsVersion,
} from "./connectDraft";
import {
  FOLDER_KIND,
  scannedFolder,
  uploadTitleFor,
} from "src/sections/common/agents/uploadKind";

const VIEWER_CONNECT_BANNER =
  "You have view-only access in this workspace. Ask a member or admin to connect an agent.";
const VIEWER_CONNECT_NOTE = "You don't have permission to connect agents.";

// The kept drafts, except the one the open drawer is showing.
const draftRows = (openSource) =>
  [UPLOAD_SOURCE, GITHUB_SOURCE]
    .filter((source) => source !== openSource)
    .map((source) => connectDraftRow(source, readConnectDraft(source)))
    .filter(Boolean);

export default function ConnectAgentPage() {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const { canEdit: canConnect } = useSimulationAccess();
  const source = params.get("source");
  const prefillProjectId = params.get("projectId") || null;
  const prefillProjectName = params.get("projectName") || null;
  const withPrefill = (next = {}) => ({
    ...(prefillProjectId ? { projectId: prefillProjectId } : {}),
    ...(prefillProjectName ? { projectName: prefillProjectName } : {}),
    ...next,
  });
  const drawerOpen = [
    GITHUB_SOURCE,
    UPLOAD_SOURCE,
    ...PLATFORM_SOURCES,
  ].includes(source);
  // The drawer keeps showing its source while it slides shut; MUI unmounts it after.
  const [lastShown, setLastShown] = useState(drawerOpen ? source : null);
  if (drawerOpen && lastShown !== source) setLastShown(source);
  const shown = drawerOpen ? source : lastShown;
  const onUpload = shown === UPLOAD_SOURCE;
  const onPlatform = PLATFORM_SOURCES.includes(shown);
  const opened = shown ? connectItemOf(shown) : null;
  const [uploadKind, setUploadKind] = useState(FOLDER_KIND);
  // An upload in flight dies if its drawer or this page goes, so both stay put.
  const [uploading, reportUpload] = useUploadLock();
  useDraftsVersion();
  const hasChanges =
    !!shown && !!connectDraftRow(shown, readConnectDraft(shown));
  // Discarding always asks first: from a strip row, or from the open drawer (which then closes).
  const [discarding, setDiscarding] = useState(null);
  const clearOnExit = useRef(null);
  const discard = () => {
    const { source: from, closing } = discarding;
    clearConnectDraft(from);
    setDiscarding(null);
    if (!closing) return;
    // The flow can still save while it slides out; clear again once it's gone.
    clearOnExit.current = from;
    setParams(withPrefill());
  };
  // Closing keeps the draft; the strip below the header brings it back.
  const close = () => {
    if (!uploading) setParams(withPrefill());
  };
  // A folder dropped on the page is already uploaded and being read, so the
  // drawer opens with the agents it found listed under the folder.
  const openScanned = ({ folder, scanId, kind }) => {
    saveConnectDraft(
      { stage: "pick", folder: scannedFolder({ folder, kind }), scanId },
      UPLOAD_SOURCE,
    );
    setParams(withPrefill({ source: UPLOAD_SOURCE }));
  };

  const { note: readingNote } = useConnectWays();
  const readingAvailable = readingNote === null;
  const pageItems = AGENT_CONNECT_ITEMS.map((item) => {
    if (!canConnect) {
      return { ...item, disabled: true, next: VIEWER_CONNECT_NOTE };
    }
    if (
      !readingAvailable &&
      (LIVE_FRAMEWORK_IDS.has(item.id) || requiresReading(item))
    ) {
      return { ...item, disabled: true, next: readingNote };
    }
    return item;
  });
  const pickSource = (item) => {
    if (!canConnect) return;
    setParams(
      withPrefill({
        source: LIVE_FRAMEWORK_IDS.has(item.id) ? GITHUB_SOURCE : item.id,
      }),
    );
  };

  return (
    <UploadLockContext.Provider value={reportUpload}>
      <Box sx={{ height: "100%", overflow: "auto", px: 3, pt: 2, pb: 4 }}>
        <Helmet>
          <title>New agent · Agents</title>
        </Helmet>
        <PageHeader
          back={
            <IconButton
              size="small"
              aria-label="Back to agents"
              disabled={uploading}
              onClick={() => navigate(CONNECTED_AGENTS_PATH)}
            >
              <Iconify icon="solar:alt-arrow-left-linear" width={18} />
            </IconButton>
          }
          title="New agent"
          description={
            prefillProjectName
              ? `Connect the one that sends ${prefillProjectName}'s traces, from where it runs today.`
              : "Connect it from where it runs today."
          }
        />
        <ReturnToTopicBanner environmentId={CONNECTING_AGENT} />
        {!canConnect && (
          <Alert
            severity="info"
            data-testid="connect-agent-viewer-banner"
            sx={{ mb: 2 }}
          >
            {VIEWER_CONNECT_BANNER}
          </Alert>
        )}
        <DraftStrip
          disabled={uploading || !canConnect}
          sx={{ mb: 2 }}
          rows={draftRows(drawerOpen ? source : null).map((row) => ({
            ...row,
            onOpen: () => {
              if (!canConnect) return;
              setParams(withPrefill({ source: row.key }));
            },
            onDiscard: () => setDiscarding({ source: row.key }),
          }))}
        />
        <ConnectSection
          head={false}
          items={
            uploading
              ? pageItems.map((item) => ({ ...item, disabled: true }))
              : pageItems
          }
          onPick={pickSource}
          sdkSlot={
            <SdkFrameworks
              liveItems={LIVE_FRAMEWORKS}
              comingSoonItems={COMING_SOON_FRAMEWORKS}
              onPick={pickSource}
              readingNote={readingNote}
              disabled={uploading || !canConnect}
            />
          }
          uploadSlot={
            <UploadDropZone
              onScanned={openScanned}
              disabled={drawerOpen || !readingAvailable || !canConnect}
              unavailableNote={readingNote}
            />
          }
        />
        {/* Beside the page: a click outside never closes it or loses the scan. */}
        <SideDrawer
          open={drawerOpen}
          onClose={close}
          closeDisabled={uploading}
          onExited={() => {
            if (clearOnExit.current) clearConnectDraft(clearOnExit.current);
            clearOnExit.current = null;
          }}
          width={960}
          beside
        >
          {shown && (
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
                <Typography
                  noWrap
                  sx={{
                    typography: "m2",
                    fontWeight: 600,
                    flex: 1,
                    minWidth: 0,
                  }}
                >
                  {onUpload ? uploadTitleFor(uploadKind) : opened?.name}
                </Typography>
                {hasChanges && (
                  <Button
                    size="small"
                    color="inherit"
                    disabled={uploading}
                    onClick={() =>
                      setDiscarding({ source: shown, closing: true })
                    }
                    sx={{ flexShrink: 0, color: "text.secondary" }}
                  >
                    Discard changes
                  </Button>
                )}
              </Stack>
              <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
                {onPlatform ? (
                  <PlatformConnectFlow
                    key={shown}
                    platform={shown}
                    prefillProjectId={prefillProjectId}
                    prefillProjectName={prefillProjectName}
                  />
                ) : onUpload ? (
                  <UploadConnectFlow
                    onSourceKind={setUploadKind}
                    showLocalAlk
                    prefillProjectId={prefillProjectId}
                    prefillProjectName={prefillProjectName}
                  />
                ) : (
                  <GitHubConnectFlow
                    outcome={params.get("github") || undefined}
                    showLocalAlk
                    prefillProjectId={prefillProjectId}
                    prefillProjectName={prefillProjectName}
                  />
                )}
              </Box>
            </Box>
          )}
        </SideDrawer>
        <DiscardChangesDialog
          open={!!discarding}
          onCancel={() => setDiscarding(null)}
          onDiscard={discard}
        />
      </Box>
    </UploadLockContext.Provider>
  );
}
