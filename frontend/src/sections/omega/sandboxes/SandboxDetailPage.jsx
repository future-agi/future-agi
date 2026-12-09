import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import Typography from "@mui/material/Typography";
import { alpha } from "@mui/material/styles";
import { Navigate, useNavigate, useParams } from "react-router-dom";

import { OMEGA_STATE } from "src/sections/omega/shared";

import { useSandbox, useSandboxList } from "./api/queries";
import CopyIdButton from "./components/CopyIdButton";
import RelativeTime from "./components/RelativeTime";
import SandboxErrorState from "./components/SandboxErrorState";
import SandboxPageFrame from "./components/SandboxPageFrame";
import { SandboxSdkSnippets } from "./components/SandboxSdkModal";
import { QuietTag } from "./components/SandboxStatus";
import SessionGate, { LoadingRows } from "./components/SessionGate";
import StatePanel from "./components/StatePanel";
import {
  SandboxFilesPane,
  SandboxLogsPane,
  SandboxQuickActions,
  SandboxTerminalPane,
} from "./detail/SandboxLiveTabs";
import useNow from "./lib/useNow";
import {
  SANDBOX_TABS,
  isSandboxId,
  sandboxPath,
  sandboxesPath,
} from "./lib/links";

const PRIMARY_TABS = [
  { key: "terminal", label: "Terminal" },
  { key: "files", label: "Files" },
  { key: "logs", label: "Logs" },
  { key: "sdk", label: "SDK / Connect" },
];

const BACK = { href: sandboxesPath(), label: "Sandboxes" };

const ROUTE_REFUSALS = new Set(["route_not_in_manifest", "path_refused"]);
const isRouteRefusal = (error) =>
  error?.state === OMEGA_STATE.REFUSED &&
  (ROUTE_REFUSALS.has(error.code) || ROUTE_REFUSALS.has(error.reason));

function normalizeTab(tab) {
  if (!tab || tab === "overview" || tab === "run") return "terminal";
  if (tab === "activity") return "logs";
  if (PRIMARY_TABS.some((t) => t.key === tab)) return tab;
  return "terminal";
}

class SandboxDetailErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false, retryCount: 0 };
  }

  static getDerivedStateFromError() {
    return { hasError: true };
  }

  componentDidUpdate(prevProps) {
    if (prevProps.resetKey !== this.props.resetKey && this.state.hasError) {
      this.setState({ hasError: false });
    }
  }

  handleRetry = () => {
    this.setState((prev) => ({
      hasError: false,
      retryCount: prev.retryCount + 1,
    }));
  };

  render() {
    if (this.state.hasError) {
      return (
        <SandboxPageFrame
          title="Sandbox"
          back={BACK}
          testId="omega-tab-sandbox-detail"
        >
          <StatePanel
            testId="sandbox-detail-error-boundary"
            title="Something went wrong displaying this sandbox"
            description="An unexpected error interrupted this view. Try again to reload it."
            action={
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                onClick={this.handleRetry}
                data-testid="sandbox-detail-boundary-retry"
              >
                Try again
              </Button>
            }
          />
        </SandboxPageFrame>
      );
    }
    return (
      <React.Fragment key={this.state.retryCount}>
        {this.props.children}
      </React.Fragment>
    );
  }
}

SandboxDetailErrorBoundary.propTypes = {
  resetKey: PropTypes.string,
  children: PropTypes.node,
};

