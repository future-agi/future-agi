import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Collapse,
  IconButton,
  Link,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import ListToolbar from "src/components/list-toolbar";
import StatusBadge from "src/components/status-badge";
import { useDebounce } from "src/hooks/use-debounce";
import { fDateTime } from "src/utils/format-time";
import ScopeFilterBar from "src/sections/projects/ScopeFilterBar";
import {
  CUSTOM,
  defaultScope,
  makeScope,
  presetWindow,
  scopeApiFilters,
  scopeForUnit,
  withDate,
} from "src/sections/projects/observeScope";
import {
  MAX_IMPORT_SOURCES,
  fetchObservePage,
  idsFilter,
  observeSelection,
  searchFilter,
  useEvidencePeek,
  useObserveRows,
  type ObserveRow,
} from "src/api/simulate-environments/evidenceReview";
import { useImportedEvidenceSources } from "src/api/simulate-environments/evidenceSources";
import { observeHref } from "./evidence.constants";
import PanelFooter from "./PanelFooter";
import type {
  ObserveKind,
  ObservePicks,
  ObservePreselect,
  SourcePanelEnv,
} from "./sourcePanel";
import { KIND_NOUN, OBSERVE_COPY } from "./reviewCopy";

type Picked = ObservePicks & { kind: ObserveKind };

interface ObservePickerProps {
  env: SourcePanelEnv;
  project: { id: string; name: string };
  voice: boolean;
  preselected: ObservePreselect | null;
  onContinue: (picks: Picked) => void;
  // The drawer's pinned footer, for Continue; null while Draft settings shows.
  footer: HTMLElement | null;
}

// Sessions read the Observe Sessions filters; traces and calls read the trace
// filters, as the LLM Tracing grid does for both.
const unitOf = (kind: ObserveKind) =>
  kind === "session" ? "sessions" : "traces";
const MONO = { fontFamily: "monospace", typography: "s3" };

// What is picked: rows one by one, or every row matching the filter but the
// ones unticked since.
type Selection =
  | { mode: "ids"; ids: Set<string> }
  | { mode: "all"; count: number; excluded: Set<string> };
const NONE: Selection = { mode: "ids", ids: new Set() };

const pickedCount = (selection: Selection) =>
  selection.mode === "ids"
    ? selection.ids.size
    : Math.max(selection.count - selection.excluded.size, 0);
const isPicked = (selection: Selection, id: string) =>
  selection.mode === "ids"
    ? selection.ids.has(id)
    : !selection.excluded.has(id);

const formatTotal = (total: number | null, lowerBound: boolean) =>
  total == null
    ? "—"
    : `${total.toLocaleString("en-US")}${lowerBound ? "+" : ""}`;

const duration = (ms: number | null) => {
  if (ms == null) return "";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const seconds = ms / 1000;
  return seconds < 60
    ? `${seconds.toFixed(1)} s`
    : `${Math.floor(seconds / 60)}m ${Math.round(seconds % 60)}s`;
};

