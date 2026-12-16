import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import {
  Button,
  Head,
  Ic,
  InlineCode,
  Or,
} from "src/sections/auth/signal/parts";
import { FI_BASE_URL } from "src/sections/common/commands/requestSnippets";
import { useSetupChecks } from "src/api/ossSetup/oss-setup";
import { HOST_API } from "src/config-global";
import { useSdkUrls } from "src/hooks/useSdkUrls";
import {
  CHECK_STATUS,
  CHECK_REVEAL_STAGGER_MS,
  CONNECTION_STATE,
  LAUNCH_MODE,
  getSetupMeta,
  nextSteps,
} from "./constants";

const { PENDING, PASSED, WARNING, FAILED, SKIPPED } = CHECK_STATUS;

// Fast while the stack boots, then back off so a long outage doesn't hammer it.
const FAST_POLL_MS = 2000;
const SLOW_POLL_MS = 10000;
const FAST_POLL_WINDOW_MS = 30000;

// The server caches a snapshot for 3s, so anything faster is wasted.
const UNSETTLED_POLL_MS = 5000;

// A cached snapshot comes back in milliseconds, so a spinner tied purely to the
// request would flash and read as a dead button. Hold it for one full turn.
const REVALIDATE_MIN_SPIN_MS = 900;

// How long a snapshot may go unchanged before polling gives up and leaves it
// to the re-run controls.
const STALL_TIMEOUT_MS = 60000;

const SUPPORT_EMAIL = "support@futureagi.com";

const STATUS_META = {
  [PASSED]: { badge: "ok", label: "Ready" },
  [WARNING]: { badge: "warn", label: "Caution" },
  [FAILED]: { badge: "bad", label: "Failed" },
  [SKIPPED]: { badge: "neu", label: "Optional" },
  [PENDING]: { badge: "neu", label: "Checking…" },
};

