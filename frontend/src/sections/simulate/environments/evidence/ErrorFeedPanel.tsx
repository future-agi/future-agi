import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Collapse,
  IconButton,
  Link,
  MenuItem,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import ListToolbar from "src/components/list-toolbar";
import StatusBadge from "src/components/status-badge";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { useDebounce } from "src/hooks/use-debounce";
import { paths } from "src/routes/paths";
import { fToNow } from "src/utils/format-time";
import { useAgentDetail } from "src/api/agents/agentDetail";
import {
  useErrorFeedEvidenceSources,
  useErrorFeedIssueSituations,
  type ErrorFeedIssueItem,
  type ErrorFeedSituation,
} from "src/api/simulate-environments/evidenceSources";
import type { EvidenceErrorFeedPickApi } from "src/generated/api-contracts/api.schemas";
import DraftSettings from "./DraftSettings";
import { NotLinkedProject, type AgentDetail } from "./ObservePanel";
import PanelFooter from "./PanelFooter";
import ProductionOffState from "./ProductionOffState";
import { ERROR_FEED_COPY, OBSERVE_COPY, isRequestTimeout } from "./reviewCopy";
import type {
  ErrorFeedPicks,
  ErrorFeedPreselect,
  SourcePanelProps,
} from "./sourcePanel";

const SEVERITIES = ["urgent", "high", "medium", "low"] as const;
const SEVERITY_ROLE: Record<string, "danger" | "warning" | "info" | "neutral"> =
  {
    urgent: "danger",
    critical: "danger",
    high: "danger",
    medium: "warning",
    low: "neutral",
  };
const UNIT_LABEL: Record<string, string> = {
  session: "Session",
  call: "Call",
  trace: "Trace",
};
const MONO = { fontFamily: "monospace", typography: "s3" };

interface PickEntry {
  clusterId: string;
  sourceId: string;
  unit: "session" | "call" | "trace";
}

const pickKey = (clusterId: string, sourceId: string) =>
  `${clusterId}:${sourceId}`;

function IssueSituationsBody({
  envId,
  issue,
  picked,
  onToggle,
  onLoaded,
}: {
  envId: string;
  issue: ErrorFeedIssueItem;
  picked: Record<string, PickEntry>;
  onToggle: (situation: ErrorFeedSituation) => void;
  onLoaded: (clusterId: string, situations: ErrorFeedSituation[]) => void;
}) {
  const query = useErrorFeedIssueSituations(envId, issue.cluster_id);
  const situations = useMemo(
    () => query.data?.situations ?? [],
    [query.data?.situations],
  );
  const reported = useRef(false);

  useEffect(() => {
    if (!query.isSuccess || reported.current) return;
    reported.current = true;
    onLoaded(issue.cluster_id, situations);
  }, [query.isSuccess, issue.cluster_id, situations, onLoaded]);

  if (query.isLoading)
    return <ContentSkeleton variant="rows" rows={3} sx={{ py: 1 }} />;
  if (query.error || (query.isPaused && !query.data))
    return (
      <Stack direction="row" spacing={1} alignItems="center" sx={{ py: 1 }}>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {ERROR_FEED_COPY.situationsError}
        </Typography>
        <Button variant="outlined" size="small" onClick={() => query.refetch()}>
          Retry
        </Button>
      </Stack>
    );

  return (
    <Stack
      spacing={1}
      sx={{ py: 1.5, pl: 4, pr: 2 }}
      data-testid={`error-feed-situations-${issue.cluster_id}`}
    >
      {issue.description &&
      !(
        situations.length === 1 &&
        situations[0].summary?.trim() === issue.description.trim()
      ) ? (
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {issue.description}
        </Typography>
      ) : null}
      {situations.length ? (
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            overflow: "hidden",
            bgcolor: "background.paper",
          }}
        >
          {situations.map((sit, index) => {
            const key = pickKey(issue.cluster_id, sit.source_id);
            const checked = Boolean(picked[key]);
            const blocked = sit.already_added || sit.already_drafted;
            return (
              <Stack
                key={sit.id}
                direction="row"
                alignItems="center"
                spacing={1.25}
                sx={{
                  px: 1.25,
                  py: 0.75,
                  borderTop: index ? "1px solid" : "none",
                  borderColor: "divider",
                }}
                data-testid={`error-feed-situation-${sit.source_id}`}
              >
                <Checkbox
                  size="small"
                  checked={blocked ? false : checked}
                  disabled={blocked}
                  onChange={() => onToggle(sit)}
                  inputProps={{
                    "aria-label": `Pick situation ${sit.source_id.slice(0, 8)}`,
                  }}
                />
                <Box sx={{ flex: 1, minWidth: 0 }}>
                  <Typography
                    noWrap
                    sx={{
                      typography: "s1",
                      color: blocked ? "text.disabled" : "text.primary",
                    }}
                  >
                    {sit.summary ||
                      `${UNIT_LABEL[sit.unit] ?? "Trace"} ${sit.source_id.slice(0, 8)}`}
                  </Typography>
                  <Typography noWrap sx={{ ...MONO, color: "text.tertiary" }}>
                    {`${UNIT_LABEL[sit.unit] ?? sit.unit} ${sit.source_id.slice(0, 8)}`}
                    {sit.started_at ? ` · ${fToNow(sit.started_at)}` : ""}
                  </Typography>
                </Box>
                {sit.already_added ? (
                  <StatusBadge
                    role="success"
                    label={OBSERVE_COPY.alreadyAdded}
                    size="sm"
                  />
                ) : sit.already_drafted ? (
                  <StatusBadge
                    role="info"
                    label={OBSERVE_COPY.alreadyDrafted}
                    size="sm"
                  />
                ) : null}
              </Stack>
            );
          })}
        </Box>
      ) : (
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          No sample traces recorded for this issue yet.
        </Typography>
      )}
      <Box>
        <Link
          href={paths.dashboard.errorFeed.detail(issue.cluster_id)}
          target="_blank"
          rel="noopener noreferrer"
          underline="always"
          sx={{ typography: "s3" }}
        >
          {ERROR_FEED_COPY.openInFeed(issue.cluster_id)}
        </Link>
      </Box>
    </Stack>
  );
}

