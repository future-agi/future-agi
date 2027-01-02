import { useCallback, useEffect, useRef, useState } from "react";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { Alert, Box, Button, Typography, useTheme } from "@mui/material";
import ErrorState from "src/components/error-state";
import PageHeader from "src/components/page-header";
import Section from "src/components/section";
import Iconify from "src/components/iconify";
import { LoadingScreen } from "src/components/loading-screen";
import {
  integrationKeys,
  useIntegrationConnections,
  useCancelGitHubInstallRequest,
  useCompleteGitHubInstall,
  useGitHubConnection,
  useGitHubInstallRequest,
  useStartGitHubInstall,
  useStartSlackInstall,
} from "src/api/integrations";
import IntegrationCard from "./IntegrationCard";
import StatusBadge from "./StatusBadge";
import PlatformLogo from "./PlatformLogo";
import AddIntegrationWizard from "./AddIntegrationWizard";
import { GITHUB_INSTALL_OUTCOMES, INSTALL_FLOWS } from "./constants";
import useOfferedPlatforms from "./useOfferedPlatforms";
import IntegrationAdminOnly from "./IntegrationAdminOnly";
import { useCanManageIntegrations } from "./access";
import { useAuthContext } from "src/auth/hooks";
import { ROLES } from "src/utils/rolePermissionMapping";
import { safeInAppPath } from "src/utils/safeInAppPath";
import { fToNow } from "src/utils/format-time";
import { getErrorMessage } from "./utils";
import { reportInstallOutcome } from "./useGitHubInstallWindow";
import useIntegrationOAuthWindow, {
  reportOAuthInstallOutcome,
} from "./useIntegrationOAuthWindow";
import SlackForDeploymentsEntry from "./SlackForDeploymentsEntry";
import WebhooksSection from "./webhooks/WebhooksSection";

const SLACK_RETURN_TO_KEY = "slack-integration-return-to";
const GITHUB_RETURN_TO_KEY = "github-integration-return-to";
const CARD_GRID_SX = {
  display: "grid",
  gap: 1.5,
  gridTemplateColumns: {
    xs: "1fr",
    sm: "repeat(2, minmax(0, 1fr))",
    md: "repeat(3, minmax(0, 1fr))",
  },
  gridAutoRows: "1fr",
};

