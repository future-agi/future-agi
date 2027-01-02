import { useEffect, useId, useMemo, useState } from "react";
import type { Dispatch, SetStateAction } from "react";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Checkbox,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";

import Iconify from "src/components/iconify";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import ContentSkeleton from "src/components/content-skeleton";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import StatusBadge from "src/components/status-badge";
import { useDebounce } from "src/hooks/use-debounce";
import { fToNow } from "src/utils/format-time";
import {
  ROWS_PAGE,
  useDatasetRows,
  useEvidenceDatasets,
  useMatchingRowIds,
} from "src/api/simulate-environments/evidenceDatasets";
import type {
  DatasetColumn,
  DatasetRow,
  EvidenceDataset,
} from "src/api/simulate-environments/evidenceDatasets";
import { useImportedDatasetRows } from "src/api/simulate-environments/evidenceSources";
import type { ImportedSourcesResponse } from "src/api/simulate-environments/evidenceSources";
import { focusRing } from "../buildDrawer/drawerStyles";
import DebouncedSearchField from "src/components/FormSearchField/DebouncedSearchField";
import DraftSettings from "./DraftSettings";
import PanelFooter from "./PanelFooter";
import PanelHeader from "./PanelHeader";
import RoleSelect, { guessRoles, hasRequest } from "./ColumnRoles";
import { DATASET_COPY, MAX_IMPORT_CASES } from "./importCopy";
import { OBSERVE_COPY } from "./reviewCopy";
import type {
  ColumnRole,
  DatasetPreselect,
  SourcePanelProps,
} from "./sourcePanel";

// Columns whose cells are media, not text: never a role.
const MEDIA_TYPES = new Set(["audio", "image", "images", "document"]);
const SEARCH_DEBOUNCE_MS = 300;

// The rows picked. With `all`, every row of the dataset except `ids`.
interface Picks {
  all: boolean;
  ids: Set<string>;
}

// The rows this environment already added or drafted, by row id.
type Held = ImportedSourcesResponse["statuses"];
const NONE_HELD: Held = {};

// How that read stands: answered, failed (with a retry), or answered with
// rows past its limit left out, which then read as not held.
interface HeldRead {
  answered: boolean;
  failed: boolean;
  truncated: boolean;
  retry: () => void;
}

// The picks as sent: a row the environment holds is never picked. An all-rows
// pick leaves it out, and a one-by-one pick drops it.
const withoutHeld = (picks: Picks, held: Held): Picks => {
  const ids = new Set([...picks.ids].filter((id) => !held[id]));
  if (picks.all) Object.keys(held).forEach((id) => ids.add(id));
  return { all: picks.all, ids };
};

// A dataset handed over before the list names it is known only by its rows.
type ShownDataset = Pick<
  EvidenceDataset,
  "id" | "name" | "number_of_datapoints"
> &
  Partial<EvidenceDataset>;

const datasetTag = (dataset: EvidenceDataset) =>
  DATASET_COPY.sourceTags[dataset.source ?? ""] ??
  DATASET_COPY.sourceTags.build;

const cellText = (cell: unknown) => {
  const value = (cell as { cell_value?: unknown } | undefined)?.cell_value;
  if (value === null || value === undefined) return "";
  return typeof value === "string" ? value : JSON.stringify(value);
};

