import { useCallback, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Helmet } from "react-helmet-async";
import { Link as RouterLink, useSearchParams } from "react-router-dom";
import { Alert, Box, Button, Link, TextField, Typography } from "@mui/material";

import { LoadingScreen } from "src/components/loading-screen";
import PageHeader from "src/components/page-header";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { paths } from "src/routes/paths";
import { useCanManageDeployments } from "src/sections/omega/code/manageRole";
import { useDeploymentsApi } from "src/sections/omega/deployments/api/DeploymentsApiContext";
import SessionGate from "src/sections/omega/deployments/components/SessionGate";
import {
  DangerButton,
  FeedbackBanners,
  SettingsCard,
} from "src/sections/omega/deployments/detail/settings/SettingsPrimitives";
import { isReauthNeeded } from "src/sections/omega/shared/omegaStates";
import OmegaNotEnabledPage from "src/sections/omega/shell/OmegaNotEnabledPage";
import ProductGate from "src/sections/omega/shell/ProductGate";
import { OMEGA_PRODUCT } from "src/sections/omega/shell/rollout";
import { useOmegaConsole } from "src/sections/omega/shell/useOmegaConsole";
import { replayBlockProps } from "src/utils/replay-block";
import { safeInAppPath } from "src/utils/safeInAppPath";

import {
  NOT_A_BOT_TOKEN,
  SLACK_SCOPES,
  isBotToken,
  mayBeChanged,
  slackProblem,
  slackWarning,
} from "./slackForDeployments";

const TITLE = "Slack for deployment messages";

function Frame({ children }) {
  const [params] = useSearchParams();
  const back = safeInAppPath(params.get("return_to"));
  return (
    <Box
      data-testid="slack-for-deployments"
      sx={{ maxWidth: 760, minWidth: 0 }}
    >
      <Helmet>
        <title>{TITLE}</title>
      </Helmet>
      <Link
        component={RouterLink}
        to={back ?? paths.dashboard.settings.integrations}
        typography="s2"
        color="text.secondary"
        sx={{ display: "inline-block", mb: 1 }}
      >
        {back ? "Back to the deployment" : "Back to Integrations"}
      </Link>
      <PageHeader
        title={TITLE}
        description="Messages in Slack when a deployment goes live, fails or is rolled back."
        sx={{ mb: 2 }}
      />
      {children}
    </Box>
  );
}

Frame.propTypes = { children: PropTypes.node };

/** Which channels a rule can send to, once a workspace is connected. */
function Channels({ status }) {
  const api = useDeploymentsApi();
  // Undefined while they are being read; null when they could not be read.
  const [channels, setChannels] = useState(undefined);
  const [looks, setLooks] = useState(0);

  useEffect(() => {
    let ended = false;
    setChannels(undefined);
    api
      .listNoticeSlackChannels()
      .catch(() => null)
      .then((rows) => {
        if (!ended) setChannels(rows);
      });
    return () => {
      ended = true;
    };
  }, [api, status, looks]);

  let words = "Reading the channels…";
  if (channels === null) words = "Slack did not send its list of channels.";
  else if (channels?.length === 0)
    words =
      "The app is in no channel yet. In Slack, open the channel and type /invite and the name of your app.";
  else if (channels)
    words = `The app is in ${channels.map(({ name }) => `#${name}`).join(", ")}. Choose one of them in the settings of a deployment, under Automation & Hooks.`;
  return (
    <Box>
      <Typography
        typography="s2"
        color="text.secondary"
        role="status"
        sx={{ overflowWrap: "anywhere" }}
        data-testid="slack-channels"
      >
        {words}
      </Typography>
      <Button
        size="small"
        color="inherit"
        disabled={channels === undefined}
        onClick={() => setLooks((n) => n + 1)}
        sx={{ mt: 0.5, ml: -0.5 }}
      >
        Look for channels again
      </Button>
    </Box>
  );
}

Channels.propTypes = { status: PropTypes.object.isRequired };

