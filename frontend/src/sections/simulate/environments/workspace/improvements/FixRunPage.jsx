import PropTypes from "prop-types";
import { useState } from "react";
import { Box } from "@mui/material";

import { LoadingScreen } from "src/components/loading-screen";
import {
  FIX_LIVE_STATES,
  OUR_FAILURES,
  useFixRun,
} from "src/api/simulate-environments/fixRuns";
import { useFixRunSandboxLogs } from "src/api/simulate-environments/sandboxLogs";
import {
  LogsDrawer,
  firstErrorOf,
} from "src/sections/simulate/components/logs";
import { isVerifyChange } from "src/api/simulate-environments/verifyChange";

import EmptyState from "../../components/EmptyState";

import FixHeader from "./FixHeader";
import FixRunningView from "./FixRunningView";
import FixFinishedView, { FinishedActions } from "./FixFinishedView";
import FixChangesTab from "./FixChangesTab";
import FixCostTab from "./FixCostTab";
import FixScenariosTab from "./FixScenariosTab";
import OutsideAttemptVerdict from "./OutsideAttemptVerdict";
import { fixName } from "./fixRunView";

// One page for a fix: it follows a running one and, once it ends, becomes the
// place to decide on it. The read polls while the fix is live, so the finished
// view replaces the running one without a reload.
export default function FixRunPage({ fixId, runTestId }) {
  const { fix, isLoading } = useFixRun(fixId);
  const [tab, setTab] = useState("trials");
  const [reviewing, setReviewing] = useState(null);
  const [logsOpen, setLogsOpen] = useState(false);
  const live = fix ? FIX_LIVE_STATES.has(fix.state) : false;
  const infraEnded =
    fix?.state === "failed" &&
    (!fix.failure?.code || OUR_FAILURES.has(fix.failure.code));
  const fixLogQuery = useFixRunSandboxLogs(fix?.id, {
    enabled: Boolean(fix?.id && (logsOpen || infraEnded)),
    live: Boolean(live && logsOpen),
  });
  const fixLog = fixLogQuery.data ?? null;

  if (isLoading) return <LoadingScreen />;
  // A failed poll keeps the last read; only a fix never read is missing.
  if (!fix) {
    return (
      <EmptyState
        icon="solar:magic-stick-3-linear"
        title="This epoch could not be found"
        body="It may have been removed, or it belongs to another workspace."
      />
    );
  }
  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
      }}
    >
      <FixHeader
        fix={fix}
        runTestId={runTestId}
        onOpenLogs={live ? () => setLogsOpen(true) : undefined}
        actions={
          live ? null : (
            <FinishedActions
              fix={fix}
              onReview={(candidateId) => {
                setReviewing(candidateId);
                setTab(isVerifyChange(fix) ? "scenarios" : "changes");
              }}
            />
          )
        }
      />
      <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto" }}>
        <OutsideAttemptVerdict fix={fix} />
        {live ? (
          <FixRunningView fix={fix} runTestId={runTestId} />
        ) : (
          <FixFinishedView
            fix={fix}
            tab={tab}
            onTab={setTab}
            fixLog={fixLog}
            onOpenLogs={() => setLogsOpen(true)}
            renderTab={(id) => {
              if (id === "changes") {
                return (
                  <FixChangesTab
                    key={reviewing}
                    fix={fix}
                    candidateId={reviewing}
                  />
                );
              }
              if (id === "scenarios") {
                return <FixScenariosTab fix={fix} candidateId={reviewing} />;
              }
              if (id === "cost") return <FixCostTab fix={fix} />;
              return null;
            }}
          />
        )}
      </Box>
      <LogsDrawer
        open={logsOpen}
        onClose={() => setLogsOpen(false)}
        log={fixLog}
        loading={fixLogQuery.isLoading}
        error={fixLogQuery.error}
        onRetry={fixLogQuery.refetch}
        retrying={Boolean(fixLogQuery.isFetching)}
        title={`${fixName(fix)} · logs`}
        subtitle={
          fixLog?.sandbox?.id
            ? `Improvement engine sandbox ${fixLog.sandbox.id}`
            : "Improvement engine"
        }
        focusLineId={!live ? firstErrorOf(fixLog)?.line?.id : undefined}
        emptyText="No sandbox log for this Epoch yet."
        onDownload={fixLog ? fixLogQuery.download : undefined}
        onLoadMore={fixLogQuery.hasMore ? fixLogQuery.loadMore : undefined}
        loadingMore={Boolean(fixLogQuery.loadingMore)}
      />
    </Box>
  );
}

FixRunPage.propTypes = {
  fixId: PropTypes.string.isRequired,
  runTestId: PropTypes.string,
};
