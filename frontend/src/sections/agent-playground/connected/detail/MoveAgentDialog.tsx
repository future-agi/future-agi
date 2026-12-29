import { useEffect, useState } from "react";
import { useSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { useChangeVersion } from "src/api/agents/agentDetail";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import PlatformLogo from "src/sections/simulate/environments/components/PlatformLogo";
import { PLATFORM_LOGOS } from "src/sections/simulate/environments/components/platformLogos";
import { LabeledField, Pill } from "./bits";
import { MONO } from "./format";
import {
  ConnectionAgent,
  ConnectionVersion,
  LIVE_MOVE_PLATFORMS_BY_CHANNEL,
  MovePlatformOption,
  agentChannel,
  currentHostedMaskedKey,
  currentHostedTargetId,
  moveSecretValues,
  normalizePlatformId,
  providerDisplayName,
} from "./agentConnections";

export interface MoveAgentDialogProps {
  open: boolean;
  onClose: () => void;
  agent: ConnectionAgent;
  version?: ConnectionVersion | null;
}

function PlatformChip({
  option,
  selected,
  isCurrent,
  onSelect,
}: {
  option: MovePlatformOption;
  selected: boolean;
  isCurrent: boolean;
  onSelect: () => void;
}) {
  const logo = PLATFORM_LOGOS[option.logoId];
  return (
    <Box
      component="button"
      type="button"
      aria-pressed={selected}
      data-testid={`move-platform-${option.id}`}
      onClick={onSelect}
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 0.75,
        px: 1.25,
        py: 0.75,
        borderRadius: "6px",
        border: "1px solid",
        borderColor: selected ? "primary.main" : "divider",
        bgcolor: selected ? "action.selected" : "background.paper",
        color: "text.primary",
        cursor: "pointer",
        "&:hover": { bgcolor: "action.hover" },
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "primary.main",
          outlineOffset: 1,
        },
      }}
    >
      {logo ? (
        <PlatformLogo id={option.logoId} name={option.name} />
      ) : (
        <Iconify icon={option.icon} width={14} />
      )}
      {logo?.type === "wordmark" ? null : (
        <Typography component="span" sx={{ typography: "s2", fontWeight: 500 }}>
          {option.name}
        </Typography>
      )}
      {isCurrent && <Pill>now</Pill>}
    </Box>
  );
}

/**
 * Move a hosted platform agent to a new assistant ID on the same platform, or
 * to another live platform of its own channel. Saves a new version through
 * POST /versions/change/ (kind="move") while preserving agent ID, history and
 * runs.
 */