function SlackBody() {
  const api = useDeploymentsApi();
  const canManage = useCanManageDeployments();
  const { currentWorkspaceDisplayName, currentWorkspaceName } = useWorkspace();
  const [status, setStatus] = useState(null);
  const [readError, setReadError] = useState("");
  // Only while it is typed: it is taken out of the page before it is sent.
  const [token, setToken] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const state = useRef(null);
  // A reading that began before a change says nothing about it.
  const reading = useRef(0);

  const read = useCallback(async () => {
    reading.current += 1;
    const mine = reading.current;
    setReadError("");
    try {
      const next = await api.getNoticeSlack();
      if (mine === reading.current) setStatus(next);
    } catch (err) {
      if (mine !== reading.current) return;
      setStatus(null);
      setReadError(slackProblem(err));
    }
  }, [api]);

  useEffect(() => {
    read();
    return () => {
      reading.current += 1;
    };
  }, [read]);

  const change = async (send, done, onceConfirmed = "") => {
    reading.current += 1;
    setPending(true);
    setError("");
    setNotice("");
    try {
      setStatus(await send());
      setNotice(done);
    } catch (err) {
      if (mayBeChanged(err)) {
        setError(
          `${slackProblem(err)} The change may be made all the same: look at what is connected now before you try again.`,
        );
        await read();
      } else
        setError(
          isReauthNeeded(err) && onceConfirmed
            ? `${slackProblem(err)} ${onceConfirmed}`
            : slackProblem(err),
        );
    } finally {
      setPending(false);
    }
  };

  const handleSave = (event) => {
    event.preventDefault();
    if (pending) return;
    const botToken = token.trim();
    setToken("");
    if (!isBotToken(botToken)) {
      setNotice("");
      setError(NOT_A_BOT_TOKEN);
      return;
    }
    change(
      () => api.connectNoticeSlack({ botToken }),
      "Slack is connected. The token was sent once and is not shown again.",
      "Paste the token again: it was not kept on this page.",
    );
  };

  const handleRemove = async () => {
    await change(
      () => api.disconnectNoticeSlack(),
      "The Slack connection was removed.",
    );
    // The button that was pressed is gone.
    state.current?.focus();
  };

  const workspace = currentWorkspaceDisplayName || currentWorkspaceName;
  const team = status?.teamName || "a Slack workspace";
  const warning = slackWarning(status);

  if (readError)
    return (
      <FeedbackBanners
        error={readError}
        onRefresh={read}
        testIdPrefix="slack-read"
      />
    );
  if (!status)
    return (
      <Typography typography="s2" color="text.secondary" role="status">
        Loading…
      </Typography>
    );
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
      <SettingsCard
        title="Connection"
        description={
          workspace
            ? `For all deployments of the workspace ${workspace}. Other Slack connections of Future AGI are not touched.`
            : "For all deployments of this workspace. Other Slack connections of Future AGI are not touched."
        }
        testId="slack-connection"
        action={
          canManage && status.connected ? (
            <DangerButton
              title={`Remove ${team}?`}
              description="No message about a deployment goes to Slack any more. Rules that send there stay, and work again when a workspace that has their channels is connected. The stored token is deleted."
              disabled={pending}
              onConfirm={handleRemove}
              testId="slack-remove"
            >
              Remove
            </DangerButton>
          ) : null
        }
      >
        <Typography
          ref={state}
          tabIndex={-1}
          typography="s2"
          color="text.primary"
          sx={{ overflowWrap: "anywhere" }}
          data-testid="slack-state"
        >
          {status.connected
            ? `Connected to ${team}.`
            : "No Slack workspace is connected."}
        </Typography>
        {warning ? (
          <Alert severity="warning" variant="outlined">
            {warning}
          </Alert>
        ) : null}
        {canManage && status.connected && !status.needsToken ? (
          <Channels status={status} />
        ) : null}
        {canManage ? null : (
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="slack-whom-to-ask"
          >
            Owners and admins of the organization connect and remove the Slack
            workspace. Ask one of them.
          </Typography>
        )}
      </SettingsCard>
      {canManage ? (
        <SettingsCard
          title={status.connected ? "Use another token" : "Connect Slack"}
          description={
            status.connected
              ? "A new token takes the place of the stored one, also from another Slack workspace."
              : "You make a small Slack app of your own and paste its token here."
          }
          testId="slack-connect"
        >
          <Box
            component="ol"
            sx={{ m: 0, pl: 2.5, typography: "s2", color: "text.secondary" }}
          >
            <li>
              Open{" "}
              <Link
                href="https://api.slack.com/apps"
                target="_blank"
                rel="noopener noreferrer"
              >
                Your Apps on Slack (new tab)
              </Link>
              , press Create New App and choose your Slack workspace.
            </li>
            <li>
              Under OAuth &amp; Permissions, add these Bot Token Scopes and no
              others: {SLACK_SCOPES.join(", ")}.
            </li>
            <li>
              Install the app in your workspace and copy its Bot User OAuth
              Token.
            </li>
            <li>
              Paste it here, then invite the app to each channel it writes to.
            </li>
          </Box>
          <Box
            component="form"
            onSubmit={handleSave}
            sx={{
              display: "flex",
              flexWrap: "wrap",
              gap: 1,
              alignItems: "center",
            }}
          >
            <TextField
              {...replayBlockProps()}
              size="small"
              type="password"
              label="Bot token"
              placeholder="xoxb-…"
              value={token}
              onChange={(event) => setToken(event.target.value)}
              disabled={pending}
              helperText="Sent once, kept encrypted and never shown again."
              autoComplete="off"
              inputProps={{
                "data-testid": "slack-token",
                autoComplete: "new-password",
                spellCheck: false,
                "data-1p-ignore": "true",
                "data-lpignore": "true",
                maxLength: 512,
              }}
              sx={{ flex: "1 1 260px", minWidth: 0, maxWidth: 480 }}
            />
            <Button
              type="submit"
              size="small"
              variant="contained"
              disabled={pending || !token.trim()}
              data-testid="slack-save"
            >
              {pending
                ? "Working…"
                : status.connected
                  ? "Save new token"
                  : "Connect Slack"}
            </Button>
          </Box>
        </SettingsCard>
      ) : null}
      <FeedbackBanners error={error} notice={notice} testIdPrefix="slack" />
    </Box>
  );
}

/** Settings > Integrations > Slack for deployment messages. */
export default function SlackForDeploymentsPage() {
  const { enabled, pending } = useOmegaConsole();
  const { currentWorkspaceId } = useWorkspace();
  if (pending && !enabled) return <LoadingScreen sx={undefined} />;
  if (!enabled)
    return <OmegaNotEnabledPage product={OMEGA_PRODUCT.DEPLOYMENTS} />;
  return (
    <ProductGate product={OMEGA_PRODUCT.DEPLOYMENTS}>
      <Frame>
        <SessionGate>
          {/* Another workspace has a connection of its own. */}
          <SlackBody key={currentWorkspaceId} />
        </SessionGate>
      </Frame>
    </ProductGate>
  );
}