function DetailBody({ id, tab }) {
  const navigate = useNavigate();
  const query = useSandbox(id);
  const caps = useSandboxList().data?.caps;
  const now = useNow();
  const sandbox = query.data;
  const current = normalizeTab(tab);

  if (query.fetchStatus === "paused" && !sandbox) {
    return (
      <SandboxPageFrame
        title="Sandbox"
        back={BACK}
        testId="omega-tab-sandbox-detail"
      >
        <StatePanel
          testId="sandbox-detail-paused"
          title="Waiting for connection"
          description="You appear to be offline. This sandbox will load once your connection returns."
          action={
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={() => query.refetch()}
              data-testid="sandbox-detail-paused-retry"
            >
              Try again
            </Button>
          }
        />
      </SandboxPageFrame>
    );
  }

  if (query.isLoading) {
    return (
      <SandboxPageFrame
        title="Sandbox"
        back={BACK}
        testId="omega-tab-sandbox-detail"
      >
        <LoadingRows />
      </SandboxPageFrame>
    );
  }
  if (!sandbox) {
    return (
      <SandboxPageFrame
        title="Sandbox"
        back={BACK}
        testId="omega-tab-sandbox-detail"
      >
        <SandboxErrorState
          error={
            isRouteRefusal(query.error)
              ? { state: OMEGA_STATE.NOT_FOUND }
              : query.error
          }
          canEdit={caps ? Boolean(caps.settings?.canEdit) : undefined}
          onRetry={() => query.refetch()}
        />
      </SandboxPageFrame>
    );
  }

  const isRunning = sandbox.state === "active" && !sandbox.pausedAt;
  const cpus = sandbox.limits?.cpus ?? sandbox.cpu ?? 1;
  const ramGb =
    sandbox.memoryGb ??
    Math.max(1, Math.round((sandbox.limits?.memoryMb ?? 2048) / 1024));

  const panels = {
    terminal: <SandboxTerminalPane sandbox={sandbox} />,
    files: <SandboxFilesPane sandbox={sandbox} />,
    logs: <SandboxLogsPane sandbox={sandbox} />,
    sdk: (
      <Box
        data-testid="sandbox-sdk-pane"
        sx={{
          p: 2.5,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1.5,
          bgcolor: "background.paper",
        }}
      >
        <SandboxSdkSnippets sandboxId={sandbox.id} />
      </Box>
    ),
  };

  return (
    <SandboxPageFrame
      testId="omega-tab-sandbox-detail"
      title={sandbox.name}
      documentTitle={`${sandbox.name} · Sandboxes`}
      back={BACK}
      meta={
        <>
          <Chip
            size="small"
            label={isRunning ? "Running" : "Stopped"}
            icon={
              <Box
                component="span"
                sx={{
                  width: 7,
                  height: 7,
                  borderRadius: "50%",
                  ml: 1,
                  bgcolor: isRunning ? "success.main" : "text.disabled",
                  ...(isRunning && {
                    boxShadow: (theme) =>
                      `0 0 0 3px ${alpha(theme.palette.success.main, 0.25)}`,
                  }),
                }}
              />
            }
            sx={(theme) => ({
              fontWeight: 600,
              bgcolor: alpha(
                isRunning
                  ? theme.palette.success.main
                  : theme.palette.text.secondary,
                0.12,
              ),
              color: isRunning ? "success.main" : "text.secondary",
            })}
            data-testid="sandbox-status-pill"
          />
          <QuietTag>{sandbox.image || "omega/python-3.12:latest"}</QuietTag>
          <QuietTag>
            {cpus} vCPU · {ramGb} GiB
          </QuietTag>
          {sandbox.region && <QuietTag>{sandbox.region}</QuietTag>}
          <Box
            component="span"
            sx={{ display: "inline-flex", alignItems: "center", gap: 0.25 }}
          >
            <Typography
              typography="s2"
              color="text.secondary"
              sx={{ fontFamily: "monospace", overflowWrap: "anywhere" }}
              data-testid="sandbox-id"
            >
              {sandbox.id}
            </Typography>
            <CopyIdButton value={sandbox.id} />
          </Box>
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="sandbox-times"
          >
            <RelativeTime
              prefix="Up since "
              iso={sandbox.createdAt}
              now={now}
              testId="sandbox-created"
              focusable
            />
          </Typography>
        </>
      }
      action={<SandboxQuickActions sandbox={sandbox} />}
    >
      <Box sx={{ borderBottom: "1px solid", borderColor: "divider", mb: 2 }}>
        <Tabs
          value={current}
          onChange={(_, value) => navigate(sandboxPath(sandbox.id, value))}
          variant="scrollable"
          scrollButtons={false}
          aria-label="Sandbox sections"
        >
          {PRIMARY_TABS.map(({ key, label }) => (
            <Tab
              key={key}
              value={key}
              label={label}
              data-testid={`tab-${key}`}
              disableRipple
            />
          ))}
        </Tabs>
      </Box>
      <Box
        role="tabpanel"
        data-testid={`panel-${current}`}
        sx={{ minWidth: 0 }}
      >
        {panels[current]}
      </Box>
    </SandboxPageFrame>
  );
}

DetailBody.propTypes = {
  id: PropTypes.string.isRequired,
  tab: PropTypes.string,
};

export default function SandboxDetailPage() {
  const { id, tab } = useParams();
  if (isSandboxId(id) && tab && !SANDBOX_TABS.includes(tab)) {
    return <Navigate to={sandboxPath(id)} replace />;
  }
  if (!isSandboxId(id)) {
    return (
      <SandboxPageFrame
        title="Sandbox"
        back={BACK}
        testId="omega-tab-sandbox-detail"
      >
        <SandboxErrorState error={{ state: OMEGA_STATE.NOT_FOUND }} />
      </SandboxPageFrame>
    );
  }
  return (
    <SessionGate
      fallbackFrame={(node) => (
        <SandboxPageFrame
          title="Sandbox"
          back={BACK}
          testId="omega-tab-sandbox-detail"
        >
          {node}
        </SandboxPageFrame>
      )}
    >
      <SandboxDetailErrorBoundary resetKey={id}>
        <DetailBody key={id} id={id} tab={tab} />
      </SandboxDetailErrorBoundary>
    </SessionGate>
  );
}
