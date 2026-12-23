import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import IconButton from "@mui/material/IconButton";
import Link from "@mui/material/Link";
import MenuItem from "@mui/material/MenuItem";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import Tab from "@mui/material/Tab";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { enqueueSnackbar } from "notistack";

import { ClosableDialog } from "src/components/custom-dialog";

import { SegmentedTabs } from "src/components/tabs/tabs";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { replayBlockProps } from "src/utils/replay-block";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";
import { useProviderHealth } from "../providers/hooks/useGatewayConfig";
import { useManagedModelsStatus } from "../models/hooks/useManagedModels";
import { setupReadiness } from "../onboarding/setupReadiness";
import {
  API_KEY_ENV,
  configuredRouteCandidates,
  hasUnhealthyProvider,
  quickstartSnippets,
} from "../overview/quickstart";
import FaIcon from "../providers/ui/FaIcon";
import { GatewayIcon } from "../shell/gateway-icons";
import { GATEWAY_MONO } from "../utils/fonts";

import { permits } from "./keyRouteAccess";

// Keep desktop button sizes and give rotation controls a larger hit area on phones.
const ROTATION_TOUCH_TARGET_SX = {
  minWidth: { xs: 44, sm: 0 },
  minHeight: { xs: 44, sm: 0 },
};

// The select's styled chevron (no native OS arrow); MUI passes the className.
function SelectChevron({ className }) {
  return <GatewayIcon name="chevronDown" size={16} className={className} />;
}
SelectChevron.propTypes = { className: PropTypes.string };

async function copyText(text) {
  // navigator.clipboard is missing on plain-http hosts other than localhost.
  if (!navigator.clipboard?.writeText) throw new Error("Clipboard unavailable");
  await navigator.clipboard.writeText(text);
}

// A fixed run of dots standing in for a hidden key. It is not derived from
// the key, so it says nothing about its length or characters.
const MASKED_KEY = "\u2022".repeat(24);

// Eye / eye-with-slash for the show-key control, painted in the current colour.
function EyeIcon({ off = false }) {
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M21 12C18.6 16 15.6 18 12 18C8.4 18 5.4 16 3 12C5.4 8 8.4 6 12 6C15.6 6 18.6 8 21 12Z" />
      <circle cx="12" cy="12" r="2" />
      {off && <path d="M4 4L20 20" />}
    </svg>
  );
}
EyeIcon.propTypes = { off: PropTypes.bool };

// "display" is what is painted (a masked form while a secret is hidden);
// "value" is always what Copy puts on the clipboard. With onToggleVisible the
// row gets a Show key / Hide key button; "visible" says which state it is in.
export function Secret({
  label,
  value,
  copyLabel,
  largerCopyTarget = false,
  display,
  onToggleVisible,
  visible = true,
  hiddenLabel = "Key is hidden",
}) {
  const [copied, setCopied] = useState(false);
  const toggleable = typeof onToggleVisible === "function";
  const masked = toggleable && !visible;
  const shown = display ?? value;
  const handleCopy = async () => {
    try {
      await copyText(value);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      enqueueSnackbar("Copy did not work here: select the text and copy it.", {
        variant: "warning",
      });
    }
  };
  return (
    <Box>
      <Typography typography="s2" color="text.secondary" mb={0.5}>
        {label}
      </Typography>
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          px: 1.5,
          py: 1,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          bgcolor: "background.neutral",
        }}
      >
        <Typography
          component="code"
          typography="s2_1"
          {...replayBlockProps(AUTH_REPLAY_MASK_CLASS)}
          sx={{
            flex: 1,
            minWidth: 0,
            fontFamily: GATEWAY_MONO,
            overflowWrap: "anywhere",
            whiteSpace: "pre-wrap",
            userSelect: masked ? "none" : "all",
            color: "text.primary",
          }}
          {...(masked ? { role: "img", "aria-label": hiddenLabel } : {})}
        >
          {shown}
        </Typography>
        {toggleable && (
          <Tooltip title={visible ? "Hide key" : "Show key"}>
            <IconButton
              size="small"
              aria-label={visible ? "Hide key" : "Show key"}
              aria-pressed={visible}
              onClick={onToggleVisible}
              sx={[
                { width: 32, height: 32, borderRadius: "6px", flexShrink: 0 },
                largerCopyTarget && ROTATION_TOUCH_TARGET_SX,
              ]}
            >
              <EyeIcon off={visible} />
            </IconButton>
          </Tooltip>
        )}
        <Tooltip title={copied ? "Copied" : copyLabel}>
          <IconButton
            size="small"
            aria-label={copyLabel}
            onClick={handleCopy}
            sx={[
              { width: 32, height: 32, borderRadius: "6px", flexShrink: 0 },
              largerCopyTarget && ROTATION_TOUCH_TARGET_SX,
            ]}
          >
            <FaIcon name={copied ? "check" : "copy"} />
          </IconButton>
        </Tooltip>
      </Box>
    </Box>
  );
}

