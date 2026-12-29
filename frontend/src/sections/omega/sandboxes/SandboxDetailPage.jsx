import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import Typography from "@mui/material/Typography";
import { Navigate, useNavigate, useParams } from "react-router-dom";

import { RouterLink } from "src/routes/components";
import {
  OMEGA_STATE,
  SIGN_IN_EXPIRED_ACTION,
  SIGN_IN_EXPIRED_DESCRIPTION,
  SIGN_IN_EXPIRED_TITLE,
} from "src/sections/omega/shared";

import {
  useActivity,
  useSandbox,
  useSandboxList,
  useSnapshots,
} from "./api/queries";
import CopyIdButton from "./components/CopyIdButton";
import RelativeTime from "./components/RelativeTime";
import SandboxErrorState from "./components/SandboxErrorState";
import SandboxPageFrame from "./components/SandboxPageFrame";
import { QuietTag, RuntimeChip, StateChip } from "./components/SandboxStatus";
import SessionGate, { LoadingRows } from "./components/SessionGate";
import StatePanel from "./components/StatePanel";
import ActivityTab from "./detail/ActivityTab";
import DetailActions from "./detail/DetailActions";
import FilesTab from "./detail/FilesTab";
import OverviewTab from "./detail/OverviewTab";
import RunTab from "./detail/RunTab";
import SnapshotsTab from "./detail/SnapshotsTab";
import {
  AGENT_COMPUTER_TAG,
  chatOfComputer,
  isAgentComputer,
} from "./lib/agentComputer";
import { mayResume, notSavedReason, operateRefusal } from "./lib/format";
import {
  SANDBOX_TABS,
  isSandboxId,
  runHref,
  sandboxPath,
  sandboxesPath,
} from "./lib/links";
import { isSandboxesOff, SANDBOXES_UNAVAILABLE } from "./lib/offerCopy";
import useNow from "./lib/useNow";

const LIVE_TABS = [
  { key: "overview", label: "Overview" },
  { key: "files", label: "Files" },
  { key: "run", label: "Run" },
  { key: "snapshots", label: "Snapshots" },
  { key: "activity", label: "Activity" },
];

const DESTROYED_TABS = [
  { key: "overview", label: "Overview" },
  { key: "activity", label: "Activity" },
];
// The server keeps the snapshots of a deleted sandbox for as long as its record.
const DESTROYED_TABS_WITH_SNAPSHOTS = LIVE_TABS.filter(({ key }) =>
  ["overview", "snapshots", "activity"].includes(key),
);

const BACK = { href: sandboxesPath(), label: "Sandboxes" };

const ROUTE_REFUSALS = new Set(["route_not_in_manifest", "path_refused"]);
const isRouteRefusal = (error) =>
  error?.state === OMEGA_STATE.REFUSED &&
  (ROUTE_REFUSALS.has(error.code) || ROUTE_REFUSALS.has(error.reason));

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

/**
 * The open tab. Run stays in the page once it was open, only hidden: leaving it
 * would stop the command that runs there and drop its output.
 */
function TabPanels({ panels, active, keepRun }) {
  const [ran, setRan] = useState(active === "run");
  useEffect(() => {
    if (active === "run") setRan(true);
  }, [active]);
  const panel = (key) => (
    <Box
      key={key}
      role="tabpanel"
      hidden={key !== active}
      data-testid={`panel-${key}`}
      sx={{ minWidth: 0 }}
    >
      {panels[key]}
    </Box>
  );
  return (
    <>
      {(active === "run" || (ran && keepRun)) && panel("run")}
      {active !== "run" && panel(active)}
    </>
  );
}

TabPanels.propTypes = {
  panels: PropTypes.objectOf(PropTypes.node).isRequired,
  active: PropTypes.string.isRequired,
  keepRun: PropTypes.bool.isRequired,
};

// The newest of these says how the sandbox came to rest.
const RESTS = new Set([
  "sandbox.hibernate",
  "sandbox.hibernate-refused",
  "sandbox.resume",
  "sandbox.start",
]);

/**
 * A sandbox whose files could not be saved is stopped with its files where they
 * are, and reads as hibernated. Only its Activity says so, and why.
 */
function NotSavedNotice({ sandbox }) {
  const { data } = useActivity(sandbox.id);
  const last = (Array.isArray(data) ? data : [])
    .filter((line) => RESTS.has(line.verb))
    .reduce(
      (newest, line) =>
        newest && Date.parse(newest.at) >= Date.parse(line.at) ? newest : line,
      null,
    );
  if (last?.verb !== "sandbox.hibernate-refused") return null;
  const [why, next] = notSavedReason(last.detail) ?? [];
  return (
    <Alert severity="warning" sx={{ mb: 2 }} data-testid="sandbox-not-saved">
      {[
        "This sandbox was stopped, but its files could not be saved for hibernation.",
        why,
        "The programs in it have ended. Its files are kept where they are.",
        next && mayResume(sandbox) && `To let it hibernate, resume it. ${next}`,
      ]
        .filter(Boolean)
        .join(" ")}
    </Alert>
  );
}

NotSavedNotice.propTypes = { sandbox: PropTypes.object.isRequired };

