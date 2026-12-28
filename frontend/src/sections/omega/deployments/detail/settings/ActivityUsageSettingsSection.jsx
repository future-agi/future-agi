import React, { useEffect, useReducer, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import MenuItem from "@mui/material/MenuItem";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { useDeploymentsApi } from "../../api/DeploymentsApiContext";
import { newIdempotencyKey } from "../../api/idempotency";
import { isBusy } from "../../lib/format";
import {
  FeedbackBanners,
  MONO_FONT,
  SettingsCard,
  Unread,
  errorText,
  formatUsdMicros,
  isFeatureUnavailable,
} from "./SettingsPrimitives";

function ActivityEventsCard({ deployment }) {
  const api = useDeploymentsApi();
  const [events, setEvents] = useState(null);
  const [verified, setVerified] = useState(null);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState("");
  const [tries, readAgain] = useReducer((n) => n + 1, 0);

  useEffect(() => {
    let cancelled = false;
    if (typeof api?.getActivityEvents !== "function") return undefined;
    setError("");
    api
      .getActivityEvents(deployment.id)
      .then((res) => {
        if (cancelled) return;
        setEvents(Array.isArray(res?.events) ? res.events : []);
        setVerified(res?.verified ?? null);
      })
      .catch((err) => {
        if (cancelled) return;
        if (isFeatureUnavailable(err)) setUnavailable(true);
        else setError(errorText(err, "Failed to load activity log."));
      });
    return () => {
      cancelled = true;
    };
  }, [api, deployment.id, tries]);

  return (
    <SettingsCard
      title="Audit activity"
      description="Append-only deployment audit events including setting edits, rollouts, and key operations."
      action={
        verified !== null ? (
          <Chip
            size="small"
            variant="outlined"
            color={verified ? "success" : "warning"}
            label={verified ? "Chain verified" : "Chain unverified"}
          />
        ) : null
      }
      testId="settings-activity-events"
    >
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          This server keeps no activity log.
        </Typography>
      ) : !events ? (
        <Unread error={error} />
      ) : events.length === 0 ? (
        <Typography typography="s2" color="text.secondary">
          No audit events recorded yet.
        </Typography>
      ) : (
        <Box sx={{ overflowX: "auto" }}>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell>Time</TableCell>
                <TableCell>Action</TableCell>
                <TableCell>Actor</TableCell>
                <TableCell>Revision</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {events.slice(-25).reverse().map((ev, idx) => (
                <TableRow key={ev.id || `${ev.at}-${idx}`}>
                  <TableCell sx={{ fontFamily: MONO_FONT, fontSize: 12 }}>
                    {ev.at || "—"}
                  </TableCell>
                  <TableCell sx={{ fontFamily: MONO_FONT, fontSize: 12 }}>
                    {ev.action || "—"}
                  </TableCell>
                  <TableCell>{ev.actorDisplayName || ev.actor || "—"}</TableCell>
                  <TableCell>{ev.revision ?? "—"}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </Box>
      )}
      <FeedbackBanners
        error={error}
        onRefresh={readAgain}
        testIdPrefix="activity-events"
      />
    </SettingsCard>
  );
}

ActivityEventsCard.propTypes = {
  deployment: PropTypes.object.isRequired,
};

/** The app's own counts. Runs that reported none did not use 0 tokens. */
function tokensText({ totalTokens, runsReporting, runsReportingNone }) {
  const sum = totalTokens.toLocaleString();
  if (!(runsReportingNone > 0)) return sum;
  if (!(runsReporting > 0)) return "not reported";
  return `${sum} (not reported by ${runsReportingNone.toLocaleString()} of ${(runsReporting + runsReportingNone).toLocaleString()} runs)`;
}

function UsageAndMetricsCard({ deployment }) {
  const api = useDeploymentsApi();
  const [days, setDays] = useState("30");
  const [usage, setUsage] = useState(null);
  const [metrics, setMetrics] = useState(null);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState("");
  const [tries, readAgain] = useReducer((n) => n + 1, 0);

  useEffect(() => {
    let cancelled = false;
    const now = Date.now();
    const from = new Date(now - Number(days) * 86_400_000).toISOString();
    const to = new Date(now).toISOString();
    // The numbers of another window are not those of this one.
    setUsage(null);
    setUnavailable(false);
    setError("");
    Promise.all([
      typeof api?.getUsage === "function"
        ? api.getUsage(deployment.id, { from, to }).catch((err) => {
            if (cancelled) return null;
            if (isFeatureUnavailable(err)) setUnavailable(true);
            else setError(errorText(err, "Failed to load the usage."));
            return null;
          })
        : Promise.resolve(null),
      typeof api?.getMetrics === "function"
        ? api.getMetrics(deployment.id, { minutes: 60 }).catch(() => null)
        : Promise.resolve(null),
    ]).then(([u, m]) => {
      if (cancelled) return;
      setUsage(u);
      setMetrics(m);
    });
    return () => {
      cancelled = true;
    };
  }, [api, days, deployment.id, tries]);

  return (
    <SettingsCard
      title="Usage & endpoint metrics"
      description="Run totals, reported token counts, model spend, and recent call metrics."
      action={
        <TextField
          select
          size="small"
          label="Window"
          value={days}
          onChange={(e) => setDays(e.target.value)}
          inputProps={{ "data-testid": "usage-window-select" }}
        >
          <MenuItem value="7">Last 7 days</MenuItem>
          <MenuItem value="30">Last 30 days</MenuItem>
          <MenuItem value="90">Last 90 days</MenuItem>
        </TextField>
      }
      testId="settings-usage-metrics"
    >
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          Usage summaries are not enabled on this server.
        </Typography>
      ) : !usage ? (
        <Unread error={error} />
      ) : (
        <Box sx={{ display: "flex", gap: 1.5, flexWrap: "wrap" }}>
          {/* Only numbers that the server gave. */}
          {[
            ["Runs", usage.runs?.total],
            ["Succeeded", usage.runs?.succeeded],
            ["Failed", usage.runs?.failed],
          ].map(([label, count]) => (
            <Chip
              key={label}
              size="small"
              variant="outlined"
              label={`${label}: ${count ?? "not known"}`}
            />
          ))}
          {usage?.reported?.totalTokens !== undefined ? (
            <Chip
              size="small"
              variant="outlined"
              label={`Tokens: ${tokensText(usage.reported)}`}
            />
          ) : null}
          {usage?.modelSpend?.state === "ok" &&
          usage?.modelSpend?.spentMicros !== undefined ? (
            <Chip
              size="small"
              variant="outlined"
              label={`Model spend: ${formatUsdMicros(usage.modelSpend.spentMicros)}`}
            />
          ) : null}
          {Array.isArray(metrics?.minutes) ? (
            <Chip
              size="small"
              variant="outlined"
              label={`Metric buckets (60m): ${metrics.minutes.length}`}
            />
          ) : null}
        </Box>
      )}
      <FeedbackBanners
        error={error}
        onRefresh={readAgain}
        testIdPrefix="usage"
      />
    </SettingsCard>
  );
}