// Flow A: "From an Error Feed issue" inside the Add scenarios drawer.
// Lists open issues for the environment's agent's linked Observe project,
// expands each issue's representative situations lazily (0 LLM calls), and
// hands the picked situations to the shared DraftSettings step.
export default function ErrorFeedPanel({
  env,
  preselected,
  allowProductionScenarios = true,
  onCreated,
  onSelectSource,
  onClose,
  footer,
}: SourcePanelProps<ErrorFeedPreselect>) {
  const errorFeedFeature = useFeatureAllowed(CAPABILITY.ERROR_FEED);
  const agentId = env.testSubject?.id ?? null;
  const [search, setSearch] = useState("");
  const debouncedSearch = useDebounce(search.trim(), 300) as string;
  const [severity, setSeverity] = useState("all");
  const [expanded, setExpanded] = useState<Set<string>>(() =>
    preselected?.clusterId ? new Set([preselected.clusterId]) : new Set(),
  );
  const [picked, setPicked] = useState<Record<string, PickEntry>>({});
  const [loadedByCluster, setLoadedByCluster] = useState<
    Record<string, ErrorFeedSituation[]>
  >({});
  const pendingSelectClusters = useRef<Set<string>>(
    new Set(preselected?.clusterId ? [preselected.clusterId] : []),
  );
  const [settings, setSettings] = useState(false);

  const canQuery =
    allowProductionScenarios && errorFeedFeature.allowed && Boolean(agentId);
  const issuesQuery = useErrorFeedEvidenceSources(env.id, {
    search: debouncedSearch,
    severity: severity === "all" ? "" : severity,
    enabled: canQuery,
  });
  const needAgentDetail =
    canQuery && issuesQuery.isSuccess && !issuesQuery.data?.linked;
  const agentQuery = useAgentDetail(needAgentDetail ? agentId : null);

  const handleLoaded = useMemo(
    () => (clusterId: string, situations: ErrorFeedSituation[]) => {
      setLoadedByCluster((prev) => ({ ...prev, [clusterId]: situations }));
      if (pendingSelectClusters.current.has(clusterId)) {
        pendingSelectClusters.current.delete(clusterId);
        const open = situations.filter(
          (sit) => !sit.already_added && !sit.already_drafted,
        );
        if (open.length) {
          setPicked((prev) => {
            const next = { ...prev };
            open.forEach((sit) => {
              next[pickKey(clusterId, sit.source_id)] = {
                clusterId,
                sourceId: sit.source_id,
                unit: sit.unit,
              };
            });
            return next;
          });
        }
      }
    },
    [],
  );

  if (!allowProductionScenarios)
    return (
      <ProductionOffState
        envId={env.id}
        onSelectSource={onSelectSource}
        onClose={onClose}
      />
    );

  if (!errorFeedFeature.allowed)
    return (
      <Box sx={{ p: 2.5 }} data-testid="error-feed-unavailable">
        <EmptyState
          variant="no-results"
          icon="solar:bug-linear"
          title={ERROR_FEED_COPY.unavailableTitle}
          description={ERROR_FEED_COPY.unavailableBody}
          action={
            <Button
              size="small"
              variant="outlined"
              onClick={() => onSelectSource("failing")}
            >
              From failing cases
            </Button>
          }
        />
      </Box>
    );

  if (!agentId)
    return (
      <Box sx={{ p: 2.5 }}>
        <EmptyState
          variant="no-results"
          icon="solar:server-linear"
          title={OBSERVE_COPY.noAgentTitle}
          description={OBSERVE_COPY.noAgentBody}
          action={
            <Button
              size="small"
              variant="outlined"
              onClick={() => onSelectSource("failing")}
            >
              From failing cases
            </Button>
          }
        />
      </Box>
    );

  if (issuesQuery.isLoading && !issuesQuery.data)
    return (
      <Box sx={{ p: 2.5 }}>
        <ContentSkeleton variant="rows" rows={5} />
      </Box>
    );

  if (
    issuesQuery.error ||
    (issuesQuery.isPaused &&
      (!issuesQuery.data || issuesQuery.isPlaceholderData))
  )
    return (
      <Box sx={{ p: 2.5 }}>
        <ErrorState
          title={ERROR_FEED_COPY.loadError}
          detail={
            isRequestTimeout(issuesQuery.error)
              ? ERROR_FEED_COPY.timeoutDetail
              : undefined
          }
          onRetry={() => issuesQuery.refetch()}
        />
      </Box>
    );

  const data = issuesQuery.data;
  if (!data?.linked || !data.project) {
    if (agentQuery.isLoading)
      return (
        <Box sx={{ p: 2.5 }}>
          <ContentSkeleton variant="rows" rows={4} />
        </Box>
      );
    if (agentQuery.data)
      return (
        <NotLinkedProject
          agent={agentQuery.data as AgentDetail}
          onLinked={() => issuesQuery.refetch()}
        />
      );
    return (
      <Box sx={{ p: 2.5 }}>
        <ErrorState
          title={ERROR_FEED_COPY.loadError}
          onRetry={() => {
            agentQuery.refetch();
            issuesQuery.refetch();
          }}
        />
      </Box>
    );
  }

  const project = data.project;
  const items = data.items ?? [];
  const entries = Object.values(picked);
  const selectedIssueIds = [
    ...new Set(entries.map((entry) => entry.clusterId)),
  ];

  const toggleExpand = (clusterId: string) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(clusterId)) next.delete(clusterId);
      else next.add(clusterId);
      return next;
    });

  const toggleSituation = (clusterId: string, sit: ErrorFeedSituation) =>
    setPicked((prev) => {
      const key = pickKey(clusterId, sit.source_id);
      const next = { ...prev };
      if (next[key]) delete next[key];
      else
        next[key] = {
          clusterId,
          sourceId: sit.source_id,
          unit: sit.unit,
        };
      return next;
    });

  const toggleIssue = (issue: ErrorFeedIssueItem) => {
    const clusterId = issue.cluster_id;
    const loaded = loadedByCluster[clusterId];
    if (!loaded) {
      pendingSelectClusters.current.add(clusterId);
      setExpanded((prev) => new Set(prev).add(clusterId));
      return;
    }
    const open = loaded.filter(
      (sit) => !sit.already_added && !sit.already_drafted,
    );
    const allOpenPicked =
      open.length > 0 &&
      open.every((sit) => Boolean(picked[pickKey(clusterId, sit.source_id)]));
    setPicked((prev) => {
      const next = { ...prev };
      if (allOpenPicked) {
        open.forEach((sit) => {
          delete next[pickKey(clusterId, sit.source_id)];
        });
      } else {
        open.forEach((sit) => {
          next[pickKey(clusterId, sit.source_id)] = {
            clusterId,
            sourceId: sit.source_id,
            unit: sit.unit,
          };
        });
      }
      return next;
    });
  };

  const draftPicks: ErrorFeedPicks = {
    count: entries.length,
    projectId: project.id,
    projectName: project.name,
    picks: entries.map(
      (entry): EvidenceErrorFeedPickApi => ({
        cluster_id: entry.clusterId,
        source_id: entry.sourceId,
        unit: entry.unit,
      }),
    ),
    issueIds: selectedIssueIds,
  };

  if (settings && entries.length > 0) {
    return (
      <DraftSettings
        env={env}
        allowProductionScenarios={allowProductionScenarios}
        kind="error_feed"
        picks={draftPicks}
        onCreated={onCreated}
        onBack={() => setSettings(false)}
        footer={footer}
      />
    );
  }

  return (
    <Stack data-testid="error-feed-panel">
      <Box sx={{ px: 2, pt: 2 }}>
        <Typography sx={{ typography: "m3", fontWeight: "fontWeightMedium" }}>
          {ERROR_FEED_COPY.title}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {ERROR_FEED_COPY.subtitle(project.name)}
        </Typography>
        <ListToolbar sx={{ flexWrap: "wrap", rowGap: 1 }}>
          <FormSearchField
            searchQuery={search}
            onChange={(event: { target: { value: string } }) =>
              setSearch(event.target.value)
            }
            placeholder={ERROR_FEED_COPY.search}
            inputProps={{
              "aria-label": ERROR_FEED_COPY.search,
              maxLength: 200,
            }}
            sx={{ flex: 1, minWidth: 220, maxWidth: 360 }}
          />
          <TextField
            select
            size="small"
            value={severity}
            onChange={(event) => setSeverity(event.target.value)}
            SelectProps={{
              inputProps: { "aria-label": "Filter by severity" },
            }}
            sx={{ minWidth: 150 }}
          >
            <MenuItem value="all">{ERROR_FEED_COPY.anySeverity}</MenuItem>
            {SEVERITIES.map((sev) => (
              <MenuItem key={sev} value={sev}>
                {sev.charAt(0).toUpperCase() + sev.slice(1)}
              </MenuItem>
            ))}
          </TextField>
        </ListToolbar>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ py: 0.75 }}
        >
          <Typography
            sx={{ typography: "s3", color: "text.secondary", flex: 1 }}
          >
            {`${data.total.toLocaleString("en-US")} open ${data.total === 1 ? "issue" : "issues"}`}
            {entries.length > 0
              ? ` · ${entries.length} ${entries.length === 1 ? "situation" : "situations"} picked across ${selectedIssueIds.length} ${selectedIssueIds.length === 1 ? "issue" : "issues"}`
              : ""}
          </Typography>
          {entries.length > 0 ? (
            <Button size="small" onClick={() => setPicked({})}>
              {ERROR_FEED_COPY.clear}
            </Button>
          ) : null}
        </Stack>
        <Alert severity="info" sx={{ mb: 1.5 }}>
          {ERROR_FEED_COPY.reproduceNote}
        </Alert>
      </Box>

      <Box sx={{ px: 2, maxHeight: 420, overflow: "auto" }}>
        {!items.length ? (
          <EmptyState
            variant="no-results"
            icon="solar:bug-linear"
            title={
              debouncedSearch || severity !== "all"
                ? ERROR_FEED_COPY.noMatch
                : ERROR_FEED_COPY.emptyTitle
            }
            description={
              debouncedSearch || severity !== "all"
                ? undefined
                : ERROR_FEED_COPY.emptyBody(project.name)
            }
          />
        ) : (
          <Table size="small" data-testid="error-feed-rows">
            <TableHead>
              <TableRow>
                <TableCell padding="checkbox" />
                <TableCell>Issue</TableCell>
                <TableCell>Severity</TableCell>
                <TableCell align="right">Traces</TableCell>
                <TableCell>Last seen</TableCell>
                <TableCell padding="checkbox" />
              </TableRow>
            </TableHead>
            <TableBody>
              {items.map((issue) => {
                const isOpen = expanded.has(issue.cluster_id);
                const loaded = loadedByCluster[issue.cluster_id];
                const openSits = (loaded ?? []).filter(
                  (sit) => !sit.already_added && !sit.already_drafted,
                );
                const pickedHere = entries.filter(
                  (entry) => entry.clusterId === issue.cluster_id,
                ).length;
                const allOpenPicked =
                  loaded != null &&
                  openSits.length > 0 &&
                  pickedHere === openSits.length;
                const somePicked = pickedHere > 0 && !allOpenPicked;
                const sev = (issue.severity || "low").toLowerCase();

                return (
                  <Fragment key={issue.cluster_id}>
                    <TableRow
                      hover
                      sx={{ cursor: "pointer" }}
                      onClick={() => toggleExpand(issue.cluster_id)}
                      data-testid={`error-feed-row-${issue.cluster_id}`}
                    >
                      <TableCell
                        padding="checkbox"
                        onClick={(event) => event.stopPropagation()}
                      >
                        <Checkbox
                          size="small"
                          checked={allOpenPicked}
                          indeterminate={somePicked}
                          disabled={loaded != null && openSits.length === 0}
                          onChange={() => toggleIssue(issue)}
                          inputProps={{
                            "aria-label": `Select issue ${issue.cluster_id}`,
                          }}
                        />
                      </TableCell>
                      <TableCell sx={{ maxWidth: 380 }}>
                        <Typography
                          noWrap
                          sx={{ typography: "s1", fontWeight: 500 }}
                        >
                          {issue.title || issue.cluster_id}
                        </Typography>
                        <Stack
                          direction="row"
                          spacing={0.75}
                          alignItems="center"
                          flexWrap="wrap"
                        >
                          <Typography sx={{ ...MONO, color: "text.tertiary" }}>
                            {issue.cluster_id}
                          </Typography>
                          {issue.situations_count > 0 ? (
                            <Typography
                              sx={{ typography: "s3", color: "text.tertiary" }}
                            >
                              {`· ${issue.situations_count} ${issue.situations_count === 1 ? "situation" : "situations"}`}
                            </Typography>
                          ) : null}
                          {issue.added_count > 0 ? (
                            <Typography
                              sx={{ typography: "s3", color: "text.tertiary" }}
                            >
                              {`· ${issue.added_count} added`}
                            </Typography>
                          ) : null}
                          {issue.drafted_count > 0 ? (
                            <Typography
                              sx={{ typography: "s3", color: "text.tertiary" }}
                            >
                              {`· ${issue.drafted_count} drafted`}
                            </Typography>
                          ) : null}
                        </Stack>
                      </TableCell>
                      <TableCell sx={{ whiteSpace: "nowrap" }}>
                        <StatusBadge
                          role={SEVERITY_ROLE[sev] ?? "neutral"}
                          label={sev.charAt(0).toUpperCase() + sev.slice(1)}
                          size="sm"
                        />
                      </TableCell>
                      <TableCell
                        align="right"
                        sx={{
                          whiteSpace: "nowrap",
                          fontVariantNumeric: "tabular-nums",
                        }}
                      >
                        {issue.unique_traces.toLocaleString("en-US")}
                      </TableCell>
                      <TableCell
                        sx={{ whiteSpace: "nowrap", color: "text.tertiary" }}
                      >
                        {issue.last_seen ? fToNow(issue.last_seen) : "—"}
                      </TableCell>
                      <TableCell padding="checkbox" align="right">
                        <IconButton
                          size="small"
                          aria-expanded={isOpen}
                          aria-label={`${isOpen ? "Hide" : "Show"} situations for ${issue.cluster_id}`}
                          onClick={(event) => {
                            event.stopPropagation();
                            toggleExpand(issue.cluster_id);
                          }}
                        >
                          <Iconify
                            icon={
                              isOpen
                                ? "solar:alt-arrow-up-linear"
                                : "solar:alt-arrow-down-linear"
                            }
                            width={14}
                          />
                        </IconButton>
                      </TableCell>
                    </TableRow>
                    {isOpen ? (
                      <TableRow>
                        <TableCell colSpan={6} sx={{ py: 0 }}>
                          <Collapse in>
                            <IssueSituationsBody
                              envId={env.id}
                              issue={issue}
                              picked={picked}
                              onToggle={(sit) =>
                                toggleSituation(issue.cluster_id, sit)
                              }
                              onLoaded={handleLoaded}
                            />
                          </Collapse>
                        </TableCell>
                      </TableRow>
                    ) : null}
                  </Fragment>
                );
              })}
            </TableBody>
          </Table>
        )}
      </Box>

      <PanelFooter slot={footer}>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!entries.length}
          onClick={() => setSettings(true)}
        >
          {ERROR_FEED_COPY.continueWith(entries.length)}
        </Button>
      </PanelFooter>
    </Stack>
  );
}