// From a dataset: choose a dataset, tick its rows and say what each column
// becomes, then the shared Draft settings. All of it stays in this panel.
export default function DatasetPanel({
  env,
  preselected,
  allowProductionScenarios = true,
  onCreated,
  onSelectSource,
  footer,
}: SourcePanelProps<DatasetPreselect>) {
  const [step, setStep] = useState<"pick" | "settings">("pick");
  const [datasetId, setDatasetId] = useState<string | null>(
    preselected?.datasetId ?? null,
  );
  const [picks, setPicks] = useState<Picks>(() => ({
    all: Boolean(preselected?.selectedAllRows),
    ids: new Set(preselected?.rowIds ?? []),
  }));
  // The picks as Continue sent them: once the import is created its own rows
  // read as held, and must not empty the step that retries its drafting.
  const [sent, setSent] = useState<Picks | null>(null);
  const [roles, setRoles] = useState<Record<string, ColumnRole> | null>(null);
  const [search, setSearch] = useState("");
  const datasetSearch = useDebounce(search, SEARCH_DEBOUNCE_MS) as string;
  const datasets = useEvidenceDatasets(datasetSearch);
  const [picked, setPicked] = useState<EvidenceDataset | null>(null);
  const known =
    datasets.data?.find((one) => one.id === datasetId) ??
    (picked?.id === datasetId ? picked : null);
  // A dataset handed over (the Datasets page, an upload) may not be on the
  // list's first page: its first rows name it, and a search by name finds it.
  const head = useDatasetRows(datasetId, "", 1);
  const lookup = useEvidenceDatasets(
    head.datasetName ?? "",
    Boolean(datasetId && !known && head.datasetName),
  );
  const dataset: ShownDataset | null =
    known ??
    lookup.data?.find((one) => one.id === datasetId) ??
    (datasetId && head.datasetName
      ? {
          id: datasetId,
          name: head.datasetName,
          number_of_datapoints: head.total,
        }
      : null);
  // Nothing is sent until this answers: the import's own repeat check can take
  // an edited row it holds for a new one. A row past the answer's limit reads
  // as not held, so a truncated answer refuses an all-rows pick.
  const imported = useImportedDatasetRows(env.id, datasetId);
  const held = imported.data?.statuses ?? NONE_HELD;
  const heldRead: HeldRead = {
    answered: imported.isSuccess,
    failed: imported.isError,
    truncated: Boolean(imported.data?.truncated),
    retry: () => imported.refetch(),
  };

  // Another dataset starts afresh: no rows picked, its roles guessed again.
  const choose = (one: EvidenceDataset) => {
    if (one.id === datasetId) return;
    setDatasetId(one.id);
    setPicked(one);
    setPicks({ all: false, ids: new Set() });
    setRoles(null);
  };

  const rows = (
    <RowsPicker
      key={datasetId ?? "none"}
      datasetId={datasetId}
      dataset={dataset}
      picks={picks}
      onPicks={setPicks}
      held={held}
      heldRead={heldRead}
      roles={roles}
      onRoles={setRoles}
      onNext={(next) => {
        setSent(next);
        setStep("settings");
      }}
      footer={footer}
    />
  );

  if (step === "settings" && datasetId && roles && sent) {
    return (
      <Box>
        <PanelHeader
          title={DATASET_COPY.title}
          subtitle={DATASET_COPY.subtitle}
        />
        <DraftSettings
          env={env}
          allowProductionScenarios={allowProductionScenarios}
          kind="dataset"
          picks={{
            count: countOf(sent, dataset?.number_of_datapoints ?? 0),
            datasetId,
            datasetName: dataset?.name ?? "",
            rowIds: [...sent.ids],
            selectedAllRows: sent.all,
            roles,
          }}
          onCreated={onCreated}
          onBack={() => setStep("pick")}
          footer={footer}
        />
      </Box>
    );
  }

  return (
    <Box>
      <PanelHeader
        title={DATASET_COPY.title}
        subtitle={DATASET_COPY.subtitle}
      />
      {/* The list stays beside the rows, so switching is one click. */}
      <Stack
        direction="row"
        spacing={2}
        sx={{ p: 2, alignItems: "flex-start" }}
      >
        <Box sx={{ width: 240, flexShrink: 0 }}>
          <StepLabel n={1} label={DATASET_COPY.stepDataset} />
          <FormSearchField
            fullWidth
            placeholder={DATASET_COPY.searchDatasets}
            searchQuery={search}
            onChange={(event: React.ChangeEvent<HTMLInputElement>) =>
              setSearch(event.target.value)
            }
            inputProps={{ "aria-label": DATASET_COPY.searchDatasets }}
            sx={{ mb: 1 }}
          />
          <DatasetList
            query={datasets}
            searching={Boolean(datasetSearch)}
            selectedId={datasetId}
            onChoose={choose}
            onUpload={() => onSelectSource("files", { mode: "file" })}
          />
        </Box>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <StepLabel n={2} label={DATASET_COPY.stepRows} />
          {rows}
        </Box>
      </Stack>
    </Box>
  );
}