export default function MoveAgentDialog({
  open,
  onClose,
  agent,
  version,
}: MoveAgentDialogProps) {
  const { enqueueSnackbar } = useSnackbar();
  const change = useChangeVersion(agent.id);
  const channel = agentChannel(agent);
  const platforms = LIVE_MOVE_PLATFORMS_BY_CHANNEL[channel];
  const fromPlatformId = normalizePlatformId(agent.provider, agent.source);
  const fromLabel = providerDisplayName(agent.provider || agent.source);
  const fromId = currentHostedTargetId(agent, version);
  const hasStoredKey = Boolean(currentHostedMaskedKey(agent, version));

  const initialPlatformId = platforms.some((p) => p.id === fromPlatformId)
    ? fromPlatformId
    : platforms[0]?.id ?? "";

  const [platformId, setPlatformId] = useState(initialPlatformId);
  const [targetId, setTargetId] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [apiSecret, setApiSecret] = useState("");
  const [livekitUrl, setLivekitUrl] = useState("");
  const [submitError, setSubmitError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setPlatformId(initialPlatformId);
    setTargetId("");
    setApiKey("");
    setApiSecret("");
    setLivekitUrl(agent.livekitUrl || version?.config?.livekit_url || "");
    setSubmitError(null);
  }, [open, initialPlatformId, agent.livekitUrl, version?.config?.livekit_url]);

  const platform = platforms.find((p) => p.id === platformId) ?? platforms[0];
  const samePlatform = platform ? platform.id === fromPlatformId : false;
  const trimmedId = targetId.trim();
  const sameId =
    samePlatform &&
    Boolean(fromId) &&
    trimmedId.toLowerCase() === fromId.toLowerCase();

  // Cross-platform moves always require credentials for the new platform.
  // Same-platform moves on an agent with a stored key also require re-entering
  // the key so a stored credential is never silently redirected to another ID.
  const credentialsRequired = !samePlatform || hasStoredKey;
  const hasCredentials = platform?.isLiveKit
    ? Boolean(
        apiKey.trim() &&
          apiSecret.trim() &&
          (samePlatform || livekitUrl.trim()),
      )
    : Boolean(apiKey.trim());

  const ready =
    Boolean(platform) &&
    Boolean(trimmedId) &&
    !sameId &&
    (!credentialsRequired || hasCredentials);

  const handleSubmit = () => {
    if (!platform || !ready || change.isPending) return;
    setSubmitError(null);
    const secretValues = moveSecretValues(platform, {
      apiKey,
      apiSecret,
      livekitUrl,
    });
    change.mutate(
      {
        kind: "move",
        provider: platform.apiProvider,
        assistant_id: trimmedId,
        ...(secretValues ? { secret_values: secretValues } : {}),
      },
      {
        onSuccess: (data: { version?: { status?: string } }) => {
          if (data?.version?.status === "draft") {
            enqueueSnackbar(
              `The new key is being checked. ${agent.name} moves to ${
                samePlatform ? "its new ID" : platform.name
              } once the key passes.`,
              { variant: "info" },
            );
            onClose();
            return;
          }
          enqueueSnackbar(
            samePlatform
              ? `${agent.name} now points at its new ID — same agent and history. Sync to read it as the next version.`
              : `${agent.name} moved to ${platform.name} — same agent and history. Sync to read it as the next version.`,
            { variant: "success" },
          );
          onClose();
        },
        onError: (err) => {
          setSubmitError(
            errorMessage(err) || "Couldn't move this agent. Try again.",
          );
        },
      },
    );
  };

  if (!platform) return null;

  const keyHelper = !samePlatform
    ? `Required for ${platform.name}. Stored encrypted and never shown in full.`
    : hasStoredKey
      ? `Re-enter the ${platform.name} API key to confirm moving to a new ID. Stored encrypted and never shown in full.`
      : "Optional — add an API key now, or leave it blank.";

  return (
    <ClosableDialog
      open={open}
      onClose={change.isPending ? undefined : onClose}
      PaperProps={{
        sx: {
          borderRadius: "8px",
          maxWidth: 560,
          width: "100%",
          bgcolor: "background.paper",
          backgroundImage: "none",
          border: "1px solid",
          borderColor: "divider",
        },
      }}
    >
      <Box sx={{ px: 3, pt: 2.5, pb: 2 }}>
        <Typography sx={{ typography: "m3", fontWeight: 600 }}>
          Move to another platform or ID
        </Typography>
        <Typography sx={{ typography: "s2", color: "text.secondary", mt: 0.5 }}>
          {`For when ${agent.name} moves off ${fromLabel} or gets a new ID. Versions and runs carry on.`}
        </Typography>

        <Stack spacing={2} sx={{ mt: 2 }}>
          <Box>
            <Typography sx={{ typography: "s1", fontWeight: 500, mb: 0.75 }}>
              {channel === "voice" ? "Voice platform" : "Chat platform"}
            </Typography>
            <Stack direction="row" flexWrap="wrap" useFlexGap gap={1}>
              {platforms.map((option) => (
                <PlatformChip
                  key={option.id}
                  option={option}
                  selected={option.id === platform.id}
                  isCurrent={option.id === fromPlatformId}
                  onSelect={() => {
                    if (option.id === platformId) return;
                    setPlatformId(option.id);
                    setTargetId("");
                    setApiKey("");
                    setApiSecret("");
                    setLivekitUrl(
                      option.id === fromPlatformId
                        ? agent.livekitUrl || version?.config?.livekit_url || ""
                        : "",
                    );
                    setSubmitError(null);
                  }}
                />
              ))}
            </Stack>
          </Box>

          <LabeledField
            id="move-agent-target-id"
            label={platform.idLabel}
            required
            error={sameId ? "That's already this agent's ID." : undefined}
            helper={
              fromId
                ? `Current ID: ${fromId}`
                : "Enter the assistant or agent ID on the selected platform."
            }
          >
            <TextField
              id="move-agent-target-id"
              size="small"
              fullWidth
              placeholder={platform.idPlaceholder}
              value={targetId}
              onChange={(e) => {
                setTargetId(e.target.value);
                setSubmitError(null);
              }}
              error={sameId}
              disabled={change.isPending}
              inputProps={{
                "data-testid": "move-target-id-input",
                style: { fontFamily: MONO },
              }}
            />
          </LabeledField>

          {platform.isLiveKit && (
            <LabeledField
              id="move-agent-livekit-url"
              label="LiveKit URL"
              required={!samePlatform}
              helper="WebSocket URL of the LiveKit server (wss://…)."
            >
              <TextField
                id="move-agent-livekit-url"
                size="small"
                fullWidth
                placeholder="wss://your-project.livekit.cloud"
                value={livekitUrl}
                onChange={(e) => {
                  setLivekitUrl(e.target.value);
                  setSubmitError(null);
                }}
                disabled={change.isPending}
                inputProps={{
                  "data-testid": "move-livekit-url-input",
                  style: { fontFamily: MONO },
                }}
              />
            </LabeledField>
          )}

          <LabeledField
            id="move-agent-api-key"
            label={platform.keyLabel}
            required={credentialsRequired}
            helper={keyHelper}
          >
            <TextField
              id="move-agent-api-key"
              size="small"
              fullWidth
              type="password"
              autoComplete="new-password"
              placeholder={
                credentialsRequired
                  ? `Enter ${platform.keyLabel}`
                  : "Optional API key"
              }
              value={apiKey}
              onChange={(e) => {
                setApiKey(e.target.value);
                setSubmitError(null);
              }}
              disabled={change.isPending}
              inputProps={{ "data-testid": "move-api-key-input" }}
            />
          </LabeledField>

          {platform.isLiveKit && (
            <LabeledField
              id="move-agent-api-secret"
              label="LiveKit API secret"
              required={credentialsRequired}
            >
              <TextField
                id="move-agent-api-secret"
                size="small"
                fullWidth
                type="password"
                autoComplete="new-password"
                placeholder="Enter LiveKit API secret"
                value={apiSecret}
                onChange={(e) => {
                  setApiSecret(e.target.value);
                  setSubmitError(null);
                }}
                disabled={change.isPending}
                inputProps={{ "data-testid": "move-api-secret-input" }}
              />
            </LabeledField>
          )}

          {submitError && <Alert severity="error">{submitError}</Alert>}
        </Stack>
      </Box>

      <Stack
        direction="row"
        justifyContent="flex-end"
        spacing={1}
        sx={{
          px: 3,
          py: 1.5,
          borderTop: "1px solid",
          borderColor: "divider",
        }}
      >
        <Button
          size="small"
          color="inherit"
          disabled={change.isPending}
          onClick={onClose}
        >
          Cancel
        </Button>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!ready || change.isPending}
          onClick={handleSubmit}
          data-testid="move-agent-submit"
        >
          {samePlatform ? "Use the new ID" : `Move to ${platform.name}`}
        </Button>
      </Stack>
    </ClosableDialog>
  );
}