// One source, opened under its row: the first turns, the tool calls and
// whether its starting state was recorded, redacted as the review shows it.
function Peek({
  envId,
  projectId,
  kind,
  row,
}: {
  envId: string;
  projectId: string;
  kind: ObserveKind;
  row: ObserveRow;
}) {
  const peek = useEvidencePeek(envId, { projectId, kind, id: row.id });
  const href = observeHref(projectId, kind, {
    source_id: row.id,
    started_at: row.startedAt,
  });
  if (peek.isLoading)
    return <ContentSkeleton variant="rows" rows={3} sx={{ py: 1 }} />;
  if (peek.error || !peek.data)
    return (
      <Stack direction="row" spacing={1} alignItems="center" sx={{ py: 1 }}>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {OBSERVE_COPY.peekError}
        </Typography>
        <Button variant="outlined" size="small" onClick={() => peek.refetch()}>
          Retry
        </Button>
      </Stack>
    );
  const data = peek.data;
  return (
    <Stack spacing={0.5} sx={{ py: 1 }} data-testid={`observe-peek-${row.id}`}>
      {data.turns.map((turn, index) => (
        <Typography
          key={index}
          sx={{ typography: "s1", color: "text.secondary" }}
        >
          <Box component="span" sx={{ fontWeight: 500, color: "text.primary" }}>
            {turn.role === "user" ? OBSERVE_COPY.caller : OBSERVE_COPY.agent}:
          </Box>{" "}
          {turn.text}
        </Typography>
      ))}
      {data.turns_more > 0 ? (
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {OBSERVE_COPY.moreTurns(data.turns_more)}
        </Typography>
      ) : null}
      {data.tool_calls.length ? (
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {data.tool_calls
            .map((tool) =>
              tool.failed
                ? `${tool.name} ${OBSERVE_COPY.toolFailed}`
                : tool.name,
            )
            .join(" · ")}
        </Typography>
      ) : null}
      <Typography
        sx={{
          typography: "s3",
          color:
            data.starting_state === "recorded"
              ? "text.tertiary"
              : "status.warning.main",
        }}
      >
        {data.starting_state === "recorded"
          ? OBSERVE_COPY.startingRecorded
          : OBSERVE_COPY.startingMissing}
      </Typography>
      {href ? (
        <Link
          href={href}
          target="_blank"
          rel="noopener noreferrer"
          underline="always"
          sx={{ typography: "s3", alignSelf: "flex-start" }}
        >
          {OBSERVE_COPY.openInObserve}
        </Link>
      ) : null}
    </Stack>
  );
}