UsageAndMetricsCard.propTypes = {
  deployment: PropTypes.object.isRequired,
};

function RevisionUtilitiesCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const liveRev = deployment.liveRevision;
  const [sbomFormat, setSbomFormat] = useState("cyclonedx");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const handleRebuild = async () => {
    if (!liveRev || typeof api?.rebuildRevision !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.rebuildRevision(
        deployment.id,
        liveRev,
        { expectedRevision: liveRev },
        { idempotencyKey: newIdempotencyKey("rebuild") },
      );
      setNotice(`Started rebuild of revision ${liveRev} on the latest base image.`);
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to start revision rebuild."));
    } finally {
      setPending(false);
    }
  };

  const handleFetchSbom = async () => {
    if (!liveRev || typeof api?.getRevisionSbom !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      const doc = await api.getRevisionSbom(deployment.id, liveRev, {
        format: sbomFormat,
      });
      const blob = new Blob([JSON.stringify(doc, null, 2)], {
        type: "application/json",
      });
      if (typeof URL?.createObjectURL === "function") {
        const href = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = href;
        link.download = `${deployment.id}-r${liveRev}.${sbomFormat}.json`;
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL?.(href), 30_000);
      }
      setNotice(`Downloaded ${sbomFormat} SBOM for revision ${liveRev}.`);
    } catch (err) {
      setError(errorText(err, "Failed to download revision SBOM."));
    } finally {
      setPending(false);
    }
  };

  return (
    <SettingsCard
      title="Revision maintenance & SBOM"
      description="Rebuild the serving revision on the latest base image or export its software bill of materials."
      testId="settings-revision-utilities"
    >
      {!liveRev ? (
        <Typography typography="s2" color="text.secondary">
          No live revision to rebuild or export.
        </Typography>
      ) : (
        <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center" }}>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={!canManage || pending || isBusy(deployment.status)}
            onClick={handleRebuild}
            data-testid="revision-rebuild-btn"
          >
            {pending ? "Working…" : `Rebuild revision ${liveRev}`}
          </Button>
          <TextField
            select
            size="small"
            label="SBOM format"
            value={sbomFormat}
            onChange={(e) => setSbomFormat(e.target.value)}
            disabled={pending}
            inputProps={{ "data-testid": "sbom-format-select" }}
          >
            <MenuItem value="cyclonedx">CycloneDX format</MenuItem>
            <MenuItem value="spdx">SPDX format</MenuItem>
          </TextField>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={pending}
            onClick={handleFetchSbom}
            data-testid="revision-sbom-btn"
          >
            Download SBOM
          </Button>
        </Box>
      )}
      <FeedbackBanners error={error} notice={notice} testIdPrefix="revision-utils" />
    </SettingsCard>
  );
}

RevisionUtilitiesCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

export default function ActivityUsageSettingsSection({
  deployment,
  canManage,
  onUpdated,
}) {
  return (
    <Box
      data-testid="settings-section-activity"
      sx={{ display: "flex", flexDirection: "column", gap: 2 }}
    >
      <UsageAndMetricsCard deployment={deployment} />
      <ActivityEventsCard deployment={deployment} />
      <RevisionUtilitiesCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
    </Box>
  );
}

ActivityUsageSettingsSection.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};
