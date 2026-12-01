import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Checkbox,
  Link,
  MenuItem,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import EmptyState from "src/components/empty-state";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { DATASETS, allDatasetRows } from "../../_mock/datasets";
import { scenariosFromDataset } from "../../_mock/scenarios";
import {
  DATASET_COPY,
  MAX_IMPORT_CASES,
  ROLES_ONCE,
  ROLE_LABELS,
  ROWS_PAGE,
  guessRoles,
  hasRequest,
  scenarioRolesOf,
} from "../../_mock/importCopy";
import { applyDraftSettings } from "../../_mock/draftSettingsApply";
import { useEnvState } from "../../store";
import { focusRing } from "../../components/clickable";
import DraftSettings from "./DraftSettings";
import { PanelFooter, PanelHeader, StepLabel } from "./ImportPanelBits";

const EDGE_FADE =
  "linear-gradient(to right, black calc(100% - 48px), transparent)";
const ROLES = Object.keys(ROLE_LABELS);

/* The rows picked. With `all`, every row of the dataset except `ids`. */
const countOf = (picks, total) =>
  picks.all ? Math.max(total - picks.ids.size, 0) : picks.ids.size;

/**
 * From a dataset — the real build's panel (PR #5137, DatasetPanel.tsx):
 * choose a dataset, tick its rows and say what each column becomes, then
 * the shared Draft settings. All of it stays in this panel; the primary
 * action sits in the drawer's pinned footer. The prototype's datasets are
 * its sample ones plus files uploaded as CSV or JSON.
 */
export default function DatasetPanel({
  env,
  envState,
  preselected = null,
  onAdd,
  onUpload,
  footer,
}) {
  const { patch } = useEnvState(env?.id);
  const uploaded = envState?.uploadedDatasets;
  const productionIds = envState?.productionDatasetIds;
  const all = useMemo(
    () =>
      [...(uploaded || []), ...DATASETS].map((d) => ({
        ...d,
        isProduction:
          d.source === "Production" || (productionIds || []).includes(d.id),
      })),
    [uploaded, productionIds],
  );
  const [step, setStep] = useState("pick");
  const [datasetId, setDatasetId] = useState(preselected?.datasetId ?? null);
  /* The list stays beside the rows (Vel, 1 Dec — differs from PR #5137,
     which folds it into "Name · Change"): a second thought is one click. */
  const [picks, setPicks] = useState(() => ({
    all: Boolean(preselected?.selectedAllRows),
    ids: new Set(preselected?.rowIds ?? []),
  }));
  const [roles, setRoles] = useState(null);
  const [search, setSearch] = useState("");
  const dataset = all.find((d) => d.id === datasetId) || null;
  const shownDatasets = useMemo(() => {
    const q = search.trim().toLowerCase();
    return q ? all.filter((d) => d.name.toLowerCase().includes(q)) : all;
  }, [all, search]);

  const choose = (one) => {
    if (one.id === datasetId) return;
    setDatasetId(one.id);
    setPicks({ all: false, ids: new Set() });
    setRoles(null);
  };

  const create = (settings) => {
    const rows = allDatasetRows(dataset).filter((r) =>
      picks.all ? !picks.ids.has(r.__id) : picks.ids.has(r.__id),
    );
    const drafted = scenariosFromDataset(
      env,
      dataset,
      scenarioRolesOf(roles),
      rows,
    );
    const applied = applyDraftSettings(drafted, settings, envState);
    if (applied.patch) patch(applied.patch);
    onAdd(applied.rows, dataset);
  };

  const rowsPicker = (
    <RowsPicker
      key={datasetId ?? "none"}
      dataset={dataset}
      picks={picks}
      onPicks={setPicks}
      roles={roles}
      onRoles={setRoles}
      onNext={() => setStep("settings")}
      footer={footer}
    />
  );

  if (step === "settings" && dataset && roles)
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
            count: countOf(picks, dataset.rowCount),
            datasetName: dataset.name,
            isProduction: dataset.isProduction,
          }}
          onBack={() => setStep("pick")}
          onCreate={create}
          footer={footer}
          onTagProduction={() =>
            patch({
              productionDatasetIds: [...(productionIds || []), dataset.id],
            })
          }
        />
      </Box>
    );

  return (
    <Box>
      <PanelHeader
        title={DATASET_COPY.title}
        subtitle={DATASET_COPY.subtitle}
      />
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
            onChange={(e) => setSearch(e.target.value)}
            inputProps={{ "aria-label": DATASET_COPY.searchDatasets }}
            sx={{ mb: 1 }}
          />
          <DatasetList
            list={shownDatasets}
            searching={!!search.trim()}
            selectedId={datasetId}
            onChoose={choose}
            onUpload={onUpload}
          />
        </Box>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <StepLabel n={2} label={DATASET_COPY.stepRows} />
          {rowsPicker}
        </Box>
      </Stack>
    </Box>
  );
}
DatasetPanel.propTypes = {
  env: PropTypes.object,
  envState: PropTypes.object,
  /* { datasetId, rowIds?, selectedAllRows? } — a file just uploaded */
  preselected: PropTypes.object,
  onAdd: PropTypes.func.isRequired,
  onUpload: PropTypes.func,
  footer: PropTypes.any,
};