Secret.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  copyLabel: PropTypes.string.isRequired,
  largerCopyTarget: PropTypes.bool,
  display: PropTypes.string,
  onToggleVisible: PropTypes.func,
  visible: PropTypes.bool,
  hiddenLabel: PropTypes.string,
};

// A person's name for a route: the model with its provider, never the
// "provider/model" id (which stays in the snippet, where it is the thing to run).
function routeName(route, providers) {
  const provider = providers.find(
    (item) => String(item?.id || item?.name || "") === route.provider,
  );
  const label = provider?.display_name || provider?.name || route.provider;
  if (!route.model) return label || route.id;
  return label && label !== route.model
    ? `${route.model} (${label})`
    : route.model;
}

const shellQuote = (value) => `'${value.replace(/'/g, "'\\''")}'`;

function usableRequestUrl(value) {
  try {
    const url = new URL(value);
    return (
      ["https:", "http:"].includes(url.protocol) &&
      !url.username &&
      !url.password &&
      !url.search &&
      !url.hash
    );
  } catch {
    return false;
  }
}

// Mounted only while the fresh key is on screen. Provider reads cannot create
// a key or send inference; failed reads never reuse cached route candidates.
function FirstRequest({ reveal, gatewayId, baseUrl, onNavigate, keyVisible }) {
  const query = useProviderHealth(gatewayId);
  const [selectedId, setSelectedId] = useState(null);
  const [language, setLanguage] = useState("curl");
  const panelId = useId();
  const source = query.data?.providers;
  const providers = Array.isArray(source)
    ? source
    : source && typeof source === "object"
      ? Object.entries(source).map(([name, provider]) => ({
          ...provider,
          name,
        }))
      : [];
  const failed = query.isError || Boolean(query.error);
  const routes =
    failed || query.isLoading ? [] : configuredRouteCandidates(providers);
  const candidates = routes.filter(
    (route) =>
      permits(reveal.allowedModels, route.id) &&
      permits(reveal.allowedProviders, route.provider) &&
      permits(reveal.requestedModels ?? [], route.id) &&
      permits(reveal.requestedProviders ?? [], route.provider),
  );
  // With no own-provider route at all, the next step depends on whether
  // Future AGI credits are ready; read that only when it is shown.
  const noOwnRoutes = !failed && !query.isLoading && !routes.length;
  const managedStatus = useManagedModelsStatus({ enabled: noOwnRoutes });
  const creditsReady =
    noOwnRoutes &&
    !managedStatus.isError &&
    !managedStatus.error &&
    setupReadiness({ managedStatus: managedStatus.data }).managed === "ready";
  const selected =
    selectedId === null
      ? candidates.find((route) => route.health === "healthy")
      : candidates.find((route) => route.id === selectedId);
  const snippets =
    selected && reveal.secret ? quickstartSnippets(baseUrl, selected.id) : [];
  const snippet = snippets.find((entry) => entry.key === language);
  const exportFor = (secretText) =>
    snippet ? `export ${API_KEY_ENV}=${secretText}` : "";
  const exportCommand = exportFor(shellQuote(reveal.secret));
  // What is painted: the same command with the placeholder while the key is
  // hidden. Copy always takes the real command above.
  const shownExport = keyVisible ? exportCommand : exportFor(MASKED_KEY);
  // SDK source reads the environment; the secret stays in reveal-local shell
  // setup, never interpolated into Python/TypeScript or persisted elsewhere.
  const setupWith = (exportLine) =>
    snippet && language !== "curl"
      ? `${language === "python" ? "python -m pip install openai" : "npm install openai"}\n${exportLine}`
      : "";
  const codeWith = (exportLine) =>
    snippet
      ? language === "curl"
        ? `${exportLine}\n\n${snippet.code}`
        : snippet.code
      : "";
  const setup = setupWith(exportCommand);
  const code = codeWith(exportCommand);

  if (query.isLoading) {
    return (
      <Skeleton
        variant="rounded"
        height={120}
        role="status"
        aria-label="Loading configured models…"
      />
    );
  }
  if (failed) {
    return (
      <Alert
        severity="warning"
        action={
          <Button
            variant="outlined"
            color="inherit"
            onClick={() => query.refetch()}
            disabled={query.isFetching}
          >
            Try again
          </Button>
        }
      >
        Configured models could not be loaded. Your new key is still shown
        above.
      </Alert>
    );
  }
  if (!candidates.length) {
    return (
      <Stack spacing={1}>
        <Typography typography="s2" color="text.secondary">
          {routes.length
            ? "No configured route matches this key's access lists. Discover an allowed model before sending a request."
            : hasUnhealthyProvider(providers)
              ? "Most recent requests to your own providers failed, so no model is suggested here. Check them on Providers."
              : creditsReady
                ? "Your organization has no own-provider models ready yet. Pick a credit-eligible model on Models, or add a provider."
                : "Your organization has no own-provider models ready yet. Add and apply a provider, or discover models before sending a request."}
        </Typography>
        <Link
          color="text.link"
          component={RouterLink}
          href={paths.dashboard.gateway.models}
          onClick={onNavigate}
          underline="always"
          typography="s1"
          sx={{ alignSelf: "flex-start" }}
        >
          Discover models
        </Link>
      </Stack>
    );
  }
  return (
    <Stack spacing={1.5}>
      <TextField
        select
        label="Model for first request"
        size="small"
        fullWidth
        SelectProps={{
          displayEmpty: true,
          IconComponent: SelectChevron,
        }}
        InputLabelProps={{ shrink: true }}
        value={selected?.id || ""}
        onChange={(event) => setSelectedId(event.target.value)}
      >
        <MenuItem value="">Choose a configured model</MenuItem>
        {candidates.map((route) => (
          <MenuItem key={route.id} value={route.id}>
            {routeName(route, providers)}
          </MenuItem>
        ))}
      </TextField>
      {selected && (
        <Typography typography="s2" color="text.secondary">
          {selected.readinessLabel}.{" "}
          {selected.compatibility === "unverified"
            ? "Chat-shaped example; model compatibility is unverified."
            : "Model metadata reports chat support."}
        </Typography>
      )}
      {snippet && (
        <>
          <SegmentedTabs
            value={language}
            onChange={(_, next) => setLanguage(next)}
            aria-label="Language"
          >
            {snippets.map((entry) => (
              <Tab
                key={entry.key}
                value={entry.key}
                label={entry.label}
                id={`${panelId}-${entry.key}`}
                aria-controls={panelId}
              />
            ))}
          </SegmentedTabs>
          <Stack
            key={`${language}-${selected.id}`}
            spacing={1.5}
            role="tabpanel"
            id={panelId}
            aria-labelledby={`${panelId}-${language}`}
            tabIndex={0}
          >
            {setup && (
              <>
                <Typography typography="s2" color="text.secondary">
                  Run setup in a POSIX shell (macOS/Linux). Keep that terminal
                  open for the request.
                  {language === "typescript" &&
                    " Node.js 22.18+ is required to run this TypeScript example directly."}
                </Typography>
                <Secret
                  label="Install and set your key"
                  value={setup}
                  display={setupWith(shownExport)}
                  copyLabel="Copy setup commands"
                />
              </>
            )}
            <Secret
              label={`First request (${snippet.label})`}
              value={code}
              display={codeWith(shownExport)}
              copyLabel={`Copy ${snippet.label} request`}
            />
            {setup && (
              <Typography typography="s2" color="text.secondary">
                {language === "python"
                  ? "Save as first-request.py, then run python first-request.py in the same terminal."
                  : "Save as first-request.mts, then run node first-request.mts in the same terminal."}
              </Typography>
            )}
          </Stack>
          <Typography typography="s2" color="text.secondary">
            {setup ? "The setup" : "This command"} contains your secret and may
            stay in your shell history. Copying sends nothing; running the
            request may incur provider charges.
          </Typography>
        </>
      )}
    </Stack>
  );
}

