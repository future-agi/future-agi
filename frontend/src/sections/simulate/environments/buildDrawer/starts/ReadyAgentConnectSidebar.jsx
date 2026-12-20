import PropTypes from "prop-types";
import { useCallback, useEffect, useRef, useState } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import { Box, Button, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { useConnectAvailability } from "src/api/agents/agentConnect";
import GitHubConnectFlow from "src/sections/agent-playground/connect/GitHubConnectFlow";
import UploadConnectFlow from "src/sections/agent-playground/connect/UploadConnectFlow";
import PlatformConnectFlow from "src/sections/agent-playground/connect/PlatformConnectFlow";
import { AGENT_CONNECT_ITEMS } from "src/sections/agent-playground/connect/connectSources";
import {
  FOLDER_KIND,
  uploadTitleFor,
} from "src/sections/agent-playground/connect/uploadKind";
import ConnectSection from "../ConnectSection";
import { connectNoteFor } from "../buildDrawerCatalog";
import { PANEL_SX } from "../drawerStyles";

export const READY_CONNECT_PARAM = "connectReady";

// Reuse the persisted connection forms from Agents inline inside the host
// drawer, keeping the world's picker mounted underneath. The URL also brings
// GitHub OAuth back here.
export default function ReadyAgentConnectSidebar({
  worldId,
  modality,
  onConnected,
  onBusyChange,
}) {
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const requestedSource = params.get(READY_CONNECT_PARAM);
  const source = requestedSource;
  const [busy, setBusy] = useState(false);
  const [uploadKind, setUploadKind] = useState(FOLDER_KIND);
  const busyRef = useRef(false);
  const onBusyChangeRef = useRef(onBusyChange);
  useEffect(() => {
    onBusyChangeRef.current = onBusyChange;
  }, [onBusyChange]);
  const handleBusyChange = useCallback((next) => {
    const flag = Boolean(next);
    busyRef.current = flag;
    setBusy(flag);
    onBusyChangeRef.current?.(flag);
  }, []);
  useEffect(() => {
    if (!requestedSource && busyRef.current) {
      busyRef.current = false;
      setBusy(false);
      onBusyChangeRef.current?.(false);
    }
  }, [requestedSource]);
  useEffect(
    () => () => {
      if (busyRef.current) {
        busyRef.current = false;
        onBusyChangeRef.current?.(false);
      }
    },
    [],
  );
  const { data, isPending, isError } = useConnectAvailability();
  const readingEnabled = data?.readingEnabled === true;
  const allowed =
    modality === "voice"
      ? ["github", "upload", "retell", "vapi"]
      : ["github", "upload", "retell", "chat_endpoint"];
  const items = AGENT_CONNECT_ITEMS.filter(
    (item) =>
      allowed.includes(item.id) &&
      (readingEnabled || !["github", "upload"].includes(item.id)),
  ).map((item) =>
    item.id === "retell" && modality === "text"
      ? { ...item, next: "Add your Retell AI API key and the agent · Chat" }
      : item,
  );
  const opened = items.find((item) => item.id === source);
  const changeSource = (next) => {
    setParams(
      (previous) => {
        const updated = new URLSearchParams(previous);
        if (next) updated.set(READY_CONNECT_PARAM, next);
        else updated.delete(READY_CONNECT_PARAM);
        updated.delete("github");
        return updated;
      },
      { replace: true },
    );
  };
  const connected = (saved) => {
    handleBusyChange(false);
    onConnected(typeof saved === "string" ? saved : saved.id);
    changeSource(null);
  };

  if (!requestedSource) return null;

  const draftKey = `ready.connect.${worldId}.${source}`;
  const returnParams = new URLSearchParams(params);
  returnParams.delete("github");
  const common = { onConnected: connected, onBusyChange: handleBusyChange };
  return (
    <Stack sx={{ ...PANEL_SX, overflow: "hidden" }}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{
          px: 2,
          py: 1.5,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        {opened && (
          <Button
            size="small"
            color="inherit"
            disabled={busy}
            onClick={() => changeSource("new")}
            startIcon={<Iconify icon="solar:arrow-left-linear" width={13} />}
          >
            Back
          </Button>
        )}
        <Typography sx={{ typography: "s1", fontWeight: 500, flex: 1 }}>
          {opened?.id === "upload"
            ? uploadTitleFor(uploadKind)
            : opened?.name || "Connect a new agent"}
        </Typography>
        <IconButton
          aria-label="Close"
          size="small"
          disabled={busy}
          onClick={() => {
            if (!busy) changeSource(null);
          }}
          sx={{ color: "text.secondary" }}
        >
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      </Stack>
      <Box>
        {opened?.id === "github" ? (
          <GitHubConnectFlow
            {...common}
            draftKey={draftKey}
            returnTo={`${location.pathname}?${returnParams}`}
            outcome={params.get("github") || undefined}
          />
        ) : opened?.id === "upload" ? (
          <UploadConnectFlow
            {...common}
            draftKey={draftKey}
            onSourceKind={setUploadKind}
          />
        ) : opened ? (
          <PlatformConnectFlow
            key={source}
            {...common}
            platform={source}
            modality={modality}
          />
        ) : (
          <Box sx={{ p: 2 }}>
            <ConnectSection
              head={false}
              items={items}
              channelNote={connectNoteFor(modality)}
              onPick={(item) => changeSource(item.id)}
              availabilityNote={
                isPending
                  ? "Checking code connection availability…"
                  : isError
                    ? "Couldn't check code connection availability."
                    : !readingEnabled
                      ? "Code connections are disabled in this workspace. Workspace operators can enable GitHub and folder uploads by setting HARNESS_AGENT_READING_ENABLED=true in deployment settings (see INSTALLATION.md)."
                      : null
              }
              uploadSlot={({ item, onPick }) => (
                <Button variant="outlined" sx={{ m: 2 }} onClick={() => onPick(item)}>
                  Upload a folder
                </Button>
              )}
            />
          </Box>
        )}
      </Box>
    </Stack>
  );
}
ReadyAgentConnectSidebar.propTypes = {
  worldId: PropTypes.string.isRequired,
  modality: PropTypes.oneOf(["voice", "text"]).isRequired,
  onConnected: PropTypes.func.isRequired,
  onBusyChange: PropTypes.func,
};
