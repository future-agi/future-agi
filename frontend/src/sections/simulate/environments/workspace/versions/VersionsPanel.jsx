import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Box,
  Collapse,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
  useMediaQuery,
} from "@mui/material";
import {
  VERSION_PIECES,
  isDiscarded,
  isVersioningDisabled,
  useEnvironmentVersions,
  useMoveDefault,
} from "src/api/simulate-environments/versions";
import MetricStrip from "src/components/metric-strip";
import { VERSIONS_COPY } from "../workspace.constants";
import { named } from "../agents/agentVersionStatus";
import HistoryEntry from "./HistoryEntry";
import { historyCard } from "./historyCard";
import HistorySkeleton from "./HistorySkeleton";
import UpstreamUpdateRow from "./UpstreamUpdateRow";
import ImportBenchmarkDialog from "../../benchmarks/ImportBenchmarkDialog";
import {
  HISTORY_KINDS,
  filterEntries,
  groupByDay,
  historyEntryId,
  timelineEntries,
} from "./historyTimeline";

const COPY = VERSIONS_COPY.history;
// The History tab: every agent, environment and scenario version as one
// timeline, newest first, without the discarded ones. A row opens what changed
// in that version.
export default function VersionsPanel({ env }) {
  const enabled = Boolean(env?.versioning?.enabled);
  const { data, isLoading, error } = useEnvironmentVersions(env?.id, {
    enabled,
  });
  // A link may name the kind to show (the version bar) or the version to open
  // (the unsaved-changes bar). It holds until the reader picks something, which
  // drops it from the URL so that following it again counts.
  const [params, setParams] = useSearchParams();
  const linkedKind = VERSION_PIECES.includes(params.get("kind"))
    ? params.get("kind")
    : null;
  const [linkedPiece, linkedId] = (
    (!linkedKind && params.get("version")) ||
    ""
  ).split(":");
  const [own, setOwn] = useState({ kind: null, picked: null });
  const [importUpdateOpen, setImportUpdateOpen] = useState(false);
  const picked = linkedId ? { piece: linkedPiece, id: linkedId } : own.picked;
  // Environment first, unless it has no versions and another kind does.
  const hasRows = (one) => data?.[one]?.some((v) => !isDiscarded(v));
  const startKind = hasRows("environment")
    ? "environment"
    : VERSION_PIECES.find(hasRows) ?? "environment";
  const kind =
    linkedKind ??
    (linkedId && VERSION_PIECES.includes(linkedPiece) ? linkedPiece : null) ??
    own.kind ??
    startKind;
  const choose = (next) => {
    setOwn({ kind, picked, ...next });
    if (params.has("version") || params.has("kind")) {
      const q = new URLSearchParams(params);
      q.delete("version");
      q.delete("kind");
      q.delete("against");
      setParams(q, { replace: true });
    }
  };
  // Held here so a refusal outlives the refresh that re-renders the row.
  const move = useMoveDefault(env?.id);
  const entries = useMemo(() => timelineEntries(data), [data]);
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const slide = {
    unmountOnExit: true,
    timeout: reduceMotion ? 0 : "auto",
  };

  // A row opens only when the reader or a link picks it, and only while the
  // version is still listed.
  const openKey =
    // A hand-edited link may name something that isn't a piece.
    VERSION_PIECES.includes(picked?.piece) &&
    data?.[picked.piece]?.some((v) => v.id === picked.id && !isDiscarded(v))
      ? `${picked.piece}:${picked.id}`
      : null;
  const linkedListed =
    Boolean(linkedId) && openKey === `${linkedPiece}:${linkedId}`;
  useEffect(() => {
    if (!linkedListed) return;
    document
      .getElementById(historyEntryId(`${linkedPiece}:${linkedId}`))
      ?.scrollIntoView?.({ block: "nearest" });
  }, [linkedListed, linkedPiece, linkedId]);

  const upstreamUpdate = data?.upstreamUpdate?.available
    ? data.upstreamUpdate
    : env?.upstreamUpdate?.available
      ? env.upstreamUpdate
      : null;

  const upstreamRow = upstreamUpdate ? (
    <>
      <UpstreamUpdateRow
        upstreamUpdate={upstreamUpdate}
        onImport={() => setImportUpdateOpen(true)}
      />
      {importUpdateOpen && (
        <ImportBenchmarkDialog
          open={importUpdateOpen}
          onClose={() => setImportUpdateOpen(false)}
          initialBenchmarkId={
            upstreamUpdate.benchmarkId || env?.benchmarkRelease?.benchmarkId
          }
          initialRevision={upstreamUpdate.upstreamRevision}
          supersedesEnvironmentId={env?.id}
        />
      )}
    </>
  ) : null;

  const frame = (children) => (
    <Stack spacing={2} sx={{ p: 3 }}>
      {children}
    </Stack>
  );

  if (!enabled) {
    return upstreamRow ? frame(upstreamRow) : null;
  }

  if (isLoading) {
    return (
      <>
        {upstreamRow && frame(upstreamRow)}
        <HistorySkeleton label={VERSIONS_COPY.loading} />
      </>
    );
  }
  if (isVersioningDisabled(error)) {
    return frame(
      <>
        {upstreamRow}
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {VERSIONS_COPY.disabled}
        </Typography>
      </>,
    );
  }
  // A failed refresh keeps the versions it already has.
  if (!data) {
    return frame(
      <>
        {upstreamRow}
        <Typography sx={{ typography: "s2", color: "status.danger.fg" }}>
          {VERSIONS_COPY.loadError}
        </Typography>
      </>,
    );
  }
  if (data.empty) {
    return frame(
      <>
        {upstreamRow}
        <Box
          sx={{
            border: "1px dashed",
            borderColor: "divider",
            borderRadius: "8px",
            p: 3,
          }}
        >
          <Typography sx={{ typography: "s1", fontWeight: 500 }}>
            {VERSIONS_COPY.empty.title}
          </Typography>
          <Typography
            sx={{ typography: "s2", color: "text.secondary", mt: 0.5 }}
          >
            {VERSIONS_COPY.empty.body}
          </Typography>
        </Box>
      </>,
    );
  }

  const pick = (entry, open) => {
    move.reset();
    choose({
      kind: entry.piece,
      picked: open ? { piece: entry.piece, id: entry.version.id } : null,
    });
  };

  const { tiles } = COPY;
  const envDefault = data.defaults.environment;
  const newerEnv = entries.some(
    (e) =>
      e.piece === "environment" &&
      e.badges.includes("latest") &&
      e.version.id !== envDefault?.id,
  );
  const groups = groupByDay(filterEntries(entries, kind));
  const suite = data.defaults.suite;
  const evaluations = env?.counts?.evaluations;

  return frame(
    <>
      {upstreamRow}
      <MetricStrip
        wrap
        size="sm"
        items={[
          {
            key: "environment",
            mono: true,
            label: tiles.environment,
            value: envDefault ? named(envDefault) : COPY.none,
            hint: envDefault && (newerEnv ? tiles.newer : tiles.inUse),
          },
          {
            key: "agent",
            mono: true,
            label: tiles.agent,
            value: data.defaults.agent ? named(data.defaults.agent) : COPY.none,
            hint: data.defaults.agent && tiles.agentSub,
          },
          {
            key: "scenarios",
            mono: true,
            label: tiles.scenarios,
            value: suite ? named(suite) : COPY.none,
            hint:
              suite?.scenarioCount != null &&
              tiles.scenariosSub(suite.scenarioCount),
          },
          {
            key: "evaluations",
            label: tiles.evaluations,
            // A lone dash when the environment doesn't say how many.
            value: evaluations ?? "—",
            hint: tiles.evaluationsSub,
          },
        ]}
      />
      <Box
        sx={{ ...historyCard, overflow: "hidden", bgcolor: "background.paper" }}
      >
        {/* The card's width depends on the chat panel, not the viewport, so
            the filter wraps under the text once the text would get narrow. */}
        <Stack
          direction="row"
          flexWrap="wrap"
          useFlexGap
          gap={2}
          alignItems="flex-start"
          justifyContent="space-between"
          sx={{ px: 2.5, py: 2 }}
        >
          <Box sx={{ flex: "1 1 280px", minWidth: 0 }}>
            <Typography sx={{ typography: "s1", fontWeight: 600 }}>
              {COPY.title}
            </Typography>
            <Typography
              sx={{ typography: "s3", color: "text.subtitle", mt: 0.5 }}
            >
              {COPY.subtitle}
            </Typography>
          </Box>
          <ToggleButtonGroup
            exclusive
            size="small"
            value={kind}
            // One kind is always picked; clicking it again keeps it.
            onChange={(_, next) => next && choose({ kind: next })}
            aria-label={COPY.filterLabel}
            sx={{ flexShrink: 0 }}
          >
            {HISTORY_KINDS.map((one) => (
              <ToggleButton key={one} value={one}>
                {COPY.filters[one]}
              </ToggleButton>
            ))}
          </ToggleButtonGroup>
        </Stack>
        {!hasRows(kind) && (
          <Typography
            sx={{
              typography: "s2",
              color: "text.subtitle",
              px: 2.5,
              py: 2,
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            {COPY.emptyKind[kind]}
          </Typography>
        )}
        {groups.map((group) => (
          <Collapse
            key={`${kind}:${group.key}`}
            in={group.entries.some((entry) => !entry.hidden)}
            {...slide}
          >
            <Typography
              sx={{
                typography: "s3",
                fontWeight: 600,
                color: "text.subtitle",
                px: 2.5,
                py: 0.75,
                bgcolor: "action.hover",
                borderTop: "1px solid",
                borderColor: "divider",
              }}
            >
              {group.label}
            </Typography>
            {group.entries.map((entry) => (
              <Collapse key={entry.key} in={!entry.hidden} {...slide}>
                <HistoryEntry
                  entry={entry}
                  envId={env.id}
                  move={move}
                  siblings={data[entry.piece]}
                  defaultId={data.defaults[entry.piece]?.id ?? null}
                  expanded={entry.key === openKey}
                  onToggle={() => pick(entry, entry.key !== openKey)}
                />
              </Collapse>
            ))}
          </Collapse>
        ))}
      </Box>
    </>,
  );
}

VersionsPanel.propTypes = {
  env: PropTypes.shape({
    id: PropTypes.string,
    versioning: PropTypes.shape({ enabled: PropTypes.bool }),
    counts: PropTypes.shape({ evaluations: PropTypes.number }),
    benchmarkRelease: PropTypes.shape({ benchmarkId: PropTypes.string }),
    upstreamUpdate: PropTypes.object,
  }).isRequired,
};