/* Whether more of the box's content lies to the right: on scroll and resize. */
function useMoreToTheRight(box) {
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

function DatasetList({ list, searching, selectedId, onChoose, onUpload }) {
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
              ...focusRing,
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
            }}
          >
            <Iconify
              icon="solar:database-linear"
              width={16}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
            <Box minWidth={0}>
              <Typography noWrap sx={{ typography: "s1", fontWeight: 500 }}>
                {one.name}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                {DATASET_COPY.datasetLine(
                  one.rowCount,
                  one.isProduction ? "Production" : one.source || "Created",
                )}
              </Typography>
            </Box>
          </ButtonBase>
        );
      })}
    </Stack>
  );
}
DatasetList.propTypes = {
  list: PropTypes.array,
  searching: PropTypes.bool,
  selectedId: PropTypes.string,
  onChoose: PropTypes.func,
  onUpload: PropTypes.func,
};

/* The role picker under a column's name. A role held once that another column
   has is disabled here. */
function RoleSelect({ column, roles, onChange }) {
  const value = roles[column.id] ?? "ignore";
  const heldElsewhere = (role) =>
    ROLES_ONCE.has(role) &&
    Object.entries(roles).some(([id, one]) => id !== column.id && one === role);
  return (
    <TextField
      select
      size="small"
      fullWidth
      value={value}
      inputProps={{ "aria-label": DATASET_COPY.roleFor(column.name) }}
      onChange={(e) => onChange({ ...roles, [column.id]: e.target.value })}
    >
      {ROLES.map((role) => (
        <MenuItem key={role} value={role} disabled={heldElsewhere(role)}>
          {ROLE_LABELS[role]}
        </MenuItem>
      ))}
    </TextField>
  );
}
RoleSelect.propTypes = {
  column: PropTypes.object,
  roles: PropTypes.object,
  onChange: PropTypes.func,
};