const EDGE_FADE =
  "linear-gradient(to right, black calc(100% - 48px), transparent)";

// Whether more of the box's content lies to the right: on scroll and resize.
function useMoreToTheRight(box: HTMLElement | null) {
  const [more, setMore] = useState(false);
  useEffect(() => {
    if (!box) return undefined;
    const check = () =>
      setMore(box.scrollLeft + box.clientWidth < box.scrollWidth - 1);
    check();
    box.addEventListener("scroll", check, { passive: true });
    const observer = new ResizeObserver(check);
    observer.observe(box);
    if (box.firstElementChild) observer.observe(box.firstElementChild);
    return () => {
      box.removeEventListener("scroll", check);
      observer.disconnect();
    };
  }, [box]);
  return more;
}

const countOf = (picks: Picks, total: number) =>
  picks.all ? Math.max(total - picks.ids.size, 0) : picks.ids.size;

function StepLabel({ n, label }: { n: number; label: string }) {
  return (
    <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 1 }}>
      <Box
        sx={{
          width: 18,
          height: 18,
          borderRadius: "50%",
          border: "1px solid",
          borderColor: "divider",
          display: "grid",
          placeItems: "center",
          typography: "s3",
          color: "text.secondary",
        }}
      >
        {n}
      </Box>
      <Typography sx={{ typography: "s1", fontWeight: "fontWeightSemiBold" }}>
        {label}
      </Typography>
    </Stack>
  );
}

function DatasetList({
  query,
  searching,
  selectedId,
  onChoose,
  onUpload,
}: {
  query: ReturnType<typeof useEvidenceDatasets>;
  searching: boolean;
  selectedId: string | null;
  onChoose: (dataset: EvidenceDataset) => void;
  onUpload: () => void;
}) {
  if (query.isLoading) return <ContentSkeleton variant="rows" rows={4} />;
  if (query.isError)
    return (
      <ErrorState
        title={DATASET_COPY.loadError}
        detail={undefined}
        onRetry={() => query.refetch()}
        sx={{ py: 2 }}
      />
    );
  const list = query.data ?? [];
  if (!list.length)
    return searching ? (
      <Typography sx={{ typography: "s3", color: "text.tertiary", py: 1 }}>
        {DATASET_COPY.noMatch}
      </Typography>
    ) : (
      <EmptyState
        variant="no-results"
        icon="solar:database-linear"
        title={DATASET_COPY.noDatasets}
        action={
          <Button size="small" variant="outlined" onClick={onUpload}>
            {DATASET_COPY.uploadFile}
          </Button>
        }
      />
    );
  return (
    <Stack spacing={0.75}>
      {list.map((one) => {
        const selected = one.id === selectedId;
        return (
          <ButtonBase
            key={one.id}
            onClick={() => onChoose(one)}
            aria-pressed={selected}
            sx={{
              display: "flex",
              justifyContent: "flex-start",
              gap: 1,
              px: 1.25,
              py: 1,
              textAlign: "left",
              borderRadius: 1,
              border: "1px solid",
              borderColor: selected ? "text.primary" : "divider",
              bgcolor: selected ? "action.selected" : "background.paper",
              "&:hover": { borderColor: "text.tertiary" },
              "&.Mui-focusVisible": focusRing,
            }}
          >
            <Iconify
              icon="solar:database-linear"
              width={14}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
            <Box minWidth={0}>
              <Typography
                noWrap
                sx={{ typography: "s1", fontWeight: "fontWeightMedium" }}
              >
                {one.name}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                {DATASET_COPY.datasetLine(
                  one.number_of_datapoints,
                  datasetTag(one),
                )}
              </Typography>
            </Box>
          </ButtonBase>
        );
      })}
    </Stack>
  );
}