function DetailBody({ id, tab }) {
  const navigate = useNavigate();
  const query = useSandbox(id);
  const caps = useSandboxList().data?.caps;
  const now = useNow();
  const leavingRef = useRef(false);
  const [leaving, setLeaving] = useState(false);
  const handleLeaving = (next) => {
    leavingRef.current = Boolean(next);
    setLeaving(Boolean(next));
  };
  const sandbox = query.data;
  const current = tab || "overview";
  const destroyed = sandbox?.state === "destroyed";
  const left = useSnapshots(id, destroyed && !sandbox.readOnly);
  const leftCount = left.data?.length ?? 0;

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
    // On deployment-off, EE's unavailableSandboxCaps returns settings.canEdit=false
    // unconditionally (even for Owners). Leave canEdit undefined so the viewer's
    // FA Owner/Admin role decides deployment-admin vs workspace-admin guidance.
    const deploymentOffCaps =
      caps?.createRefusal?.code === SANDBOXES_UNAVAILABLE &&
      (!caps.createRefusal.field || caps.createRefusal.field === "deployment");
    const detailCanEdit =
      (isSandboxesOff(query.error) || deploymentOffCaps) &&
      caps?.settings?.canEdit === false
        ? undefined
        : caps
          ? Boolean(caps.settings?.canEdit)
          : undefined;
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
          canEdit={detailCanEdit}
          onRetry={() => query.refetch()}
        />
      </SandboxPageFrame>
    );
  }

  let tabs = LIVE_TABS;
  if (destroyed)
    tabs = leftCount > 0 ? DESTROYED_TABS_WITH_SNAPSHOTS : DESTROYED_TABS;
  const isLooking = current === "snapshots" && left.isLoading;
  if (
    destroyed &&
    !leaving &&
    !leavingRef.current &&
    !isLooking &&
    !tabs.some((item) => item.key === current)
  ) {
    return <Navigate to={sandboxPath(sandbox.id, "activity")} replace />;
  }
  const activeTab = tabs.some((item) => item.key === current)
    ? current
    : "overview";

  const panels = {
    overview: <OverviewTab sandbox={sandbox} caps={caps} />,
    files: <FilesTab sandbox={sandbox} />,
    run: <RunTab sandbox={sandbox} />,
    snapshots: <SnapshotsTab sandbox={sandbox} caps={caps} />,
    activity: <ActivityTab sandbox={sandbox} />,
  };

  return (
    <SandboxPageFrame
      testId="omega-tab-sandbox-detail"
      title={sandbox.name}
      documentTitle={`${sandbox.name} · Sandboxes`}
      back={BACK}
      meta={
        <>
          <StateChip state={sandbox.state} pausedAt={sandbox.pausedAt} />
          <RuntimeChip provider={sandbox.provider} />
          {sandbox.origin === "agent_run" && (
            <QuietTag>
              {sandbox.readOnly ? "Agent run · read-only" : "Agent run"}
            </QuietTag>
          )}
          {isAgentComputer(sandbox) && (
            <QuietTag>{AGENT_COMPUTER_TAG}</QuietTag>
          )}
          {chatOfComputer(sandbox) && (
            <Typography
              typography="s2"
              color="text.secondary"
              sx={{ overflowWrap: "anywhere" }}
            >
              Works for the chat{" "}
              <Link
                component={RouterLink}
                href={runHref(chatOfComputer(sandbox).runId)}
                data-testid="sandbox-chat"
              >
                {chatOfComputer(sandbox).title || "of its agent"}
              </Link>
            </Typography>
          )}
          {sandbox.origin === "restored" && <QuietTag>Restored</QuietTag>}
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
              prefix="Created "
              iso={sandbox.createdAt}
              now={now}
              testId="sandbox-created"
              focusable
            />
            {sandbox.updatedAt && (
              <>
                {" · "}
                <RelativeTime
                  prefix="Updated "
                  iso={sandbox.updatedAt}
                  now={now}
                  testId="sandbox-updated"
                  focusable
                />
              </>
            )}
          </Typography>
        </>
      }
      action={<DetailActions sandbox={sandbox} onLeaving={handleLeaving} />}
    >
      {query.error?.signInExpired && (
        <Alert
          severity="warning"
          sx={{ mb: 2 }}
          data-testid="sandbox-detail-sign-in-expired"
          action={
            <Button
              size="small"
              color="inherit"
              onClick={() => window.location.reload()}
            >
              {SIGN_IN_EXPIRED_ACTION}
            </Button>
          }
        >
          {`${SIGN_IN_EXPIRED_TITLE}. ${SIGN_IN_EXPIRED_DESCRIPTION}`}
        </Alert>
      )}
      {!destroyed && operateRefusal(sandbox) && (
        <Alert severity="info" sx={{ mb: 2 }} data-testid="sandbox-not-yours">
          {operateRefusal(sandbox)}
        </Alert>
      )}
      {destroyed && leftCount > 0 && (
        <Alert severity="info" sx={{ mb: 2 }} data-testid="sandbox-left">
          {leftCount === 1
            ? "1 snapshot of its files is still stored"
            : `${leftCount} snapshots of its files are still stored`}
          , at the latest until this record goes.{" "}
          {operateRefusal(sandbox)
            ? `You can't restore or delete ${leftCount === 1 ? "it" : "them"}. ${operateRefusal(sandbox)}`
            : "To remove those files now, delete what is under Snapshots."}
        </Alert>
      )}
      {sandbox.state === "hibernated" && <NotSavedNotice sandbox={sandbox} />}
      <Box sx={{ borderBottom: "1px solid", borderColor: "divider", mb: 2 }}>
        <Tabs
          sx={{ boxShadow: "none" }}
          value={activeTab}
          onChange={(_, value) => navigate(sandboxPath(sandbox.id, value))}
          variant="scrollable"
          scrollButtons={false}
          aria-label="Sandbox sections"
        >
          {tabs.map(({ key, label }) => (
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
      <TabPanels
        key={sandbox.id}
        panels={panels}
        active={activeTab}
        keepRun={!destroyed}
      />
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