function RowsPicker({
  dataset,
  picks,
  onPicks,
  roles,
  onRoles,
  onNext,
  onChangeDataset,
  footer,
}) {
  const [search, setSearch] = useState("");
  const [tableBox, setTableBox] = useState(null);
  const moreRight = useMoreToTheRight(tableBox);
  const [pages, setPages] = useState(1);
  useEffect(() => setPages(1), [search]);
  const columns = useMemo(
    () =>
      (dataset?.columns || []).map((c) => ({
        id: c.key,
        name: c.label || c.key,
      })),
    [dataset],
  );
  useEffect(() => {
    if (!roles && columns.length) onRoles(guessRoles(columns));
  }, [roles, columns, onRoles]);
  const allRows = useMemo(() => allDatasetRows(dataset), [dataset]);
  const matching = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return allRows;
    return allRows.filter((r) =>
      columns.some((c) =>
        String(r[c.id] ?? "")
          .toLowerCase()
          .includes(q),
      ),
    );
  }, [allRows, columns, search]);

  if (!dataset)
    return (
      <EmptyState
        variant="no-results"
        icon="solar:database-linear"
        title={DATASET_COPY.chooseDataset}
      />
    );

  const total = dataset.rowCount;
  const count = countOf(picks, total);
  const isPicked = (id) => (picks.all ? !picks.ids.has(id) : picks.ids.has(id));
  const toggle = (id) => {
    const ids = new Set(picks.ids);
    if (ids.has(id)) ids.delete(id);
    else ids.add(id);
    onPicks({ all: picks.all, ids });
  };
  const searching = !!search.trim();
  const selectAll = () => {
    if (!searching) return onPicks({ all: true, ids: new Set() });
    const ids = new Set(picks.ids);
    matching
      .slice(0, MAX_IMPORT_CASES + 1)
      .forEach((r) => (picks.all ? ids.delete(r.__id) : ids.add(r.__id)));
    return onPicks({ all: picks.all, ids });
  };
  const shown = searching ? matching.length : total;
  const page = matching.slice(0, pages * ROWS_PAGE);
  const allShownPicked =
    matching.length > 0 && matching.every((r) => isPicked(r.__id));
  const noRequest = Boolean(roles) && !hasRequest(roles);
  const overCap = count > MAX_IMPORT_CASES;

  /* The table sits flat in the panel, with hairline rows (DS: never in a card). */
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
              sx={{ typography: "s1", fontWeight: 600, minWidth: 0 }}
            >
              {dataset.name}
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
            {DATASET_COPY.header(total, columns.length, dataset.updated)}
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
          onChange={(e) => setSearch(e.target.value)}
          inputProps={{ "aria-label": DATASET_COPY.searchRows }}
          sx={{ flex: 1, maxWidth: 280 }}
        />
        <Typography sx={{ typography: "s3", color: "text.tertiary", flex: 1 }}>
          {searching
            ? DATASET_COPY.rowMatch(matching.length, total)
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
        <Button
          size="small"
          variant="outlined"
          disabled={!shown || allShownPicked || (picks.all && !picks.ids.size)}
          onClick={selectAll}
        >
          {DATASET_COPY.selectAll(shown)}
        </Button>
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
      {noRequest || overCap ? (
        <Box sx={{ px: 1.5, pb: 1 }}>
          <Alert severity="warning">
            {noRequest ? DATASET_COPY.needsRequest : DATASET_COPY.overCap}
          </Alert>
        </Box>
      ) : null}
      {/* While columns lie past the right edge, the last ones fade out. */}
      <Box
        ref={setTableBox}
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
                    sx={{ typography: "s1", fontWeight: 600, mb: 0.5 }}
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
            {page.map((row, index) => (
              <TableRow key={row.__id} hover>
                <TableCell padding="checkbox">
                  <Checkbox
                    size="small"
                    checked={isPicked(row.__id)}
                    onChange={() => toggle(row.__id)}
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
                      {String(row[column.id] ?? "")}
                    </Typography>
                  </TableCell>
                ))}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Box>
      {!matching.length ? (
        <Typography sx={{ typography: "s3", color: "text.tertiary", p: 1.5 }}>
          {searching ? DATASET_COPY.noRowsMatch : DATASET_COPY.noRows}
        </Typography>
      ) : page.length < matching.length ? (
        <Box sx={{ p: 1, textAlign: "center" }}>
          <Button
            size="small"
            onClick={() => setPages((n) => n + 1)}
            sx={{ color: "text.secondary" }}
          >
            {DATASET_COPY.moreRows(
              Math.min(ROWS_PAGE, matching.length - page.length),
            )}
          </Button>
        </Box>
      ) : null}
    </Box>
  );
}
RowsPicker.propTypes = {
  dataset: PropTypes.object,
  picks: PropTypes.object,
  onPicks: PropTypes.func,
  roles: PropTypes.object,
  onRoles: PropTypes.func,
  onNext: PropTypes.func,
  onChangeDataset: PropTypes.func,
  footer: PropTypes.any,
};