export default function ValidationStep({
  mode,
  onSwitchMode,
  onContinue,
  onProgress,
  authenticated = false,
}) {
  const [expanded, setExpanded] = useState(false);
  const [revealCount, setRevealCount] = useState(0);
  const [pollInterval, setPollInterval] = useState(FAST_POLL_MS);
  const [revalidating, setRevalidating] = useState(false);
  const unreachableSince = useRef(null);
  const timers = useRef([]);
  const hasStaggered = useRef(false);
  const lastSignature = useRef(null);
  const stalledSince = useRef(null);
  const spinTimer = useRef(null);
  const rowsRef = useRef(null);

  const { data, isError, refetch, errorUpdatedAt } = useSetupChecks(mode, {
    refetchInterval: pollInterval,
  });

  const checks = useMemo(() => data?.checks ?? [], [data]);
  const setupMeta = getSetupMeta(data?.setup);
  const accountExists = Boolean(data?.account_exists);
  // The server's SDK URLs, the same every other SDK hint shows. A server that
  // predates them leaves the API URL the browser reached (VITE_HOST_API) and
  // the setup check's collector URL.
  const sdkUrls = useSdkUrls();
  const apiUrl = sdkUrls?.apiUrl || HOST_API;
  const collectorUrl = sdkUrls?.tracesUrl || data?.collector_http_url;
  const steps = useMemo(
    () =>
      nextSteps({
        authenticated,
        accountExists,
        collectorUrl,
        apiUrl: apiUrl || FI_BASE_URL,
      }),
    [authenticated, accountExists, apiUrl, collectorUrl],
  );

  let connectionState = CONNECTION_STATE.CONNECTING;
  if (isError) connectionState = CONNECTION_STATE.UNREACHABLE;
  else if (data) connectionState = CONNECTION_STATE.REACHABLE;
  const reachable = connectionState === CONNECTION_STATE.REACHABLE;

  // Warnings are down services too, just ones this mode tolerates.
  const settled = useMemo(
    () =>
      checks.length > 0 &&
      checks.every((c) => c.status !== FAILED && c.status !== WARNING),
    [checks],
  );

  const signature = useMemo(
    () => checks.map((c) => `${c.id}:${c.status}`).join("|"),
    [checks],
  );

  // Keyed on `errorUpdatedAt`, not `isError`: consecutive failures leave
  // isError identical and the backoff would never engage.
  useEffect(() => {
    if (reachable) {
      unreachableSince.current = null;
      if (settled) {
        setPollInterval(false);
        return;
      }
      // A service that stays down is not necessarily still starting: on a box
      // that is simply missing one, polling would never end. Keep going only
      // while the snapshot is still changing, and give up once it stops.
      if (signature !== lastSignature.current) {
        lastSignature.current = signature;
        stalledSince.current = performance.now();
      }
      const stalledFor = performance.now() - (stalledSince.current ?? 0);
      setPollInterval(
        stalledFor > STALL_TIMEOUT_MS ? false : UNSETTLED_POLL_MS,
      );
      return;
    }
    if (unreachableSince.current === null) {
      unreachableSince.current = performance.now();
    }
    const elapsed = performance.now() - unreachableSince.current;
    setPollInterval(
      elapsed > FAST_POLL_WINDOW_MS ? SLOW_POLL_MS : FAST_POLL_MS,
    );
  }, [reachable, settled, signature, errorUpdatedAt]);

  const clearTimers = useCallback(() => {
    timers.current.forEach(clearTimeout);
    timers.current = [];
  }, []);

  const handleRevalidate = useCallback(() => {
    setRevalidating(true);
    const startedAt = performance.now();
    const stopSpinning = () => {
      const elapsed = performance.now() - startedAt;
      spinTimer.current = setTimeout(
        () => setRevalidating(false),
        Math.max(0, REVALIDATE_MIN_SPIN_MS - elapsed),
      );
    };
    refetch().then(stopSpinning, stopSpinning);
  }, [refetch]);

  useEffect(() => () => clearTimeout(spinTimer.current), []);

  // First response only — re-animating every poll would restart the rows under
  // the reader.
  useEffect(() => {
    if (!checks.length) return undefined;
    if (hasStaggered.current) {
      setRevealCount(checks.length);
      return undefined;
    }
    hasStaggered.current = true;
    clearTimers();
    checks.forEach((_, i) => {
      timers.current.push(
        setTimeout(() => setRevealCount(i + 1), i * CHECK_REVEAL_STAGGER_MS),
      );
    });
    return clearTimers;
  }, [checks, clearTimers]);

  useEffect(() => () => clearTimers(), [clearTimers]);

  useEffect(() => {
    onProgress?.(checks.length ? revealCount / checks.length : 0);
  }, [revealCount, checks.length, onProgress]);

  const resolved = useMemo(
    () => checks.slice(0, revealCount),
    [checks, revealCount],
  );
  const stillRevealing = revealCount < checks.length;

  // The stagger flips each row's status rather than adding rows, so the card
  // never grows under the reader's cursor.
  const displayChecks = useMemo(
    () =>
      checks.map((check, i) =>
        i < revealCount ? check : { ...check, status: PENDING, detail: "" },
      ),
    [checks, revealCount],
  );

  // Every row shows while the checks reveal. After that the passing ones fold
  // into the summary line, leaving only what needs a look (or is optional);
  // expanding adds them underneath, so those rows stay where they were.
  const showAll = expanded || stillRevealing;
  const visibleChecks = useMemo(() => {
    if (stillRevealing) return displayChecks;
    const rest = displayChecks.filter((check) => check.status !== PASSED);
    if (!expanded) return rest;
    return [
      ...rest,
      ...displayChecks.filter((check) => check.status === PASSED),
    ];
  }, [displayChecks, expanded, stillRevealing]);

  // Follow the newest row inside the card only: scrollIntoView would move the
  // page too.
  useEffect(() => {
    const list = rowsRef.current;
    const row = list?.children[revealCount - 1];
    if (!stillRevealing || !row) return;
    list.scrollTop = Math.max(
      0,
      row.offsetTop + row.offsetHeight - list.clientHeight,
    );
  }, [revealCount, stillRevealing]);

  const counts = useMemo(() => {
    const c = { passed: 0, warning: 0, failed: 0, optional: 0 };
    resolved.forEach((check) => {
      if (check.status === PASSED) c.passed += 1;
      else if (check.status === WARNING) c.warning += 1;
      else if (check.status === FAILED) c.failed += 1;
      else if (check.status === SKIPPED) c.optional += 1;
    });
    return c;
  }, [resolved]);

  const summary = useMemo(() => {
    if (!reachable) {
      return "Waiting for your instance to power up. Normal on a first run.";
    }
    const parts = [];
    if (counts.passed) parts.push(`${counts.passed} ready`);
    if (counts.warning) parts.push(`${counts.warning} caution`);
    if (counts.failed) parts.push(`${counts.failed} failed`);
    if (counts.optional) parts.push(`${counts.optional} optional`);
    return parts.join(" · ") || "Running pre-flight…";
  }, [counts, reachable]);

  // One line per check that is actually down, warnings included: on a test
  // flight a stopped minio comes back WARNING and its uploads still fail, so
  // the operator needs the same remedy. The row itself already says what
  // breaks, so this stays a single sentence.
  const needsFix = useMemo(
    () =>
      checks.filter(
        (c) => (c.status === FAILED || c.status === WARNING) && c.fix,
      ),
    [checks],
  );

  const supportHref = useMemo(() => {
    const ids = checks
      .filter((c) => c.status === FAILED)
      .map((c) => c.id)
      .join(", ");
    const subject = `Self-hosted pre-flight: ${ids || "need a hand"}`;
    const body = `Launch mode: ${mode}\nFailed checks: ${ids || "none"}\n\nWhat I have already tried:\n`;
    // mailto, not Gmail's web compose: that sends anyone on Outlook, Fastmail
    // or a corporate client to a Google sign-in page instead of a draft.
    return (
      `mailto:${SUPPORT_EMAIL}` +
      `?subject=${encodeURIComponent(subject)}` +
      `&body=${encodeURIComponent(body)}`
    );
  }, [checks, mode]);

  // An unreachable server shows a spinner, never a wall of failed checks.
  let summaryIcon = { tone: "", icon: <span className="sg-mini" /> };
  if (reachable && counts.failed)
    summaryIcon = { tone: "bad", icon: Ic.bad(16) };
  else if (reachable && counts.warning)
    summaryIcon = { tone: "warn", icon: Ic.warn(16) };
  else if (reachable) summaryIcon = { tone: "ok", icon: Ic.ok(16) };

  // Only live mode blocks on results, and only on FAILED: in that mode the
  // server downgrades every non-required check to a warning, so this is exactly
  // its required set.
  const hasFailure = useMemo(
    () => checks.some((check) => check.status === FAILED),
    [checks],
  );
  const blockedByFailure = mode === LAUNCH_MODE.LIVE && hasFailure;

  const blocked =
    !reachable || !checks.length || stillRevealing || blockedByFailure;

  const rerunDisabled = stillRevealing || revalidating;

  const renderHead = (
    <>
      <Head
        title="Pre-flight checks"
        sub={
          <>
            We&apos;re running through your onboard systems now. Re-run anything
            that needs attention. The{" "}
            <a
              className="sg-link"
              href="https://docs.futureagi.com/docs/self-hosting"
              target="_blank"
              rel="noopener noreferrer"
            >
              self-host docs
            </a>{" "}
            are your co-pilot if a check needs a hand.
          </>
        }
      />
      {setupMeta && (
        <div className="sg-kind" data-testid="oss-setup-kind">
          {Ic.server(14)}
          <span>
            <b>{setupMeta.title}.</b> {setupMeta.description}
          </span>
        </div>
      )}
    </>
  );

  const renderRow = (check) => {
    const meta = STATUS_META[check.status] || STATUS_META[PENDING];
    const failed = check.status === FAILED;
    const canRerun = check.status === WARNING || failed;
    return (
      <div key={check.id} className={`sg-chk ${failed ? "failed" : ""}`}>
        <div className="sg-chk-t">
          <b>{check.label}</b>
          {check.detail && <span>{check.detail}</span>}
        </div>
        {canRerun && (
          <button
            type="button"
            className="sg-icon-btn"
            aria-label="Re-run pre-flight"
            title="Re-run pre-flight"
            disabled={rerunDisabled}
            onClick={handleRevalidate}
          >
            <span
              className={revalidating ? "sg-rotating" : undefined}
              style={{ display: "grid" }}
            >
              {Ic.refresh(14)}
            </span>
          </button>
        )}
        <span className={`sg-badge ${meta.badge}`}>{meta.label}</span>
      </div>
    );
  };

  const renderChecks = (
    <div className="sg-pf">
      <button
        type="button"
        className="sg-pf-h"
        aria-expanded={showAll}
        disabled={stillRevealing || !checks.length}
        onClick={() => setExpanded((v) => !v)}
      >
        <span className={`sg-pf-ic ${summaryIcon.tone}`}>
          {summaryIcon.icon}
        </span>
        <div style={{ flex: 1, minWidth: 0 }}>
          <b>Onboard systems</b>
          <span className="s">{summary}</span>
        </div>
        {checks.length > 0 && (
          <span
            style={{
              display: "grid",
              transform: showAll ? "rotate(180deg)" : "none",
              color: "var(--ds-fg-tertiary)",
            }}
          >
            {Ic.chev(14)}
          </span>
        )}
      </button>
      {visibleChecks.length > 0 && (
        <div className="sg-pf-rows" ref={rowsRef}>
          {visibleChecks.map(renderRow)}
        </div>
      )}
      {expanded && (
        <button
          type="button"
          className="sg-rerun-all"
          disabled={rerunDisabled}
          onClick={handleRevalidate}
        >
          <span
            className={revalidating ? "sg-rotating" : undefined}
            style={{ display: "grid" }}
          >
            {Ic.refresh(14)}
          </span>
          {revalidating ? "Re-running…" : "Re-run pre-flight"}
        </button>
      )}
    </div>
  );

  const renderDetails = needsFix.length > 0 && !stillRevealing && (
    <div className="sg-det">
      <div className="sg-overline">Details</div>
      {needsFix.map((check) => (
        <div className="sg-det-r" key={check.id}>
          <a
            className="sg-link"
            href={check.docs_url || undefined}
            target="_blank"
            rel="noopener noreferrer"
          >
            {check.label}
          </a>
          <span>
            <InlineCode text={check.fix} />
          </span>
        </div>
      ))}
    </div>
  );

  // Plain-language next moves, once nothing stands between the operator and
  // Continue.
  const nextIcon = {
    account: Ic.user(14),
    keys: Ic.key(14),
    trace: Ic.code(14),
  };
  const renderNextSteps = !blocked && (
    <div className="sg-det">
      <div className="sg-overline">Next up</div>
      <ol className="sg-next">
        {steps.map((next) => (
          <li key={next.id}>
            {nextIcon[next.id] || Ic.arrow(14)}
            <span>
              <InlineCode text={next.text} />
              {next.link && (
                <>
                  {" "}
                  <a
                    className="sg-link"
                    href={next.link.href}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    {next.link.label}
                  </a>
                </>
              )}
            </span>
          </li>
        ))}
      </ol>
    </div>
  );

  return (
    <>
      {renderHead}
      {renderChecks}
      {renderDetails}
      {renderNextSteps}
      <Button onClick={() => onContinue({ accountExists })} disabled={blocked}>
        Continue
      </Button>
      {blockedByFailure && !stillRevealing && (
        <>
          <p
            className="sg-help sg-center"
            style={{ color: "var(--ds-status-danger-fg)" }}
          >
            Fix the failed systems to continue with a production launch.
          </p>
          <Or />
          <Button
            variant="secondary"
            onClick={() => onSwitchMode(LAUNCH_MODE.EXPERIMENT)}
          >
            Continue with Test flight
          </Button>
        </>
      )}
      {/* Once a mode is picked the only moves are forward: there is no Back. */}
      {mode === LAUNCH_MODE.EXPERIMENT && (
        <Button
          variant="secondary"
          onClick={() => onSwitchMode(LAUNCH_MODE.LIVE)}
        >
          Switch to Production
        </Button>
      )}
      <a
        className="sg-btn ghost"
        href={supportHref}
        target="_blank"
        rel="noopener noreferrer"
      >
        Contact support
      </a>
    </>
  );
}

ValidationStep.propTypes = {
  mode: PropTypes.string,
  onSwitchMode: PropTypes.func.isRequired,
  onContinue: PropTypes.func.isRequired,
  onProgress: PropTypes.func,
  authenticated: PropTypes.bool,
};