FirstRequest.propTypes = {
  reveal: PropTypes.object.isRequired,
  gatewayId: PropTypes.string.isRequired,
  baseUrl: PropTypes.string.isRequired,
  onNavigate: PropTypes.func.isRequired,
  keyVisible: PropTypes.bool,
};

// Every note goes in ONE compact callout: what needs checking (the warnings)
// first, as its own line, then what has happened as one short paragraph in
// the meta size, and the callout takes the strongest tone among them. On a
// phone the icon gives its column to the text, so the callout stays short.
const NOTE_RANK = { warning: 0, info: 1, success: 2 };

function RevealNotes({ notes }) {
  const seen = new Set();
  const lines = notes
    .filter((note) => note?.text && !seen.has(note.text) && seen.add(note.text))
    .map((note, index) => ({ ...note, index }))
    .sort(
      (a, b) =>
        (NOTE_RANK[a.severity] ?? 1) - (NOTE_RANK[b.severity] ?? 1) ||
        a.index - b.index,
    );
  if (!lines.length) return null;
  const [lead, ...rest] = lines;
  return (
    <Alert
      severity={lead.severity}
      sx={{
        py: 0.5,
        px: { xs: 1.5, sm: 2 },
        "& .MuiAlert-icon": { display: { xs: "none", sm: "flex" } },
      }}
    >
      <Typography component="p" typography="s1" fontWeight={500}>
        {lead.text}
      </Typography>
      {rest.length > 0 && (
        <Typography component="p" typography="s2" sx={{ mt: 0.5 }}>
          {rest.map((note, index) => (
            <React.Fragment key={note.text}>
              {index > 0 && " "}
              <span>{note.text}</span>
            </React.Fragment>
          ))}
        </Typography>
      )}
    </Alert>
  );
}