export default function IntegrationsList() {
  const { role, user } = useAuthContext();
  // A role not known yet holds nothing back: the server has the last word.
  const mayManage = useCanManageIntegrations();
  const canManage = !role || mayManage;
  // GitHub is connected once for the whole organization, so the API takes it
  // from the organization's Owner or Admin only (can_manage_org_github).
  const canConnect = useCallback(
    (platformId) =>
      platformId === "github"
        ? !role || [ROLES.OWNER, ROLES.ADMIN].includes(role)
        : canManage,
    [role, canManage],
  );
  const theme = useTheme();
  const location = useLocation();
  const navigate = useNavigate();
  const { workspaceId: workspaceRouteId } = useParams();
  const queryClient = useQueryClient();
  const { data, isLoading, isError } = useIntegrationConnections();
  const { mutate: startSlackInstall, isPending: connectingSlack } =
    useStartSlackInstall();
  const { mutate: startGitHubInstall, isPending: connectingGitHub } =
    useStartGitHubInstall();
  const { mutate: completeGitHubInstall, isPending: finishingGitHub } =
    useCompleteGitHubInstall();
  const { data: githubRequest } = useGitHubInstallRequest();
  const { mutate: cancelGitHubRequest, isPending: cancelingGitHubRequest } =
    useCancelGitHubInstallRequest();
  const githubRequested = Boolean(githubRequest?.requested);
  const { data: githubConnection } = useGitHubConnection();
  const githubConnected = githubConnection?.status === "active";
  const githubSettled = githubConnected || githubRequested;
  const offeredPlatforms = useOfferedPlatforms();
  const settled = (platformId) => platformId === "github" && githubSettled;
  const wasGitHubRequested = useRef(false);
  const completingGitHub = useRef(false);
  const autoStartedInstall = useRef(false);
  const [installMessage, setInstallMessage] = useState(null);
  const oauthWindow = useIntegrationOAuthWindow({
    onOutcome: ({ platform, outcome }) => {
      if (platform === "slack" && outcome === "connected") {
        setInstallMessage({
          severity: "success",
          text: INSTALL_FLOWS.slack.connected,
        });
      } else if (platform === "github" && GITHUB_INSTALL_OUTCOMES[outcome]) {
        setInstallMessage(GITHUB_INSTALL_OUTCOMES[outcome]);
      }
    },
  });
  // null = wizard closed, "" = wizard open (no platform), "langfuse" = wizard open with platform
  const [selectedPlatform, setSelectedPlatform] = useState(null);

  const lockReason = (platform) =>
    platform === "slack" && oauthWindow.slackLockReason;
  const wizardOpen = selectedPlatform !== null;
  const connections = Array.isArray(data) ? data : [];

  useEffect(() => {
    if (wasGitHubRequested.current && !githubRequested) {
      queryClient.invalidateQueries({
        queryKey: integrationKeys.connections(),
      });
    }
    wasGitHubRequested.current = githubRequested;
  }, [githubRequested, queryClient]);

  useEffect(() => {
    const params = new URLSearchParams(location.search);
    if (params.get("slack") === "connected") {
      queryClient.invalidateQueries({
        queryKey: integrationKeys.connections(),
      });
      if (reportOAuthInstallOutcome({ platform: "slack", outcome: "connected" })) {
        setInstallMessage({
          severity: "success",
          text: INSTALL_FLOWS.slack.connected,
        });
        return;
      }
      const returnTo = safeInAppPath(
        sessionStorage.getItem(SLACK_RETURN_TO_KEY),
      );
      sessionStorage.removeItem(SLACK_RETURN_TO_KEY);
      if (returnTo) {
        navigate(
          `${returnTo}${returnTo.includes("?") ? "&" : "?"}resume_alert=1`,
          { replace: true },
        );
      } else {
        setInstallMessage({
          severity: "success",
          text: INSTALL_FLOWS.slack.connected,
        });
      }
    } else if (params.get("slack") === "error") {
      const text = "Could not connect Slack. Please try again.";
      reportOAuthInstallOutcome({
        platform: "slack",
        outcome: "error",
        message: text,
      });
      setInstallMessage({
        severity: "error",
        text,
      });
    }
    const githubOutcome = params.get("github");
    const finishGitHub = (outcome) => {
      queryClient.invalidateQueries({
        queryKey: integrationKeys.connections(),
      });
      const handledByGitHubWindow = reportInstallOutcome({ outcome });
      const handledByOAuthWindow = reportOAuthInstallOutcome({
        platform: "github",
        outcome,
      });
      if (handledByGitHubWindow || handledByOAuthWindow) {
        setInstallMessage(GITHUB_INSTALL_OUTCOMES[outcome]);
        return;
      }
      const returnTo = safeInAppPath(
        sessionStorage.getItem(GITHUB_RETURN_TO_KEY),
      );
      sessionStorage.removeItem(GITHUB_RETURN_TO_KEY);
      if (returnTo) {
        navigate(
          `${returnTo}${returnTo.includes("?") ? "&" : "?"}github=${outcome}`,
          { replace: true },
        );
      } else {
        setInstallMessage(GITHUB_INSTALL_OUTCOMES[outcome]);
      }
    };
    if (githubOutcome === "complete" && !completingGitHub.current) {
      // GitHub sent the browser back with the install's state; the install is
      // finished here, as the signed-in user, so the parameters never bind
      // anything on their own.
      completingGitHub.current = true;
      const handoff = Object.fromEntries(
        ["state", "setup_action", "code", "installation_id"]
          .filter((key) => params.get(key))
          .map((key) => [key, params.get(key)]),
      );
      navigate(location.pathname, { replace: true });
      completeGitHubInstall(handoff, {
        onSuccess: (response) => finishGitHub(response.data?.result?.outcome),
        onError: (error) => {
          const text = getErrorMessage(
            error,
            "Could not connect GitHub. Please try again.",
          );
          reportInstallOutcome({ outcome: "error", message: text });
          reportOAuthInstallOutcome({
            platform: "github",
            outcome: "error",
            message: text,
          });
          setInstallMessage({ severity: "error", text });
        },
        onSettled: () => {
          completingGitHub.current = false;
        },
      });
    } else if (GITHUB_INSTALL_OUTCOMES[githubOutcome]) {
      finishGitHub(githubOutcome);
    } else if (githubOutcome === "error") {
      const text = "Could not connect GitHub. Please try again.";
      reportInstallOutcome({ outcome: "error", message: text });
      reportOAuthInstallOutcome({
        platform: "github",
        outcome: "error",
        message: text,
      });
      setInstallMessage({ severity: "error", text });
    }
  }, [
    location.search,
    location.pathname,
    navigate,
    queryClient,
    completeGitHubInstall,
  ]);

  const startInstall = useCallback(
    (platformId, { sameTab = false } = {}) => {
      if (platformId === "slack" && oauthWindow.slackLockReason) return;
      const flow = INSTALL_FLOWS[platformId];
      setInstallMessage(null);
      const returnTo = safeInAppPath(
        new URLSearchParams(location.search).get("return_to"),
      );
      if (returnTo) {
        sessionStorage.setItem(
          platformId === "github" ? GITHUB_RETURN_TO_KEY : SLACK_RETURN_TO_KEY,
          returnTo,
        );
      }
      if (!sameTab && !returnTo) {
        oauthWindow.open(platformId);
        return;
      }
      const start =
        platformId === "github" ? startGitHubInstall : startSlackInstall;
      start(undefined, {
        onSuccess: (response) => {
          const installUrl = response.data?.result?.[flow.urlField];
          if (!installUrl) {
            setInstallMessage({
              severity: "error",
              text: `Could not start ${flow.label} authorization. Please try again.`,
            });
            return;
          }
          window.location.assign(installUrl);
        },
        onError: (error) =>
          setInstallMessage({
            severity: "error",
            text: getErrorMessage(error, `Could not connect ${flow.label}.`),
          }),
      });
    },
    [location.search, oauthWindow, startGitHubInstall, startSlackInstall],
  );

  useEffect(() => {
    const params = new URLSearchParams(location.search);
    const platformId = params.get("platform");
    if (
      INSTALL_FLOWS[platformId] &&
      !params.has(platformId) &&
      !isLoading &&
      !autoStartedInstall.current
    ) {
      // A direct link can arrive before the capabilities response. Leave it
      // pending until Slack can actually start, without storing a return path.
      if (platformId === "slack" && oauthWindow.slackLockReason) return;
      autoStartedInstall.current = true;
      if (!canConnect(platformId)) {
        setInstallMessage({
          severity: "info",
          text: `You don't have permission to connect ${INSTALL_FLOWS[platformId].label}.`,
        });
        return;
      }
      startInstall(platformId, { sameTab: true });
    }
  }, [
    startInstall,
    isLoading,
    location.search,
    canConnect,
    oauthWindow.slackLockReason,
  ]);

  const selectPlatform = (platformId) => {
    if (INSTALL_FLOWS[platformId]) startInstall(platformId);
    else setSelectedPlatform(platformId);
  };

  if (isLoading) {
    return <LoadingScreen sx={{ height: "100%", minHeight: "60vh" }} />;
  }

  if (isError) {
    return (
      <ErrorState
        title="Failed to load integrations"
        detail="Please try again later."
        sx={{ height: "auto", flexGrow: 0, py: 4 }}
      />
    );
  }

  return (
    <Box>
      {installMessage && (
        <Alert severity={installMessage.severity} sx={{ mb: 2 }}>
          {installMessage.text}
        </Alert>
      )}
      {oauthWindow.status === "waiting" && (
        <Alert
          severity="info"
          sx={{ mb: 2 }}
          action={
            <Box display="flex" gap={1}>
              <Button color="inherit" size="small" onClick={oauthWindow.focus}>
                Focus window
              </Button>
              <Button
                color="inherit"
                size="small"
                onClick={oauthWindow.dismiss}
              >
                Cancel
              </Button>
            </Box>
          }
        >
          Complete {INSTALL_FLOWS[oauthWindow.platform]?.label || "integration"}{" "}
          authorization in the separate window. This page updates automatically
          when it finishes.
        </Alert>
      )}
      {oauthWindow.status === "checking" && (
        <Alert severity="info" sx={{ mb: 2 }}>
          Checking{" "}
          {INSTALL_FLOWS[oauthWindow.platform]?.label || "integration"}{" "}
          connection status…
        </Alert>
      )}
      {oauthWindow.status === "closed" && (
        <Alert
          severity="warning"
          sx={{ mb: 2 }}
          action={
            <Box display="flex" gap={1}>
              <Button color="inherit" size="small" onClick={oauthWindow.retry}>
                Try again
              </Button>
              <Button
                color="inherit"
                size="small"
                onClick={oauthWindow.dismiss}
              >
                Dismiss
              </Button>
            </Box>
          }
        >
          {INSTALL_FLOWS[oauthWindow.platform]?.label || "Integration"}{" "}
          authorization window was closed before completing.
        </Alert>
      )}
      {oauthWindow.status === "blocked" && (
        <Alert
          severity="warning"
          sx={{ mb: 2 }}
          action={
            <Box display="flex" gap={1}>
              <Button color="inherit" size="small" onClick={oauthWindow.retry}>
                Try again
              </Button>
              <Button
                color="inherit"
                size="small"
                onClick={() => {
                  const platformId = oauthWindow.platform;
                  oauthWindow.dismiss();
                  if (platformId) startInstall(platformId, { sameTab: true });
                }}
              >
                Continue here
              </Button>
            </Box>
          }
        >
          Your browser blocked the{" "}
          {INSTALL_FLOWS[oauthWindow.platform]?.label || "integration"}{" "}
          authorization window. Allow pop-ups and try again, or continue in this
          tab.
        </Alert>
      )}
      {oauthWindow.status === "error" && (
        <Alert
          severity="error"
          sx={{ mb: 2 }}
          action={
            <Box display="flex" gap={1}>
              <Button color="inherit" size="small" onClick={oauthWindow.retry}>
                Try again
              </Button>
              <Button
                color="inherit"
                size="small"
                onClick={oauthWindow.dismiss}
              >
                Dismiss
              </Button>
            </Box>
          }
        >
          {oauthWindow.error ||
            `Could not connect ${INSTALL_FLOWS[oauthWindow.platform]?.label || "integration"}. Please try again.`}
        </Alert>
      )}
      {finishingGitHub ? (
        <Alert severity="info" sx={{ mb: 2 }}>
          Connecting GitHub… You&apos;ll be taken back when it&apos;s done.
        </Alert>
      ) : (
        (connectingSlack || connectingGitHub) && (
          <Alert severity="info" sx={{ mb: 2 }}>
            Starting {connectingGitHub ? "GitHub" : "Slack"} authorization…
          </Alert>
        )
      )}
      {/* Header */}
      <PageHeader
        title="Integrations"
        description="Connect external observability platforms to import traces"
        sx={{ mb: 3 }}
        actions={
          <IntegrationAdminOnly allowed={canManage}>
            <Button
              variant="contained"
              color="primary"
              size="small"
              startIcon={<Iconify icon="solar:add-circle-bold" />}
              onClick={() => setSelectedPlatform("")}
              disabled={!canManage}
            >
              Add Integration
            </Button>
          </IntegrationAdminOnly>
        }
      />

      {/* Active Connections */}
      {connections.length > 0 ? (
        <Box mb={theme.spacing(4)}>
          <Typography
            sx={{
              typography: "s2",
              fontWeight: "fontWeightMedium",
              color: "text.tertiary",
              mb: theme.spacing(1.5),
            }}
          >
            Connections ({connections.length})
          </Typography>
          <Box sx={CARD_GRID_SX}>
            {connections.map((conn) => (
              <IntegrationCard key={conn.id} connection={conn} />
            ))}
          </Box>
        </Box>
      ) : (
        <Section
          variant="panel"
          sx={{
            mb: theme.spacing(3),
            px: theme.spacing(2.5),
            py: theme.spacing(2),
          }}
        >
          <Box display="flex" alignItems="center" gap={theme.spacing(2)}>
            <Iconify
              icon="solar:chart-2-linear"
              width={18}
              sx={{ color: "text.disabled", flexShrink: 0 }}
            />
            <Box flex={1} minWidth={0}>
              <Typography
                sx={{
                  typography: "s1",
                  fontWeight: "fontWeightMedium",
                  color: "text.primary",
                }}
              >
                No integrations connected
              </Typography>
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                Connect external platforms to import traces, spans, and
                evaluations into Future AGI.
              </Typography>
            </Box>
            <IntegrationAdminOnly allowed={canManage}>
              <Button
                variant="outlined"
                size="small"
                startIcon={<Iconify icon="solar:add-circle-linear" />}
                onClick={() => setSelectedPlatform("")}
                disabled={!canManage}
                sx={{ flexShrink: 0 }}
              >
                Add Integration
              </Button>
            </IntegrationAdminOnly>
          </Box>
        </Section>
      )}

      {/* Available Platforms */}
      <Typography
        sx={{
          typography: "s2",
          fontWeight: "fontWeightMedium",
          color: "text.tertiary",
          mb: theme.spacing(1.5),
        }}
      >
        Available Platforms
      </Typography>
      <Box sx={CARD_GRID_SX}>
        {offeredPlatforms.map((platform) => (
          <IntegrationAdminOnly
            key={platform.id}
            block
            allowed={settled(platform.id) || canConnect(platform.id)}
          >
            <Section
              variant="panel"
              fillBody
              disabled={
                settled(platform.id) ||
                !canConnect(platform.id) ||
                !!lockReason(platform.id)
              }
              onClick={() => selectPlatform(platform.id)}
              sx={{ display: "flex", flexDirection: "column", height: "100%" }}
            >
              <Box
                display="flex"
                alignItems="center"
                gap={theme.spacing(1.5)}
                flex={1}
              >
                <PlatformLogo platform={platform.id} size={28} />
                <Box flex={1}>
                  <Box
                    display="flex"
                    alignItems="center"
                    gap={theme.spacing(1)}
                  >
                    <Typography
                      sx={{
                        typography: "s2_1",
                        fontWeight: "fontWeightSemiBold",
                        color: "text.primary",
                      }}
                    >
                      {platform.name}
                    </Typography>

                    {platform.id === "github" && githubConnected && (
                      <StatusBadge status="active" />
                    )}
                    {platform.id === "github" &&
                      !githubConnected &&
                      githubRequested && <StatusBadge status="requested" />}
                  </Box>
                  <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
                    {platform.id === "github" && githubRequested
                      ? `Waiting for a GitHub organization owner to approve. Requested ${fToNow(githubRequest.requested_at)}.`
                      : lockReason(platform.id) || platform.description}
                  </Typography>
                  {platform.id === "github" &&
                    githubRequested &&
                    [ROLES.OWNER, ROLES.ADMIN].includes(
                      user?.organization_role,
                    ) && (
                      <Button
                        variant="text"
                        size="small"
                        disabled={cancelingGitHubRequest}
                        onClick={(event) => {
                          event.stopPropagation();
                          cancelGitHubRequest();
                        }}
                        sx={{ mt: 0.5, ml: -1 }}
                      >
                        Cancel request
                      </Button>
                    )}
                </Box>
                {!settled(platform.id) && !lockReason(platform.id) && (
                  <Iconify
                    icon="solar:alt-arrow-right-linear"
                    width={14}
                    height={14}
                    sx={{ color: "text.disabled" }}
                  />
                )}
              </Box>
            </Section>
          </IntegrationAdminOnly>
        ))}
      </Box>

      <SlackForDeploymentsEntry workspaceRouteId={workspaceRouteId} />

      <WebhooksSection workspaceRouteId={workspaceRouteId} />

      {/* Wizard Dialog */}
      <AddIntegrationWizard
        open={wizardOpen}
        onClose={() => setSelectedPlatform(null)}
        initialPlatform={selectedPlatform || undefined}
        canConnect={canConnect}
        onSelectInstall={(platformId) => {
          setSelectedPlatform(null);
          startInstall(platformId);
        }}
      />
    </Box>
  );
}
