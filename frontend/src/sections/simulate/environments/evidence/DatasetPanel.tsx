import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Checkbox,
  Link,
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
import { useDebounce } from "src/hooks/use-debounce";
import { fToNow } from "src/utils/format-time";
import {
  ROWS_PAGE,
  matchingRowIds,
  useDatasetRows,
  useEvidenceDatasets,
} from "src/api/simulate-environments/evidenceDatasets";
import type {
  DatasetColumn,
  DatasetRow,
  EvidenceDataset,
} from "src/api/simulate-environments/evidenceDatasets";
import { focusRing } from "../buildDrawer/drawerStyles";
import DraftSettings from "./DraftSettings";
import PanelFooter from "./PanelFooter";
import PanelHeader from "./PanelHeader";
import RoleSelect, { guessRoles, hasRequest } from "./ColumnRoles";
import { DATASET_COPY, MAX_IMPORT_CASES } from "./importCopy";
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

// A dataset handed over before the list names it is known only by its rows.
type ShownDataset = Pick<
  EvidenceDataset,
  "id" | "name" | "number_of_datapoints"
> &
  Partial<EvidenceDataset>;

const datasetTag = (dataset: EvidenceDataset) =>
  dataset.is_production
    ? DATASET_COPY.production
    : DATASET_COPY.sourceTags[dataset.source ?? ""] ??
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
  onCreated,
  onSelectSource,
  footer,
}: SourcePanelProps<DatasetPreselect>) {
  const [step, setStep] = useState<"pick" | "settings">("pick");
  const [datasetId, setDatasetId] = useState<string | null>(
    preselected?.datasetId ?? null,
  );
  // Once a dataset is chosen, its list folds away so the rows get the width.
  const [listOpen, setListOpen] = useState(!preselected?.datasetId);
  const [picks, setPicks] = useState<Picks>(() => ({
    all: Boolean(preselected?.selectedAllRows),
    ids: new Set(preselected?.rowIds ?? []),
  }));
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

  const choose = (one: EvidenceDataset) => {
    setListOpen(false);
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
      roles={roles}
      onRoles={setRoles}
      onNext={() => setStep("settings")}
      onChangeDataset={listOpen ? undefined : () => setListOpen(true)}
      footer={footer}
    />
  );

  if (step === "settings" && datasetId && roles) {
    return (
      <Box>
        <PanelHeader
          title={DATASET_COPY.title}
          subtitle={DATASET_COPY.subtitle}
        />
        <DraftSettings
          env={env}
          kind="dataset"
          picks={{
            count: countOf(picks, dataset?.number_of_datapoints ?? 0),
            datasetId,
            datasetName: dataset?.name ?? "",
            isProduction: Boolean(dataset?.is_production),
            rowIds: [...picks.ids],
            selectedAllRows: picks.all,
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
      {listOpen ? (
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
      ) : (
        <Box sx={{ p: 2 }}>{rows}</Box>
      )}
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
              width={16}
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
  roles,
  onRoles,
  onNext,
  onChangeDataset,
  footer,
}: {
  datasetId: string | null;
  dataset: ShownDataset | null;
  picks: Picks;
  onPicks: (picks: Picks) => void;
  roles: Record<string, ColumnRole> | null;
  onRoles: (roles: Record<string, ColumnRole>) => void;
  onNext: () => void;
  // Opens the dataset list again; absent while it shows.
  onChangeDataset?: () => void;
  footer: HTMLElement | null;
}) {
  const [search, setSearch] = useState("");
  const rowSearch = useDebounce(search, SEARCH_DEBOUNCE_MS) as string;
  const [tableBox, setTableBox] = useState<HTMLDivElement | null>(null);
  const moreRight = useMoreToTheRight(tableBox);
  const [pages, setPages] = useState(1);
  const [selecting, setSelecting] = useState(false);
  const [selectError, setSelectError] = useState(false);
  useEffect(() => setPages(1), [rowSearch]);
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
  const count = countOf(picks, total);
  const isPicked = (id: string) =>
    picks.all ? !picks.ids.has(id) : picks.ids.has(id);
  const toggle = (id: string) => {
    const ids = new Set(picks.ids);
    if (ids.has(id)) ids.delete(id);
    else ids.add(id);
    onPicks({ all: picks.all, ids });
  };

  const selectAll = async () => {
    if (!rowSearch) return onPicks({ all: true, ids: new Set() });
    setSelecting(true);
    setSelectError(false);
    try {
      const matching = await matchingRowIds(
        datasetId,
        rowSearch,
        MAX_IMPORT_CASES + 1,
      );
      const ids = new Set(picks.ids);
      matching.forEach((id) => (picks.all ? ids.delete(id) : ids.add(id)));
      onPicks({ all: picks.all, ids });
    } catch {
      setSelectError(true);
    } finally {
      setSelecting(false);
    }
  };

  const shown = rowSearch ? read.total : total;
  const allShownPicked =
    read.rows.length > 0 &&
    read.rows.every((row) => isPicked(row.row_id)) &&
    read.rows.length >= shown;
  const noRequest = Boolean(roles) && !hasRequest(roles!);
  const overCap = count > MAX_IMPORT_CASES;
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
          <Stack direction="row" spacing={1} alignItems="baseline">
            <Typography
              noWrap
              sx={{
                typography: "s1",
                fontWeight: "fontWeightSemiBold",
                minWidth: 0,
              }}
            >
              {dataset?.name}
            </Typography>
            {onChangeDataset ? (
              <Link
                component="button"
                type="button"
                variant="body2"
                onClick={onChangeDataset}
                aria-label={DATASET_COPY.changeDatasetLabel}
              >
                {DATASET_COPY.changeDataset}
              </Link>
            ) : null}
          </Stack>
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
          disabled={!count || noRequest || overCap}
          onClick={onNext}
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
        <FormSearchField
          placeholder={DATASET_COPY.searchRows}
          searchQuery={search}
          onChange={(event: React.ChangeEvent<HTMLInputElement>) =>
            setSearch(event.target.value)
          }
          inputProps={{ "aria-label": DATASET_COPY.searchRows }}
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
            onClick={() => onPicks({ all: false, ids: new Set() })}
            sx={{ color: "text.secondary" }}
          >
            {DATASET_COPY.clearSelection}
          </Button>
        ) : null}
        <LoadingButton
          size="small"
          variant="outlined"
          loading={selecting}
          disabled={!shown || allShownPicked || (picks.all && !picks.ids.size)}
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
          width={14}
          sx={{ color: "text.tertiary" }}
        />
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {DATASET_COPY.hint}
        </Typography>
      </Stack>
      {noRequest || overCap || selectError ? (
        <Box sx={{ px: 1.5, pb: 1 }}>
          <Alert severity={selectError ? "error" : "warning"}>
            {selectError
              ? DATASET_COPY.rowsError
              : noRequest
                ? DATASET_COPY.needsRequest
                : DATASET_COPY.overCap}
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
            {read.rows.map((row: DatasetRow, index: number) => (
              <TableRow key={row.row_id} hover>
                <TableCell padding="checkbox">
                  <Checkbox
                    size="small"
                    checked={isPicked(row.row_id)}
                    onChange={() => toggle(row.row_id)}
                    inputProps={{
                      "aria-label": DATASET_COPY.pickRow(index + 1),
                    }}
                  />
                </TableCell>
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
                      }}
                    >
                      {cellText(row[column.id])}
                    </Typography>
                  </TableCell>
                ))}
              </TableRow>
            ))}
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