RevealNotes.propTypes = {
  notes: PropTypes.arrayOf(
    PropTypes.shape({
      severity: PropTypes.oneOf(["info", "warning", "success"]),
      text: PropTypes.string,
    }),
  ).isRequired,
};

// Escape and backdrop clicks never discard the show-once secret. Done and
// explicit next-step navigation let the parent clear it immediately.
export default function OneTimeKeyReveal({
  reveal,
  baseUrl,
  requestBaseUrl,
  requestBaseUrlNote,
  gatewayId,
  onDone,
  onNavigate = onDone,
  onExited,
}) {
  const open = Boolean(reveal);
  // One shown/hidden state for the dialog; each new key starts hidden.
  const [shownFor, setShownFor] = useState(null);
  const keyVisible = Boolean(reveal) && shownFor === reveal.secret;
  const canBuildRequest = gatewayId && usableRequestUrl(requestBaseUrl);
  const gatewayKeyId = reveal?.gatewayKeyId;
  const rotationStatus = reveal?.rotationStatus;
  const logsHref =
    typeof gatewayKeyId === "string" && gatewayKeyId
      ? `${paths.dashboard.gateway.logs}?api_key_id=${encodeURIComponent(gatewayKeyId)}`
      : paths.dashboard.gateway.logs;
  return (
    <ClosableDialog
      open={open}
      disableEscapeKeyDown
      TransitionProps={{ onExited }}
      maxWidth="sm"
      fullWidth
    >
      <DialogTitle>Copy your new key</DialogTitle>
      {reveal && (
        <DialogContent>
          <Stack spacing={2} mt={0.5}>
            <Typography typography="s1" color="text.secondary">
              This is the only time the secret for{" "}
              <strong>{reveal.name}</strong> is shown. Store it somewhere safe:
              it will not be shown again.
            </Typography>
            <Secret
              label="API key"
              value={reveal.secret}
              display={keyVisible ? reveal.secret : MASKED_KEY}
              visible={keyVisible}
              onToggleVisible={() =>
                setShownFor(keyVisible ? null : reveal.secret)
              }
              copyLabel="Copy key"
              largerCopyTarget={Boolean(rotationStatus)}
            />
            {baseUrl && (
              <Secret
                label="Base URL (OpenAI-compatible)"
                value={baseUrl}
                copyLabel="Copy base URL"
              />
            )}
            {rotationStatus?.severity === "success" && (
              <Typography typography="s1" color="text.secondary">
                <span>{rotationStatus.text}</span>
                {rotationStatus.detail && <> {rotationStatus.detail}</>}
              </Typography>
            )}
            <RevealNotes
              notes={[
                ...(rotationStatus?.severity === "warning"
                  ? [rotationStatus]
                  : []),
                ...(reveal.notes || []),
                ...(requestBaseUrlNote
                  ? [{ severity: "info", text: requestBaseUrlNote }]
                  : []),
              ]}
            />
            {canBuildRequest && reveal.secret ? (
              <FirstRequest
                reveal={reveal}
                gatewayId={gatewayId}
                baseUrl={requestBaseUrl}
                onNavigate={onNavigate}
                keyVisible={keyVisible}
              />
            ) : (
              <Typography typography="s2" color="text.secondary">
                A copy-ready request needs a confirmed gateway URL and an
                allowed model; see request setup.
              </Typography>
            )}
            <Typography typography="s2" color="text.secondary">
              Copy your key before leaving. Opening setup, models or logs
              forgets the secret here.
            </Typography>
            <Stack direction="row" spacing={2} useFlexGap flexWrap="wrap">
              <Link
                color="text.link"
                component={RouterLink}
                href={paths.dashboard.gateway.overview}
                onClick={onNavigate}
                underline="always"
                typography="s1"
              >
                Open request setup
              </Link>
              <Link
                color="text.link"
                component={RouterLink}
                href={logsHref}
                onClick={onNavigate}
                underline="always"
                typography="s1"
              >
                {gatewayKeyId ? "View logs for this key" : "View logs"}
              </Link>
            </Stack>
          </Stack>
        </DialogContent>
      )}
      <DialogActions>
        <Button
          variant="contained"
          color="primary"
          onClick={onDone}
          sx={rotationStatus ? ROTATION_TOUCH_TARGET_SX : undefined}
        >
          Done
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

OneTimeKeyReveal.propTypes = {
  reveal: PropTypes.shape({
    name: PropTypes.string.isRequired,
    secret: PropTypes.string.isRequired,
    id: PropTypes.string,
    gatewayKeyId: PropTypes.string,
    allowedModels: PropTypes.arrayOf(PropTypes.string),
    allowedProviders: PropTypes.arrayOf(PropTypes.string),
    requestedModels: PropTypes.arrayOf(PropTypes.string),
    requestedProviders: PropTypes.arrayOf(PropTypes.string),
    rotationStatus: PropTypes.shape({
      severity: PropTypes.oneOf(["warning", "success"]).isRequired,
      text: PropTypes.string.isRequired,
      detail: PropTypes.string,
    }),
    notes: PropTypes.arrayOf(
      PropTypes.shape({
        severity: PropTypes.oneOf(["info", "warning", "success"]).isRequired,
        text: PropTypes.string.isRequired,
      }),
    ),
  }),
  baseUrl: PropTypes.string,
  requestBaseUrl: PropTypes.string,
  // Said under the Base URL row when it and the request use the placeholder.
  requestBaseUrlNote: PropTypes.string,
  gatewayId: PropTypes.string,
  onDone: PropTypes.func.isRequired,
  onNavigate: PropTypes.func,
  onExited: PropTypes.func,
};