function RowsPicker({
  datasetId,
  dataset,
  picks,
  onPicks,
  held,
  heldRead,
  roles,
  onRoles,
  onNext,
  footer,
}: {
  datasetId: string | null;
  dataset: ShownDataset | null;
  picks: Picks;
  onPicks: Dispatch<SetStateAction<Picks>>;
  held: Held;
  heldRead: HeldRead;
  roles: Record<string, ColumnRole> | null;
  onRoles: (roles: Record<string, ColumnRole>) => void;
  onNext: (sent: Picks) => void;
  footer: HTMLElement | null;
}) {
  const [rowSearch, setRowSearch] = useState("");
  const [tableBox, setTableBox] = useState<HTMLDivElement | null>(null);
  const moreRight = useMoreToTheRight(tableBox);
  const [pages, setPages] = useState(1);
  const matching = useMatchingRowIds();
  // A search's Select all left matches unread: the picks stay over the cap,
  // however many of them read as held later. Clear, or Select all of every
  // row, replaces those picks.
  const [readCapped, setReadCapped] = useState(false);
  const badgeIds = useId();
  const read = useDatasetRows(datasetId, rowSearch, pages);
  const columns = useMemo(
    () =>
      read.columns.filter(
        (one: DatasetColumn) =>
          one.is_visible !== false && !MEDIA_TYPES.has(one.data_type ?? ""),
      ),
    [read.columns],
  );
  useEffect(() => {
    if (!roles && columns.length) onRoles(guessRoles(columns));
  }, [roles, columns, onRoles]);

  if (!datasetId)
    return (
      <EmptyState
        variant="no-results"
        icon="solar:database-linear"
        title={DATASET_COPY.chooseDataset}
      />
    );
  if (read.isLoading && !read.rows.length)
    return <ContentSkeleton variant="rows" rows={5} />;
  if (read.isError && !read.rows.length)
    return (
      <ErrorState
        title={DATASET_COPY.rowsError}
        detail={undefined}
        onRetry={read.refetch}
        sx={{ py: 2 }}
      />
    );

  // Unfiltered, the read's total is the dataset's.
  const total = dataset?.number_of_datapoints ?? (rowSearch ? 0 : read.total);
  // Ticks toggle the picks as made; counts and checks read them as sent.
  const sent = withoutHeld(picks, held);
  const count = countOf(sent, total);
  const isPicked = (id: string) =>
    sent.all ? !sent.ids.has(id) : sent.ids.has(id);
  const toggle = (id: string) => {
    const ids = new Set(picks.ids);
    if (ids.has(id)) ids.delete(id);
    else ids.add(id);
    onPicks({ all: picks.all, ids });
  };

  const searchRows = (text: string) => {
    if (text === rowSearch) return;
    if (matching.isError) matching.reset();
    setRowSearch(text);
    setPages(1);
  };

  const clearPicks = () => {
    matching.reset();
    setReadCapped(false);
    onPicks({ all: false, ids: new Set() });
  };

  const selectAll = () => {
    if (!rowSearch) {
      matching.reset();
      setReadCapped(false);
      onPicks({ all: true, ids: new Set() });
      return;
    }
    // Held rows are dropped from the picks, so read past the cap by as many:
    // more matches than one import takes still read as over it. One more
    // tells whether any match was left unread.
    const limit = MAX_IMPORT_CASES + 1 + Object.keys(held).length;
    const before = picks.ids;
    matching.mutate(
      { datasetId, search: rowSearch, cap: limit + 1 },
      {
        onSuccess: (matches) => {
          onPicks((current) => {
            const ids = new Set(current.ids);
            matches.forEach((id) => {
              // Ticked or cleared by hand during the read: that choice stands.
              if (before.has(id) !== current.ids.has(id)) return;
              if (current.all) ids.delete(id);
              else ids.add(id);
            });
            return { all: current.all, ids };
          });
          if (matches.length > limit) setReadCapped(true);
        },
      },
    );
  };

  const shown = rowSearch ? read.total : total;
  // A held row can't be picked, so it counts as done here.
  const allShownPicked =
    read.rows.length > 0 &&
    read.rows.every((row) => held[row.row_id] || isPicked(row.row_id)) &&
    read.rows.length >= shown;
  const anyHeld = read.rows.some((row) => held[row.row_id]);
  const noRequest = Boolean(roles) && !hasRequest(roles!);
  const overCap = count > MAX_IMPORT_CASES || readCapped;
  // An all-rows import names the rows left out, held ones too, and takes no
  // more of them than of rows.
  const tooManyLeftOut = sent.all && sent.ids.size > MAX_IMPORT_CASES;
  // Held rows past the answer's limit aren't known, so can't be left out.
  const allRefused = sent.all && heldRead.truncated;
  const updated = dataset?.updated_at ? fToNow(dataset.updated_at) : null;

  // The table sits flat in the panel, with hairline rows (DS: never in a card).
  return (
    <Box>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{
          px: 1.5,
          py: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Box flex={1} minWidth={0}>
          <Typography
            noWrap
            sx={{ typography: "s1", fontWeight: "fontWeightSemiBold" }}
          >
            {dataset?.name}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {DATASET_COPY.header(total, columns.length, updated)}
            {" · "}
            <Tooltip title={DATASET_COPY.copiedInHelp}>
              <Box
                component="span"
                tabIndex={0}
                sx={{ textDecoration: "underline dotted", cursor: "help" }}
              >
                {DATASET_COPY.copiedIn}
              </Box>
            </Tooltip>
          </Typography>
        </Box>
      </Stack>
      <PanelFooter slot={footer}>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={
            !count ||
            noRequest ||
            overCap ||
            tooManyLeftOut ||
            !heldRead.answered ||
            allRefused
          }
          onClick={() => onNext(sent)}
        >
          {DATASET_COPY.continue(count)}
        </Button>
      </PanelFooter>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ px: 1.5, py: 1 }}
      >
        {/* The skeleton replaces this field while a new search loads. */}
        <DebouncedSearchField
          label={DATASET_COPY.searchRows}
          initialText={rowSearch}
          onSearch={searchRows}
          sx={{ flex: 1, maxWidth: 280 }}
        />
        <Typography sx={{ typography: "s3", color: "text.tertiary", flex: 1 }}>
          {rowSearch
            ? DATASET_COPY.rowMatch(read.total, total)
            : DATASET_COPY.rowCount(total)}
          {count ? ` · ${DATASET_COPY.picked(count)}` : ""}
        </Typography>
        {count ? (
          <Button
            size="small"
            onClick={clearPicks}
            sx={{ color: "text.secondary" }}
          >
            {DATASET_COPY.clearSelection}
          </Button>
        ) : null}
        <LoadingButton
          size="small"
          variant="outlined"
          loading={matching.isPending}
          disabled={
            !shown ||
            allShownPicked ||
            (picks.all && !picks.ids.size) ||
            !heldRead.answered ||
            heldRead.truncated
          }
          onClick={selectAll}
        >
          {DATASET_COPY.selectAll(shown)}
        </LoadingButton>
      </Stack>
      <Stack
        direction="row"
        spacing={0.75}
        alignItems="center"
        sx={{ px: 1.5, pb: 1 }}
      >
        <Iconify
          icon="solar:info-circle-linear"
          width={13}
          sx={{ color: "text.tertiary" }}
        />
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {DATASET_COPY.hint}
        </Typography>
      </Stack>
      {heldRead.failed ? (
        <Box sx={{ px: 1.5, pb: 1 }}>
          <Alert
            severity="warning"
            action={
              <Button
                variant="outlined"
                color="inherit"
                size="small"
                onClick={heldRead.retry}
              >
                {DATASET_COPY.retry}
              </Button>
            }
          >
            {DATASET_COPY.heldError}
          </Alert>
        </Box>
      ) : heldRead.truncated ? (
        <Box sx={{ px: 1.5, pb: 1 }}>
          <Alert severity="warning">{DATASET_COPY.heldTruncated}</Alert>
        </Box>
      ) : null}
      {noRequest || overCap || tooManyLeftOut || matching.isError ? (
        <Box sx={{ px: 1.5, pb: 1 }}>
          <Alert severity={matching.isError ? "error" : "warning"}>
            {matching.isError
              ? DATASET_COPY.rowsError
              : noRequest
                ? DATASET_COPY.needsRequest
                : readCapped
                  ? DATASET_COPY.matchCap
                  : overCap
                    ? DATASET_COPY.overCap
                    : DATASET_COPY.leftOutCap}
          </Alert>
        </Box>
      ) : null}
      {/* While columns lie past the right edge, the last ones fade out. */}
      <Box
        ref={setTableBox}
        data-fade-end={String(moreRight)}
        sx={{
          overflowX: "auto",
          ...(moreRight && {
            WebkitMaskImage: EDGE_FADE,
            maskImage: EDGE_FADE,
          }),
        }}
      >
        <Table size="small" sx={{ minWidth: 160 * columns.length + 48 }}>
          <TableHead>
            <TableRow>
              <TableCell padding="checkbox" />
              {anyHeld ? (
                <TableCell sx={{ verticalAlign: "top", whiteSpace: "nowrap" }}>
                  <Typography
                    sx={{ typography: "s1", fontWeight: "fontWeightSemiBold" }}
                  >
                    {DATASET_COPY.heldColumn}
                  </Typography>
                </TableCell>
              ) : null}
              {columns.map((column) => (
                <TableCell
                  key={column.id}
                  sx={{ minWidth: 160, verticalAlign: "top" }}
                >
                  <Typography
                    noWrap
                    sx={{
                      typography: "s1",
                      fontWeight: "fontWeightSemiBold",
                      mb: 0.5,
                    }}
                  >
                    {column.name}
                  </Typography>
                  {roles ? (
                    <RoleSelect
                      column={column}
                      roles={roles}
                      onChange={onRoles}
                    />
                  ) : null}
                </TableCell>
              ))}
            </TableRow>
          </TableHead>
          <TableBody>
            {read.rows.map((row: DatasetRow, index: number) => {
              // Already added or drafted here: shown, but not picked again.
              // Its badge says why the checkbox is off.
              const state = held[row.row_id];
              const badgeId = `${badgeIds}-${index}`;
              return (
                <TableRow key={row.row_id} hover>
                  <TableCell padding="checkbox">
                    <Checkbox
                      size="small"
                      checked={isPicked(row.row_id)}
                      disabled={Boolean(state)}
                      onChange={() => toggle(row.row_id)}
                      inputProps={{
                        "aria-label": DATASET_COPY.pickRow(index + 1),
                        "aria-describedby": state ? badgeId : undefined,
                      }}
                    />
                  </TableCell>
                  {anyHeld ? (
                    <TableCell
                      sx={{ verticalAlign: "top", whiteSpace: "nowrap" }}
                    >
                      {state ? (
                        <StatusBadge
                          id={badgeId}
                          role={state === "added" ? "success" : "info"}
                          label={
                            state === "added"
                              ? OBSERVE_COPY.alreadyAdded
                              : OBSERVE_COPY.alreadyDrafted
                          }
                          size="sm"
                        />
                      ) : null}
                    </TableCell>
                  ) : null}
                  {columns.map((column) => (
                    <TableCell key={column.id} sx={{ verticalAlign: "top" }}>
                      <Typography
                        sx={{
                          typography: "s1",
                          display: "-webkit-box",
                          WebkitLineClamp: 3,
                          WebkitBoxOrient: "vertical",
                          overflow: "hidden",
                          wordBreak: "break-word",
                          ...(state && { color: "text.disabled" }),
                        }}
                      >
                        {cellText(row[column.id])}
                      </Typography>
                    </TableCell>
                  ))}
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      </Box>
      {!read.rows.length ? (
        <Typography sx={{ typography: "s3", color: "text.tertiary", p: 1.5 }}>
          {rowSearch ? DATASET_COPY.noRowsMatch : DATASET_COPY.noRows}
        </Typography>
      ) : read.rows.length < shown ? (
        <Box sx={{ p: 1, textAlign: "center" }}>
          <LoadingButton
            variant="outlined"
            size="small"
            loading={read.isFetchingMore}
            onClick={() => setPages((n) => n + 1)}
            sx={{ color: "text.secondary" }}
          >
            {DATASET_COPY.moreRows(
              Math.min(ROWS_PAGE, shown - read.rows.length),
            )}
          </LoadingButton>
        </Box>
      ) : null}
    </Box>
  );
}
