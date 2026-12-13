import { Fragment, useEffect, useMemo, useState } from "react";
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
import { paths } from "src/routes/paths";
import {
  useFailingCaseEvidenceSources,
  type FailingCaseRow,
  type FailingCaseRun,
} from "src/api/simulate-environments/evidenceSources";
import DraftSettings from "./DraftSettings";
import PanelFooter from "./PanelFooter";
import {
  FAILING_CASES_COPY,
  OBSERVE_COPY,
  isRequestTimeout,
} from "./reviewCopy";
import type {
  FailingCasePicks,
  FailingCasePreselect,
  SourcePanelProps,
} from "./sourcePanel";

const MONO = { fontFamily: "monospace", typography: "s3" };

const runOptionLabel = (run: FailingCaseRun) => {
  const version = run.agent_version?.version_number
    ? ` · v${run.agent_version.version_number}`
    : "";
  const rate =
    typeof run.pass_rate === "number"
      ? ` · ${Math.round(run.pass_rate)}% passed`
      : "";
  return `Run #${run.run_number}${version}${rate} · ${run.outcome_failed} failing`;
};

// Flow B: "From failing cases" inside the Add scenarios drawer.
// Always available regardless of workspace allow_production_scenarios, because
// failing cases come from this environment's own simulation runs.
export default function FailingCasesPanel({
  env,
  preselected,
  onCreated,
  footer,
}: SourcePanelProps<FailingCasePreselect>) {
  const [selectedRunId, setSelectedRunId] = useState<string | null>(
    preselected?.runId ?? null,
  );
  const [search, setSearch] = useState("");
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [expanded, setExpanded] = useState<string | null>(null);
  const [settings, setSettings] = useState(false);

  const query = useFailingCaseEvidenceSources(env.id, {
    runId: selectedRunId,
  });

  const data = query.data;
  const runs = useMemo(() => data?.runs ?? [], [data]);
  const cases = useMemo(() => data?.cases ?? [], [data]);
  const selectedInRuns =
    selectedRunId != null &&
    runs.some((run) => run.test_execution_id === selectedRunId);
  const activeRunId =
    (selectedInRuns ? selectedRunId : null) ||
    data?.selected_run_id ||
    runs[0]?.test_execution_id ||
    "";
  const activeRun =
    runs.find((run) => run.test_execution_id === activeRunId) ??
    runs[0] ??
    null;

  // Clear stale picks when switching runs.
  useEffect(() => {
    setPicked(new Set());
    setExpanded(null);
  }, [activeRunId]);

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return cases;
    return cases.filter((row) =>
      `${row.scenario} ${row.scenario_key} ${row.failure_context?.primary_failure_name ?? ""}`
        .toLowerCase()
        .includes(q),
    );
  }, [cases, search]);

  const allOpenCases = useMemo(
    () => cases.filter((row) => !row.already_added && !row.already_drafted),
    [cases],
  );
  const openRows = useMemo(
    () => filtered.filter((row) => !row.already_added && !row.already_drafted),
    [filtered],
  );
  const chosenRows = useMemo(
    () => allOpenCases.filter((row) => picked.has(row.scenario_key)),
    [allOpenCases, picked],
  );

  const switchingRun = query.isFetching && query.isPlaceholderData;

  if (query.isLoading && !data)
    return (
      <Box sx={{ p: 2.5 }}>
        <ContentSkeleton variant="rows" rows={5} />
      </Box>
    );

  if (query.error || (query.isPaused && (!data || query.isPlaceholderData)))
    return (
      <Box sx={{ p: 2.5 }}>
        <ErrorState
          title={FAILING_CASES_COPY.loadError}
          detail={
            isRequestTimeout(query.error)
              ? FAILING_CASES_COPY.timeoutDetail
              : undefined
          }
          onRetry={() => query.refetch()}
        />
      </Box>
    );

  if (!runs.length)
    return (
      <Box sx={{ p: 2.5 }} data-testid="failing-cases-no-runs">
        <EmptyState
          variant="no-results"
          icon="solar:play-circle-linear"
          title={FAILING_CASES_COPY.noRunsTitle}
          description={FAILING_CASES_COPY.noRunsBody}
        />
      </Box>
    );

  if (settings && activeRun && chosenRows.length > 0) {
    const draftPicks: FailingCasePicks = {
      count: chosenRows.length,
      runId: activeRun.test_execution_id,
      runNumber: activeRun.run_number,
      scenarioKeys: chosenRows.map((row) => row.scenario_key),
      scenarioNames: chosenRows.map((row) => row.scenario),
    };
    return (
      <DraftSettings
        env={env}
        kind="failing_case"
        picks={draftPicks}
        onCreated={onCreated}
        onBack={() => setSettings(false)}
        footer={footer}
      />
    );
  }

  const failedCount = filtered.filter((row) => row.verdict === "failed").length;
  const flakyCount = filtered.filter((row) => row.verdict === "flaky").length;
  const allOpenPicked =
    openRows.length > 0 &&
    openRows.every((row) => picked.has(row.scenario_key));

  const toggle = (key: string) =>
    setPicked((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });

  const runHref =
    activeRun?.run_test_id && activeRun?.test_execution_id
      ? paths.dashboard.simulate.environments.execution(
          env.id,
          activeRun.run_test_id,
          activeRun.test_execution_id,
        )
      : null;

  return (
    <Stack data-testid="failing-cases-panel">
      <Box sx={{ px: 2, pt: 2 }}>
        <Typography sx={{ typography: "m3", fontWeight: "fontWeightMedium" }}>
          {FAILING_CASES_COPY.title}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {FAILING_CASES_COPY.subtitle}
        </Typography>
        <ListToolbar sx={{ flexWrap: "wrap", rowGap: 1 }}>
          <FormSearchField
            searchQuery={search}
            onChange={(event: { target: { value: string } }) =>
              setSearch(event.target.value)
            }
            placeholder={FAILING_CASES_COPY.search}
            inputProps={{
              "aria-label": FAILING_CASES_COPY.search,
              maxLength: 200,
            }}
            sx={{ flex: 1, minWidth: 220, maxWidth: 340 }}
          />
          <TextField
            select
            size="small"
            value={activeRun?.test_execution_id ?? ""}
            onChange={(event) => setSelectedRunId(event.target.value)}
            SelectProps={{
              inputProps: { "aria-label": "Select simulation run" },
            }}
            sx={{ minWidth: 240 }}
          >
            {runs.map((run) => (
              <MenuItem
                key={run.test_execution_id}
                value={run.test_execution_id}
              >
                {runOptionLabel(run)}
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
            {switchingRun
              ? FAILING_CASES_COPY.loadingCases
              : `${filtered.length} failing ${filtered.length === 1 ? "case" : "cases"}${
                  filtered.length > 0
                    ? ` · ${failedCount} failed, ${flakyCount} flaky`
                    : ""
                }${chosenRows.length > 0 ? ` · ${chosenRows.length} picked` : ""}`}
          </Typography>
          <Button
            size="small"
            disabled={switchingRun || !openRows.length || allOpenPicked}
            onClick={() =>
              setPicked(new Set(openRows.map((row) => row.scenario_key)))
            }
          >
            {FAILING_CASES_COPY.selectAll}
          </Button>
          {chosenRows.length > 0 ? (
            <Button size="small" onClick={() => setPicked(new Set())}>
              {FAILING_CASES_COPY.clear}
            </Button>
          ) : null}
        </Stack>
        <Alert severity="info" sx={{ mb: 1.5 }}>
          {FAILING_CASES_COPY.variationNote}
        </Alert>
      </Box>

      <Box sx={{ px: 2, maxHeight: 420, overflow: "auto" }}>
        {switchingRun ? (
          <ContentSkeleton variant="rows" rows={5} />
        ) : !cases.length ? (
          <EmptyState
            variant="no-results"
            icon="solar:check-circle-linear"
            title={FAILING_CASES_COPY.noFailuresTitle}
            description={FAILING_CASES_COPY.noFailuresBody}
          />
        ) : !filtered.length ? (
          <EmptyState
            variant="no-results"
            icon="solar:magnifer-linear"
            title={FAILING_CASES_COPY.noMatch}
          />
        ) : (
          <Table size="small" data-testid="failing-cases-rows">
            <TableHead>
              <TableRow>
                <TableCell padding="checkbox" />
                <TableCell>Scenario</TableCell>
                <TableCell>Verdict</TableCell>
                <TableCell>Failed on</TableCell>
                <TableCell padding="checkbox" />
              </TableRow>
            </TableHead>
            <TableBody>
              {filtered.map((row: FailingCaseRow) => {
                const blocked = row.already_added || row.already_drafted;
                const isOpen = expanded === row.scenario_key;
                const ctx = row.failure_context;
                return (
                  <Fragment key={row.scenario_key}>
                    <TableRow
                      hover
                      sx={{ cursor: "pointer" }}
                      onClick={() =>
                        setExpanded(isOpen ? null : row.scenario_key)
                      }
                      data-testid={`failing-case-row-${row.scenario_key}`}
                    >
                      <TableCell
                        padding="checkbox"
                        onClick={(event) => event.stopPropagation()}
                      >
                        <Checkbox
                          size="small"
                          checked={
                            blocked ? false : picked.has(row.scenario_key)
                          }
                          disabled={blocked}
                          onChange={() => toggle(row.scenario_key)}
                          inputProps={{
                            "aria-label": `Pick failing case ${row.scenario}`,
                          }}
                        />
                      </TableCell>
                      <TableCell sx={{ maxWidth: 340 }}>
                        <Stack
                          direction="row"
                          spacing={0.75}
                          alignItems="center"
                        >
                          <Typography
                            noWrap
                            sx={{
                              typography: "s1",
                              fontWeight: 500,
                              color: blocked ? "text.disabled" : "text.primary",
                            }}
                          >
                            {row.scenario}
                          </Typography>
                          {row.already_added ? (
                            <StatusBadge
                              role="success"
                              label={OBSERVE_COPY.alreadyAdded}
                              size="sm"
                            />
                          ) : row.already_drafted ? (
                            <StatusBadge
                              role="info"
                              label={OBSERVE_COPY.alreadyDrafted}
                              size="sm"
                            />
                          ) : null}
                        </Stack>
                        <Typography
                          sx={{ typography: "s3", color: "text.tertiary" }}
                        >
                          {`${row.failed} of ${row.evaluated} ${row.evaluated === 1 ? "trial" : "trials"} failed`}
                        </Typography>
                      </TableCell>
                      <TableCell sx={{ whiteSpace: "nowrap" }}>
                        <StatusBadge
                          role={row.verdict === "failed" ? "danger" : "warning"}
                          label={
                            row.verdict === "failed"
                              ? "Failed"
                              : `Flaky · ${row.passed}/${row.evaluated} passed`
                          }
                          size="sm"
                        />
                      </TableCell>
                      <TableCell sx={{ maxWidth: 220 }}>
                        <Typography
                          noWrap
                          sx={{ typography: "s3", color: "text.secondary" }}
                        >
                          {ctx?.primary_failure_name || "—"}
                        </Typography>
                      </TableCell>
                      <TableCell padding="checkbox" align="right">
                        <IconButton
                          size="small"
                          aria-expanded={isOpen}
                          aria-label={`${isOpen ? "Hide" : "Show"} failure details for ${row.scenario}`}
                          onClick={(event) => {
                            event.stopPropagation();
                            setExpanded(isOpen ? null : row.scenario_key);
                          }}
                        >
                          <Iconify
                            icon={
                              isOpen
                                ? "solar:alt-arrow-up-linear"
                                : "solar:alt-arrow-down-linear"
                            }
                            width={16}
                          />
                        </IconButton>
                      </TableCell>
                    </TableRow>
                    {isOpen ? (
                      <TableRow>
                        <TableCell colSpan={5} sx={{ py: 0 }}>
                          <Collapse in>
                            <Stack
                              spacing={1}
                              sx={{ py: 1.5, pl: 4, pr: 2 }}
                              data-testid={`failing-case-detail-${row.scenario_key}`}
                            >
                              {ctx?.primary_failure_reason ? (
                                <Box>
                                  <Typography
                                    sx={{
                                      typography: "s3",
                                      fontWeight: "fontWeightSemiBold",
                                      color: "text.secondary",
                                    }}
                                  >
                                    Why it failed
                                  </Typography>
                                  <Typography
                                    sx={{
                                      typography: "s1",
                                      color: "text.secondary",
                                    }}
                                  >
                                    {ctx.primary_failure_reason}
                                  </Typography>
                                </Box>
                              ) : null}
                              {ctx?.quote ? (
                                <Box>
                                  <Typography
                                    sx={{
                                      typography: "s3",
                                      fontWeight: "fontWeightSemiBold",
                                      color: "text.secondary",
                                    }}
                                  >
                                    {ctx.quote_turn
                                      ? `Where it went wrong · turn ${ctx.quote_turn}`
                                      : "Where it went wrong"}
                                  </Typography>
                                  <Typography
                                    sx={{ ...MONO, color: "text.secondary" }}
                                  >
                                    {ctx.quote}
                                  </Typography>
                                </Box>
                              ) : null}
                              {runHref && activeRun ? (
                                <Box>
                                  <Link
                                    href={runHref}
                                    target="_blank"
                                    rel="noopener noreferrer"
                                    underline="always"
                                    sx={{ typography: "s3" }}
                                  >
                                    {FAILING_CASES_COPY.openRun(
                                      activeRun.run_number,
                                    )}
                                  </Link>
                                </Box>
                              ) : null}
                            </Stack>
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
          disabled={switchingRun || !chosenRows.length}
          onClick={() => setSettings(true)}
        >
          {FAILING_CASES_COPY.continueWith(chosenRows.length)}
        </Button>
      </PanelFooter>
    </Stack>
  );
}