// The pick step of "From production": the kind, a search, the Observe date and
// filters, and the rows, each with a checkbox and an inline peek. "Select all
// N matching" switches to the filter itself, so any size works.
export default function ObservePicker({
  env,
  project,
  voice,
  preselected,
  onContinue,
  footer,
}: ObservePickerProps) {
  const kinds: ObserveKind[] = voice ? ["call", "trace"] : ["session", "trace"];
  const startKind =
    preselected?.kind && kinds.includes(preselected.kind)
      ? preselected.kind
      : kinds[0];
  const [kind, setKind] = useState<ObserveKind>(startKind);
  const autoSwitchedToTrace = useRef(false);
  // A select-all from Observe brings its filter: the list shows what it picks.
  // Picks from a topic bring the days they are from.
  const topic = preselected?.topic;
  const [scope, setScope] = useState(() =>
    preselected?.selection
      ? makeScope({
          unit: unitOf(startKind),
          filters: preselected.selection.filter as never[],
        })
      : preselected?.window
        ? makeScope({
            unit: unitOf(startKind),
            dateOption: CUSTOM,
            window: [preselected.window.start, preselected.window.end],
          })
        : defaultScope(unitOf(startKind)),
  );
  // The picks a topic handed over are shown alone first: among all of the
  // project's sessions nobody would find them.
  const handedIds = topic ? preselected?.ids : undefined;
  const [onlyPicks, setOnlyPicks] = useState(Boolean(handedIds?.length));
  const [search, setSearch] = useState("");
  const term = useDebounce(search.trim(), 300) as string;
  const [selection, setSelection] = useState<Selection>(() => {
    if (preselected?.selection)
      return {
        mode: "all",
        count: 0,
        excluded: new Set(preselected.selection.exclude_ids ?? []),
      };
    return { mode: "ids", ids: new Set(preselected?.ids ?? []) };
  });
  const fromObserve = useRef(
    Boolean(preselected?.ids?.length || preselected?.selection),
  );
  const [counting, setCounting] = useState(false);
  const [capError, setCapError] = useState(false);
  const [open, setOpen] = useState<string | null>(null);

  const filters = useMemo(
    () => [
      ...scopeApiFilters(scope),
      ...searchFilter(kind, term),
      ...(onlyPicks && handedIds ? idsFilter(kind, handedIds) : []),
    ],
    [scope, kind, term, onlyPicks, handedIds],
  );
  const list = useObserveRows({ kind, projectId: project.id, filters });
  const rows = useMemo(
    () => list.data?.pages.flatMap((page) => page.rows) ?? [],
    [list.data],
  );
  const visibleRowIds = useMemo(() => rows.map((row) => row.id), [rows]);
  const imported = useImportedEvidenceSources(
    env.id,
    project.id,
    visibleRowIds,
  );
  const importedStatuses = imported.data?.statuses ?? {};

  // For non-voice projects that log standalone SDK traces without sessions,
  // switch once from empty unfiltered Sessions to Traces so the user sees traffic right away.
  useEffect(() => {
    if (
      autoSwitchedToTrace.current ||
      voice ||
      preselected?.kind ||
      kind !== "session" ||
      term ||
      (scope.filters?.length ?? 0) > 0 ||
      !list.isSuccess ||
      list.hasNextPage ||
      rows.length > 0
    )
      return;
    autoSwitchedToTrace.current = true;
    setKind("trace");
    setSelection(NONE);
    setScope((current) => makeScope({ ...current, unit: unitOf("trace") }));
  }, [
    voice,
    preselected?.kind,
    kind,
    term,
    scope.filters,
    list.isSuccess,
    list.hasNextPage,
    rows.length,
  ]);
  // Under load a page can come back part read: fewer rows or none, a count it
  // is not sure of, and where to go on. The next ones bring the rest, so what
  // is said here is of all pages read, and of the last one's state.
  const pages = list.data?.pages ?? [];
  const degraded = Boolean(pages.at(-1)?.degraded);
  const counted = pages.reduce<(typeof pages)[number] | undefined>(
    (most, page) => ((page.total ?? -1) >= (most?.total ?? -1) ? page : most),
    undefined,
  );
  // Unknown until there is a row or nothing more to read.
  const total =
    counted?.total == null || (!rows.length && list.hasNextPage)
      ? null
      : Math.max(counted.total, rows.length);
  const lowerBound = Boolean(counted?.totalIsLowerBound);

  // The count drives the cost warning, so it must be exact: a lower-bound
  // total is counted again. Over one import's cap, nothing is selected.
  const countAll = async () => {
    setCapError(false);
    let all = total ?? 0;
    if (lowerBound && kind !== "call") {
      setCounting(true);
      try {
        const exact = await fetchObservePage({
          kind,
          projectId: project.id,
          filters,
          exact: true,
        });
        all = exact.total ?? all;
      } finally {
        setCounting(false);
      }
    }
    if (all > MAX_IMPORT_SOURCES) {
      setCapError(true);
      return null;
    }
    return all;
  };

  // A select-all brought from Observe is counted the same way, once its
  // filter's first page is in.
  const handedAll = useRef(selection.mode === "all");
  useEffect(() => {
    if (!handedAll.current || total == null) return;
    handedAll.current = false;
    countAll()
      .then((all) =>
        setSelection((current) => {
          if (current.mode !== "all") return current;
          return all == null ? NONE : { ...current, count: all };
        }),
      )
      // Fail closed: not counted means nothing picked. "Select all" counts again.
      .catch(() => setSelection(NONE));
    // Counted once, when the first page's total is known.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [total]);

  // A changed filter, date or search means another set: "all matching" no
  // longer names what was counted, so it clears, as the Sessions grid does.
  const filterKey = JSON.stringify(filters);
  const firstFilterKey = useRef(filterKey);
  const handedKey = useRef(filterKey);
  useEffect(() => {
    if (filterKey === firstFilterKey.current) return;
    firstFilterKey.current = filterKey;
    setSelection((current) => (current.mode === "all" ? NONE : current));
    setCapError(false);
  }, [filterKey]);

  // The next page loads as the end of the list scrolls into view.
  const sentinel = useRef<HTMLDivElement | null>(null);
  const { hasNextPage, isFetchingNextPage, fetchNextPage } = list;
  useEffect(() => {
    const node = sentinel.current;
    if (!node || typeof IntersectionObserver === "undefined") return undefined;
    const observer = new IntersectionObserver((entries) => {
      if (entries[0]?.isIntersecting && hasNextPage && !isFetchingNextPage)
        fetchNextPage();
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, [hasNextPage, isFetchingNextPage, fetchNextPage]);

  const toggle = (id: string) =>
    setSelection((current) => {
      if (current.mode === "ids") {
        const ids = new Set(current.ids);
        if (ids.has(id)) ids.delete(id);
        else ids.add(id);
        return { mode: "ids", ids };
      }
      const excluded = new Set(current.excluded);
      if (excluded.has(id)) excluded.delete(id);
      else excluded.add(id);
      return { ...current, excluded };
    });

  const selectAll = async () => {
    const all = await countAll();
    if (all != null) {
      const blockedIds = new Set(
        rows
          .filter(
            (row) =>
              importedStatuses[row.id] === "added" ||
              importedStatuses[row.id] === "drafted",
          )
          .map((row) => row.id),
      );
      setSelection({ mode: "all", count: all, excluded: blockedIds });
    }
  };

  const changeKind = (next: ObserveKind | null) => {
    if (!next || next === kind) return;
    setKind(next);
    setSelection(NONE);
    setOnlyPicks(false);
    setScope((current) => scopeForUnit(current, unitOf(next)).scope);
    setOpen(null);
  };

  // A row that is in the environment already shows unticked and can't be
  // ticked, so a hand-over that names it does not count or send it either.
  const isThere = (id: string) =>
    importedStatuses[id] === "added" || importedStatuses[id] === "drafted";
  // What a topic handed over, listed alone as it came, and none of it found:
  // Observe holds none of these any more, so nothing could be drafted.
  const noneStored =
    Boolean(handedIds?.length) &&
    onlyPicks &&
    filterKey === handedKey.current &&
    list.isSuccess &&
    !hasNextPage &&
    total === 0 &&
    !degraded;
  const pickedIds =
    selection.mode === "ids"
      ? [...selection.ids].filter((id) => !isThere(id) && !noneStored)
      : null;
  const count = pickedIds ? pickedIds.length : pickedCount(selection);
  // The topic goes with the picks while some are of those it handed over, and
  // names them where others were picked too: its page counts its own alone.
  const ownIds =
    topic && kind === startKind
      ? (handedIds ?? []).filter(
          (id) => isPicked(selection, id) && !isThere(id) && !noneStored,
        )
      : [];
  const onlyOwn = pickedIds?.length === ownIds.length;
  const sentTopic =
    topic && ownIds.length
      ? { ...topic, ...(onlyOwn ? {} : { source_ids: ownIds }) }
      : null;
  let topicWords = "";
  if (topic && onlyOwn) topicWords = OBSERVE_COPY.fromTopic(topic.name);
  else if (topic)
    topicWords = OBSERVE_COPY.beyondTopic(
      ownIds.length,
      topic.name,
      Boolean(topic.topic_id),
    );
  const totalText = formatTotal(total, lowerBound);
  const onContinueClick = () =>
    onContinue({
      kind,
      count,
      projectId: project.id,
      projectName: project.name,
      ...(sentTopic ? { topic: sentTopic } : {}),
      ...(selection.mode === "all"
        ? {
            ids: rows
              .filter((row) => isPicked(selection, row.id))
              .map((r) => r.id),
            selection: observeSelection(kind, project.id, filters, [
              ...selection.excluded,
            ]),
          }
        : { ids: pickedIds ?? [] }),
    });

  const noun = KIND_NOUN[kind];
  let body;
  // No rows yet, and more to read: that is no empty list.
  if (list.isLoading || (!rows.length && hasNextPage && !list.error)) {
    body = <ContentSkeleton variant="rows" rows={6} sx={{ mt: 1 }} />;
  } else if (list.error) {
    body = (
      <ErrorState
        title={OBSERVE_COPY.loadError}
        onRetry={() => list.refetch()}
        sx={{ mt: 1 }}
      />
    );
  } else if (noneStored) {
    body = (
      <EmptyState
        variant="no-results"
        title={OBSERVE_COPY.noneStored(handedIds?.length ?? 0, kind)}
      />
    );
  } else if (!rows.length) {
    body = (
      <EmptyState
        variant="no-results"
        title={OBSERVE_COPY.empty(kind)}
        action={
          <Button
            size="small"
            variant="outlined"
            onClick={() =>
              setScope((current) =>
                withDate(current, "30D", presetWindow("30D")),
              )
            }
          >
            {OBSERVE_COPY.widen}
          </Button>
        }
      />
    );
  } else {
    body = (
      <Table size="small" data-testid="observe-rows">
        <TableHead>
          <TableRow>
            <TableCell padding="checkbox" />
            <TableCell>ID</TableCell>
            <TableCell>Name</TableCell>
            <TableCell>When</TableCell>
            <TableCell>Duration</TableCell>
            <TableCell>{kind === "session" ? "Traces" : "Result"}</TableCell>
            <TableCell padding="checkbox" />
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.map((row) => {
            const opened = open === row.id;
            const importedState = importedStatuses[row.id];
            const blocked =
              importedState === "added" || importedState === "drafted";
            return (
              <Fragment key={row.id}>
                <TableRow hover>
                  <TableCell padding="checkbox">
                    <Checkbox
                      size="small"
                      checked={blocked ? false : isPicked(selection, row.id)}
                      disabled={blocked}
                      onChange={() => toggle(row.id)}
                      inputProps={{
                        "aria-label": `Pick ${noun} ${row.id.slice(0, 8)}`,
                      }}
                    />
                  </TableCell>
                  <TableCell sx={{ ...MONO, whiteSpace: "nowrap" }}>
                    {row.id.slice(0, 8)}
                  </TableCell>
                  <TableCell sx={{ maxWidth: 320 }}>
                    <Typography
                      noWrap
                      sx={{
                        typography: "s1",
                        color: blocked ? "text.disabled" : "text.primary",
                      }}
                    >
                      {row.title}
                    </Typography>
                  </TableCell>
                  <TableCell
                    sx={{ whiteSpace: "nowrap", color: "text.tertiary" }}
                  >
                    {row.startedAt ? fDateTime(row.startedAt) : ""}
                  </TableCell>
                  <TableCell
                    sx={{ whiteSpace: "nowrap", color: "text.tertiary" }}
                  >
                    {kind === "session" && row.durationMs === 0
                      ? "< 1 s"
                      : duration(row.durationMs)}
                  </TableCell>
                  <TableCell sx={{ whiteSpace: "nowrap" }}>
                    <Stack direction="row" spacing={0.75} alignItems="center">
                      {kind === "session" && row.traces != null ? (
                        <Typography
                          sx={{ typography: "s3", color: "text.tertiary" }}
                        >
                          {OBSERVE_COPY.traces(row.traces)}
                        </Typography>
                      ) : null}
                      {kind !== "session" ? (
                        row.failed ? (
                          <StatusBadge
                            role="danger"
                            label={OBSERVE_COPY.failed}
                            size="sm"
                          />
                        ) : (
                          <Typography
                            sx={{ typography: "s3", color: "text.tertiary" }}
                          >
                            {OBSERVE_COPY.noError}
                          </Typography>
                        )
                      ) : null}
                      {importedState === "added" ? (
                        <StatusBadge
                          role="success"
                          label={OBSERVE_COPY.alreadyAdded}
                          size="sm"
                        />
                      ) : importedState === "drafted" ? (
                        <StatusBadge
                          role="info"
                          label={OBSERVE_COPY.alreadyDrafted}
                          size="sm"
                        />
                      ) : null}
                    </Stack>
                  </TableCell>
                  <TableCell padding="checkbox" align="right">
                    <IconButton
                      size="small"
                      aria-expanded={opened}
                      aria-label={`${opened ? OBSERVE_COPY.hidePeek : OBSERVE_COPY.peek} ${row.id.slice(0, 8)}`}
                      onClick={() => setOpen(opened ? null : row.id)}
                    >
                      <Iconify
                        icon={
                          opened
                            ? "solar:alt-arrow-up-linear"
                            : "solar:alt-arrow-down-linear"
                        }
                        width={14}
                      />
                    </IconButton>
                  </TableCell>
                </TableRow>
                {opened ? (
                  <TableRow>
                    <TableCell colSpan={7} sx={{ py: 0 }}>
                      <Collapse in>
                        <Peek
                          envId={env.id}
                          projectId={project.id}
                          kind={kind}
                          row={row}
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
    );
  }

  return (
    <Stack data-testid="observe-panel">
      <Box sx={{ px: 2, pt: 2 }}>
        <Typography sx={{ typography: "m3", fontWeight: "fontWeightMedium" }}>
          {OBSERVE_COPY.title}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {OBSERVE_COPY.subtitle(project.name, kind)}
        </Typography>
        <ListToolbar sx={{ flexWrap: "wrap", rowGap: 1 }}>
          {kinds.length > 1 ? (
            <ToggleButtonGroup
              exclusive
              size="small"
              value={kind}
              onChange={(_, next) => changeKind(next)}
            >
              {kinds.map((one) => (
                <ToggleButton key={one} value={one}>
                  {OBSERVE_COPY.kinds[one]}
                </ToggleButton>
              ))}
            </ToggleButtonGroup>
          ) : (
            <Typography sx={{ typography: "s1", fontWeight: 500 }}>
              {OBSERVE_COPY.kinds[kind]}
            </Typography>
          )}
          <FormSearchField
            searchQuery={search}
            onChange={(event: { target: { value: string } }) =>
              setSearch(event.target.value)
            }
            placeholder={OBSERVE_COPY.search}
            inputProps={{ "aria-label": OBSERVE_COPY.search, maxLength: 200 }}
            sx={{ width: 260 }}
          />
          <ScopeFilterBar
            projectId={project.id}
            unit={unitOf(kind)}
            scope={scope}
            onChange={setScope}
          />
        </ListToolbar>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ py: 1 }}
          data-testid="observe-count"
        >
          <Typography
            sx={{ typography: "s1", color: "text.secondary", flex: 1 }}
          >
            {count
              ? OBSERVE_COPY.picked(
                  count,
                  selection.mode === "all"
                    ? selection.count.toLocaleString("en-US")
                    : // Picks not listed yet are among those to come.
                      formatTotal(
                        total == null ? null : Math.max(total, count),
                        lowerBound,
                      ),
                )
              : OBSERVE_COPY.inRange(totalText, kind)}
            {topicWords && count
              ? ` · ${topicWords}`
              : fromObserve.current && count
                ? ` · ${OBSERVE_COPY.preselected(count)}`
                : ""}
          </Typography>
          {handedIds?.length && kind === startKind ? (
            <Button
              size="small"
              variant="outlined"
              onClick={() => setOnlyPicks((shown) => !shown)}
            >
              {onlyPicks
                ? OBSERVE_COPY.showAll(kind)
                : OBSERVE_COPY.showPicks(handedIds.length)}
            </Button>
          ) : null}
          {onlyPicks ? null : selection.mode === "all" ? (
            <Button size="small" onClick={() => setSelection(NONE)}>
              {OBSERVE_COPY.clearSelection}
            </Button>
          ) : (
            <LoadingButton
              size="small"
              variant="outlined"
              disabled={!rows.length}
              loading={counting}
              onClick={selectAll}
            >
              {OBSERVE_COPY.selectAll(totalText)}
            </LoadingButton>
          )}
        </Stack>
        {capError ? (
          <Alert severity="warning" sx={{ mb: 1 }}>
            {OBSERVE_COPY.overCap(kind)}
          </Alert>
        ) : null}
        {degraded ? (
          <Alert severity="info" sx={{ mb: 1 }}>
            {OBSERVE_COPY.degraded}
          </Alert>
        ) : null}
      </Box>
      <Box sx={{ px: 2, maxHeight: 420, overflow: "auto" }}>
        {body}
        <Box ref={sentinel} sx={{ height: 1 }} />
        {isFetchingNextPage ? (
          <ContentSkeleton variant="rows" rows={2} />
        ) : null}
      </Box>
      <PanelFooter slot={footer}>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!count}
          onClick={onContinueClick}
        >
          {count
            ? OBSERVE_COPY.continueWith(count, kind)
            : OBSERVE_COPY.pickFirst(kind)}
        </Button>
      </PanelFooter>
    </Stack>
  );
}
