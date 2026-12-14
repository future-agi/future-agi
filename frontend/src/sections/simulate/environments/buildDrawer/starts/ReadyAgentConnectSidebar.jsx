import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import { Box, Button, Stack, Typography } from "@mui/material";
import { useConnectAvailability } from "src/api/agents/agentConnect";
import GitHubConnectFlow from "src/sections/agent-playground/connect/GitHubConnectFlow";
import UploadConnectFlow from "src/sections/agent-playground/connect/UploadConnectFlow";
import PlatformConnectFlow from "src/sections/agent-playground/connect/PlatformConnectFlow";
import { AGENT_CONNECT_ITEMS } from "src/sections/agent-playground/connect/connectSources";
import {
  FOLDER_KIND,
  uploadTitleFor,
} from "src/sections/agent-playground/connect/uploadKind";
import SideDrawer from "../../components/SideDrawer";
import ConnectSection from "../ConnectSection";

export const READY_CONNECT_PARAM = "connectReady";

// Reuse the persisted connection forms from Agents, keeping this world's
// picker mounted underneath. The URL also brings GitHub OAuth back here.
export default function ReadyAgentConnectSidebar({
  worldId,
  modality,
  onConnected,
}) {
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const requestedSource = params.get(READY_CONNECT_PARAM);
  // Retain the form during the exit slide instead of flashing the source picker.
  const [lastSource, setLastSource] = useState(requestedSource);
  useEffect(() => {
    if (requestedSource) setLastSource(requestedSource);
  }, [requestedSource]);
  const source = requestedSource || lastSource;
  const [busy, setBusy] = useState(false);
  const [uploadKind, setUploadKind] = useState(FOLDER_KIND);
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
    onConnected(typeof saved === "string" ? saved : saved.id);
    changeSource(null);
  };
  const draftKey = `ready.connect.${worldId}.${source}`;
  const returnParams = new URLSearchParams(params);
  returnParams.delete("github");
  const common = { onConnected: connected, onBusyChange: setBusy };
  return (
    <SideDrawer
      overlay
      open={!!requestedSource}
      onClose={() => {
        if (!busy) changeSource(null);
      }}
      width={960}
    >
      <Stack sx={{ height: "100%", minHeight: 0 }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={2}
          sx={{
            px: 2.5,
            py: 2,
            pr: 6,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          {opened && (
            <Button disabled={busy} onClick={() => changeSource("new")}>
              Back
            </Button>
          )}
          <Typography sx={{ typography: "m2", fontWeight: 600 }}>
            {opened?.id === "upload"
              ? uploadTitleFor(uploadKind)
              : opened?.name || "Connect a new agent"}
          </Typography>
        </Stack>
        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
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
            <Box sx={{ p: 2.5 }}>
              <ConnectSection
                head={false}
                items={items}
                onPick={(item) => changeSource(item.id)}
                availabilityNote={
                  isPending
                    ? "Checking code connection availability…"
                    : isError
                      ? "Couldn't check code connection availability."
                      : !readingEnabled
                        ? "Code connections are disabled on this deployment. Set HARNESS_AGENT_READING_ENABLED=true (see INSTALLATION.md) to enable GitHub and folder uploads, or connect a Chat endpoint / Retell agent below."
                        : null
                }
                uploadSlot={({ item, onPick }) => (
                  <Button sx={{ m: 2 }} onClick={() => onPick(item)}>
                    Upload a folder
                  </Button>
                )}
              />
            </Box>
          )}
        </Box>
      </Stack>
    </SideDrawer>
  );
}
ReadyAgentConnectSidebar.propTypes = {
  worldId: PropTypes.string.isRequired,
  modality: PropTypes.oneOf(["voice", "text"]).isRequired,
  onConnected: PropTypes.func.isRequired,
};
