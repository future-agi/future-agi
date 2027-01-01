// The leaderboard editor: a name, datasets, the evals to rank by (the first
// one ranks, in its own best-first direction), and which runs to include
// (point-and-click conditions, or the same rule written as a query). A live
// line shows how many runs match and who leads.
import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Autocomplete,
  Button,
  Chip,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  TextField,
  Typography,
  useMediaQuery,
} from "@mui/material";
import OpaqueDialogTransition from "./OpaqueDialogTransition";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import Iconify from "src/components/iconify";
import { dsTypography } from "src/theme/ds-tokens";
import { compileExpression } from "src/sections/common/filters/expression";
import { useTags } from "src/sections/common/Tags/useTags";
import { previewBoard } from "./boardPreview";
import { boardToast } from "./boardToast";
import {
  useHiddenDatasetNames,
  useRememberSavedDatasets,
} from "./seenDatasets";
import {
  definitionErrors,
  hiddenDatasetToken,
  leaderboardHref,
  metricUnitNote,
  normalizeSort,
  orderWords,
  PHONE_QUERY,
  removedSourcesText,
  rulePlaceholder,
  unavailableSourcesCopy,
} from "./leaderboardModel";
import {
  bestDir,
  directionHint,
  directionOf,
  metricTitle,
} from "./metricDisplay";

// A chosen eval's chip names its own direction, so a board that mixes a score
// with a latency never reads as one rule for all.
const DIRECTION_WORDS = { up: "higher is better", down: "lower is better" };
const chipLabel = (def) => {
  const words = DIRECTION_WORDS[directionOf(def)];
  return words ? `${metricTitle(def)} · ${words}` : metricTitle(def);
};
import RunFilterRows from "./RunFilterRows.jsx";
import { clauseOf, parseRows, serializeRows } from "./runFilterRows";
import {
  boardErrorOf,
  useBoardDatasets,
  useBoardOptions,
  useCreateLeaderboard,
  useUpdateLeaderboard,
} from "./useLeaderboards";

const EMPTY = {
  name: "",
  dataset_ids: [],
  run_filter: "",
  columns: [],
  sort: null,
};

const warningChipSx = {
  bgcolor: "transparent",
  border: "1px solid",
  borderColor: "warning.main",
};

export default function LeaderboardEditor({
  open,
  onClose,
  initial,
  onSaved,
  unavailableCount = 0,
  knownDatasets,
  focusField = "name",
}) {
  // Edit datasets opens on the Datasets field; every other way in, on Name.
  const datasetsFirst = focusField === "datasets";
  const phone = useMediaQuery(PHONE_QUERY, { noSsr: true });
  const [form, setForm] = useState(EMPTY);
  // Sources the board keeps that this reader cannot open (deleted, or not
  // shared with them). The read counts them and names none, so they are
  // listed as such; a save sends only the readable ones, so the editor asks
  // for them to be removed first instead of dropping them quietly.
  const [hiddenSources, setHiddenSources] = useState(0);
  const hiddenNames = useHiddenDatasetNames(
    initial?.id,
    knownDatasets,
    unavailableCount,
    { remember: false },
  );
  const unavailableCopy = unavailableSourcesCopy(hiddenSources, hiddenNames);
  const showHiddenNames =
    hiddenSources > 0 && hiddenNames.length === hiddenSources;
  const rememberSavedDatasets = useRememberSavedDatasets();
  // How many of them Remove took off, so the toast after Save names it.
  const [removedSources, setRemovedSources] = useState(0);
  const removeRef = useRef(null);
  const undoRef = useRef(null);
  const focusNext = useRef(null);
  useEffect(() => {
    if (!open || !focusNext.current) return;
    const target = focusNext.current === "undo" ? undoRef : removeRef;
    focusNext.current = null;
    target.current?.focus();
  }, [open, hiddenSources, removedSources]);
  const [serverError, setServerError] = useState(null);
  const [touched, setTouched] = useState({});
  const [mode, setMode] = useState("rows");
  const [rows, setRows] = useState([]);
  const rowSeq = useRef(0);
  const nextId = () => {
    rowSeq.current += 1;
    return `row-${rowSeq.current}`;
  };
  // Seed the form when the dialog opens, not whenever the board is read
  // again: a refetch while it is open must not wipe the user's draft.
  const wasOpen = useRef(false);
  // The version the draft was made from: a later read must not replace it,
  // or a save would overwrite a teammate's change instead of being refused.
  const seededVersion = useRef(null);
  useEffect(() => {
    if (open && !wasOpen.current) {
      seededVersion.current = initial?.updated_at ?? null;
      const seeded = initial ? { ...EMPTY, ...initial } : EMPTY;
      setForm(seeded);
      const parsed = parseRows(seeded.run_filter, nextId);
      setRows(parsed ?? []);
      setMode(parsed ? "rows" : "query");
      setServerError(null);
      setTouched({});
      setHiddenSources(initial?.id ? unavailableCount : 0);
      setRemovedSources(0);
    }
    wasOpen.current = open;
  }, [open, initial, unavailableCount]);

  const {
    data: datasets = [],
    isLoading: datasetsLoading,
    isError: datasetsError,
    refetch: retryDatasets,
  } = useBoardDatasets();
  const opts = useBoardOptions(
    form.dataset_ids.filter((id) => datasets.some((d) => d.id === id)),
    datasets,
  );
  const defsByKey = useMemo(
    () => Object.fromEntries(opts.columns.map((c) => [c.key, c])),
    [opts.columns],
  );
  const create = useCreateLeaderboard();
  const update = useUpdateLeaderboard();
  const saving = create.isPending || update.isPending;
  // L7c g1 (wlb:editor): the example rule names a tag this workspace has.
  const { data: tagReg } = useTags({ enabled: open });
  const placeholder = rulePlaceholder(tagReg?.tags);

  const filterError = useMemo(() => {
    const text = form.run_filter.trim();
    if (!text || opts.loading) return null;
    const res = compileExpression(text, opts.catalog);
    return res.error ? res.error.message : null;
  }, [form.run_filter, opts.catalog, opts.loading]);

  const sort = normalizeSort(form.sort, form.columns, defsByKey);
  const errors = {
    ...definitionErrors(form, {
      datasetIds:
        datasetsLoading || datasetsError
          ? null
          : new Set(datasets.map((d) => d.id)),
      columnKeys: opts.loading ? null : new Set(opts.columns.map((c) => c.key)),
    }),
    ...(filterError ? { run_filter: filterError } : {}),
    ...(serverError?.errors ?? {}),
  };
  const shown = (k) =>
    touched.all || touched[k] || serverError ? errors[k] : null;
  const touch = (k) => setTouched((t) => ({ ...t, [k]: true }));
  const set = (patch) => {
    setServerError(null);
    setForm((f) => ({ ...f, ...patch }));
  };
  const setFilterRows = (next) => {
    setRows(next);
    set({ run_filter: serializeRows(next) });
  };
  const canShowRows = parseRows(form.run_filter) !== null;

  // A condition row with no value is not part of the filter; never save as if
  // it were, so Save waits until the row is filled in or removed.
  const rowsIncomplete = mode === "rows" && rows.some((r) => !clauseOf(r));
  const incomplete =
    rowsIncomplete ||
    !form.name.trim() ||
    !form.dataset_ids.length ||
    !form.columns.length;

  // What Create is waiting for, in the order the form asks for it.
  const missing = [
    !form.name.trim() && "a name",
    !form.dataset_ids.length && "a dataset",
    !form.columns.length && "an eval to rank by",
    rowsIncomplete && "a value for the empty condition",
  ].filter(Boolean);
  const todo = [
    missing.length &&
      `add ${
        missing.length > 1
          ? `${missing.slice(0, -1).join(", ")} and ${missing.at(-1)}`
          : missing[0]
      }`,
    hiddenSources > 0 &&
      `remove ${hiddenSources === 1 ? "the dataset" : "the datasets"} you can't open`,
  ].filter(Boolean);
  const missingText = `To ${initial?.id ? "save" : "create"}, ${todo.join(
    " and ",
  )}.`;

  // A direction chosen from the board header stays while the ranking metric
  // is unchanged; a new ranking metric starts best-first.
  const keepDir =
    initial?.sort?.column === sort.column &&
    ["asc", "desc"].includes(initial?.sort?.dir);
  const rankingDir = keepDir ? initial.sort.dir : sort.dir;

  const save = async () => {
    setTouched({ all: true });
    const { name, dataset_ids, run_filter, columns } = form;
    const body = {
      name,
      dataset_ids,
      run_filter,
      columns,
      sort: { column: sort.column, dir: rankingDir },
    };
    // An edit names the version it was made from, so a newer save by someone
    // else is refused (409) instead of silently reverted.
    if (initial?.id && seededVersion.current)
      body.updated_at = seededVersion.current;
    if (
      saving ||
      hiddenSources > 0 ||
      datasetsLoading ||
      datasetsError ||
      Object.keys(errors).length ||
      opts.loading ||
      opts.error
    )
      return;
    try {
      const res = initial?.id
        ? await update.mutateAsync({ id: initial.id, ...body })
        : await create.mutateAsync(body);
      const saved = res?.data?.result;
      rememberSavedDatasets(saved);
      const savedId = saved?.definition?.id;
      if (initial?.id)
        boardToast(
          removedSources
            ? `Leaderboard saved. ${removedSourcesText(removedSources)}.`
            : "Leaderboard saved",
        );
      else
        boardToast("Leaderboard created", savedId && leaderboardHref(savedId));
      onSaved?.(saved);
      onClose();
    } catch (e) {
      setServerError(boardErrorOf(e));
    }
  };

  const chosenDatasets = form.dataset_ids.map(
    (id) =>
      datasets.find((d) => d.id === id) ??
      (datasetsLoading || datasetsError
        ? knownDatasets?.find((d) => d.id === id)
        : undefined) ?? {
        id,
        name: hiddenDatasetToken(),
        hidden: true,
      },
  );
  const chosenColumns = form.columns
    .map((c) => defsByKey[c.key] ?? { key: c.key, label: c.label ?? c.key })
    .filter(Boolean);
  const rankDef = defsByKey[sort.column];
  // Rank by lists the chosen datasets' evals, so it waits for a dataset.
  const rankByDisabled = !form.dataset_ids.length;
  const rankingHelp = rankDef
    ? `Ranked by ${metricTitle(rankDef)}, ${orderWords(rankDef, rankingDir)}.${
        chosenColumns.length > 1 ? " Click a chip to rank by it instead." : ""
      }`
    : null;

  // The live line needs the runs the options read already holds.
  const preview = useMemo(() => {
    if (
      !Array.isArray(opts.runs) ||
      opts.loading ||
      opts.error ||
      filterError ||
      !form.dataset_ids.length ||
      !rankDef
    )
      return null;
    return previewBoard({
      runs: opts.runs,
      filter: form.run_filter,
      rankDef,
      columns: opts.columns,
      datasetNames: Object.fromEntries(datasets.map((d) => [d.id, d.name])),
    });
  }, [
    opts.runs,
    opts.loading,
    opts.error,
    opts.columns,
    filterError,
    form.dataset_ids.length,
    form.run_filter,
    rankDef,
    datasets,
  ]);
  const liveLine =
    preview && !preview.error
      ? `${preview.matched} run${preview.matched === 1 ? "" : "s"} match${
          preview.leader
            ? ` · leader: ${preview.leader.name} (${preview.leader.text})`
            : ""
        }`
      : null;

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      fullWidth
      maxWidth="sm"
      fullScreen={phone}
      TransitionComponent={OpaqueDialogTransition}
      // The surface is set at mount, not by a transition.
      PaperProps={{
        sx: {
          bgcolor: (t) =>
            t.palette.background.overlay ?? t.palette.background.paper,
        },
      }}
    >
      {/* Header, labels and actions follow the Save version dialog: a bold
          title, labels above the fields with no required asterisk, the one
          optional section marked "(optional)", and an outlined Cancel. */}
      <DialogTitle
        sx={{ p: 2, pb: 1, typography: "m2", fontWeight: "fontWeightBold" }}
      >
        {initial?.id ? "Edit leaderboard" : "New leaderboard"}
      </DialogTitle>
      <DialogContent sx={{ px: 2, pb: 1 }}>
        <Stack
          gap={2}
          sx={{
            pt: 1,
            // Room under the live match line, above the footer.
            pb: "16px",
            // A focused label keeps the same left edge as the rest and no
            // filled band behind it (the form's focus style pads and fills it).
            "& .MuiFormLabel-root.MuiInputLabel-shrink.Mui-focused.Mui-focused":
              { padding: 0, backgroundColor: "transparent" },
          }}
          data-testid="leaderboard-editor"
        >
          <TextField
            label="Name"
            size="small"
            value={form.name}
            onChange={(e) => set({ name: e.target.value })}
            onBlur={() => touch("name")}
            error={!!shown("name")}
            helperText={shown("name") || undefined}
            required
            InputLabelProps={{ required: false }}
            autoFocus={!datasetsFirst}
          />
          <Autocomplete
            multiple
            size="small"
            options={[
              ...datasets,
              ...chosenDatasets.filter(
                (d) => !datasets.some((item) => item.id === d.id),
              ),
            ]}
            value={chosenDatasets}
            getOptionLabel={(d) => d.name}
            isOptionEqualToValue={(a, b) => a.id === b.id}
            onChange={(_, v) => set({ dataset_ids: v.map((d) => d.id) })}
            renderTags={(v, getTagProps) =>
              v.map((d, i) => (
                <Chip
                  size="small"
                  label={d.name}
                  {...getTagProps({ index: i })}
                  key={d.id}
                  {...(d.hidden && {
                    color: "warning",
                    variant: "outlined",
                    sx: warningChipSx,
                  })}
                />
              ))
            }
            renderInput={(params) => (
              <TextField
                {...params}
                label="Datasets"
                InputProps={{
                  ...params.InputProps,
                  // These sources have no selectable IDs in the read.
                  startAdornment: showHiddenNames ? (
                    <>
                      {params.InputProps.startAdornment}
                      {hiddenNames.map((name, index) => (
                        <Chip
                          key={`${index}:${name}`}
                          size="small"
                          label={hiddenDatasetToken(name)}
                          color="warning"
                          variant="outlined"
                          sx={{
                            m: "3px",
                            maxWidth: "calc(100% - 6px)",
                            ...warningChipSx,
                          }}
                        />
                      ))}
                    </>
                  ) : (
                    params.InputProps.startAdornment
                  ),
                }}
                autoFocus={datasetsFirst}
                required
                InputLabelProps={{
                  ...params.InputLabelProps,
                  required: false,
                }}
                placeholder={
                  chosenDatasets.length ? undefined : "Choose datasets"
                }
                error={!!shown("dataset_ids")}
                helperText={
                  shown("dataset_ids") || "Runs on any of these datasets"
                }
              />
            )}
          />
          {hiddenSources > 0 && (
            <Alert
              severity="warning"
              data-testid="leaderboard-editor-hidden-sources"
              action={
                <Button
                  color="inherit"
                  size="small"
                  variant="outlined"
                  data-testid="leaderboard-editor-remove-hidden"
                  aria-label={unavailableCopy.removeLabel}
                  ref={removeRef}
                  onClick={() => {
                    setServerError(null);
                    focusNext.current = "undo";
                    setRemovedSources(hiddenSources);
                    setHiddenSources(0);
                  }}
                >
                  Remove
                </Button>
              }
              sx={{ alignItems: "center" }}
            >
              <Typography
                variant="body2"
                sx={{
                  fontWeight: "fontWeightSemiBold",
                  overflowWrap: "anywhere",
                }}
              >
                {unavailableCopy.label}
              </Typography>
              <Typography variant="body2" color="text.secondary">
                {unavailableCopy.reason}
              </Typography>
            </Alert>
          )}
          {removedSources > 0 && (
            <Alert
              severity="info"
              data-testid="leaderboard-editor-removed"
              action={
                <Button
                  color="inherit"
                  size="small"
                  ref={undoRef}
                  data-testid="leaderboard-editor-undo-remove"
                  onClick={() => {
                    setServerError(null);
                    focusNext.current = "remove";
                    setHiddenSources(removedSources);
                    setRemovedSources(0);
                  }}
                >
                  Undo
                </Button>
              }
              sx={{ alignItems: "center" }}
            >
              <Typography variant="body2">
                Removed from this draft. Saving applies it.
              </Typography>
            </Alert>
          )}
          <Stack gap={2}>
            <Autocomplete
              multiple
              size="small"
              disabled={rankByDisabled}
              options={opts.columns}
              value={chosenColumns}
              getOptionLabel={(c) => metricTitle(c)}
              isOptionEqualToValue={(a, b) => a.key === b.key}
              onChange={(_, v) =>
                // Keep the stored label of every column that stays selected.
                // Removing the ranking column ranks by the first one left.
                set({
                  columns: v.map((c) => ({
                    key: c.key,
                    label:
                      form.columns.find((x) => x.key === c.key)?.label ?? null,
                  })),
                  ...(v.some((c) => c.key === form.sort?.column)
                    ? {}
                    : { sort: null }),
                })
              }
              renderTags={(v, getTagProps) =>
                v.map((c, i) => {
                  const ranks = c.key === sort.column;
                  return (
                    <Chip
                      size="small"
                      label={chipLabel(c)}
                      color={ranks ? "primary" : "default"}
                      variant={ranks ? "filled" : "outlined"}
                      icon={
                        ranks ? (
                          <Iconify
                            icon="solar:medal-ribbon-linear"
                            width={13}
                          />
                        ) : undefined
                      }
                      title={
                        ranks ? "Ranks the board" : "Click to rank by this eval"
                      }
                      onClick={() =>
                        set({
                          sort: {
                            column: c.key,
                            dir: bestDir(defsByKey[c.key]),
                          },
                        })
                      }
                      data-testid="leaderboard-rank-chip"
                      data-ranks={ranks ? "true" : "false"}
                      {...getTagProps({ index: i })}
                      key={c.key}
                    />
                  );
                })
              }
              renderOption={(props, c) => (
                <li {...props} key={c.key}>
                  <Stack
                    direction="row"
                    justifyContent="space-between"
                    sx={{ width: "100%" }}
                  >
                    <span>
                      {metricTitle(c)}
                      <Typography
                        component="span"
                        variant="caption"
                        color="text.secondary"
                        sx={{ ml: 1 }}
                      >
                        {[directionHint(c), metricUnitNote(c)]
                          .filter(Boolean)
                          .join(" · ")}
                      </Typography>
                    </span>
                    {form.dataset_ids.length > 1 && (
                      <Typography variant="caption" color="text.secondary">
                        {`${c.datasets} of ${form.dataset_ids.length} datasets`}
                      </Typography>
                    )}
                  </Stack>
                </li>
              )}
              renderInput={(params) => (
                <TextField
                  {...params}
                  label="Rank by"
                  required
                  InputLabelProps={{
                    ...params.InputLabelProps,
                    required: false,
                  }}
                  placeholder={
                    chosenColumns.length
                      ? undefined
                      : form.dataset_ids.length
                        ? "Choose evals"
                        : "Choose datasets first, then evals"
                  }
                  error={!!shown("columns")}
                  helperText={
                    shown("columns") ||
                    (rankByDisabled
                      ? "Pick a dataset first to see its evals"
                      : rankingHelp ??
                        (chosenColumns.length
                          ? undefined
                          : "The first eval you pick ranks the board"))
                  }
                  FormHelperTextProps={{
                    "data-testid": rankingHelp
                      ? "leaderboard-sort-direction"
                      : "leaderboard-rank-help",
                  }}
                />
              )}
            />
          </Stack>
          <Stack gap={1} data-testid="leaderboard-filter-block">
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
            >
              <Typography
                sx={{ ...dsTypography.label_md, color: "text.primary" }}
                data-testid="leaderboard-filter-label"
              >
                Only include runs where (optional)
              </Typography>
              {mode === "rows" ? (
                <Button
                  size="small"
                  onClick={() => setMode("query")}
                  data-testid="leaderboard-filter-mode"
                >
                  Write as query
                </Button>
              ) : (
                <Button
                  size="small"
                  disabled={!canShowRows}
                  onClick={() => {
                    setRows(parseRows(form.run_filter, nextId) ?? []);
                    setMode("rows");
                  }}
                  data-testid="leaderboard-filter-mode"
                >
                  {canShowRows
                    ? "Use conditions"
                    : "Too complex for conditions"}
                </Button>
              )}
            </Stack>
            {mode === "rows" ? (
              <RunFilterRows
                rows={rows}
                onChange={setFilterRows}
                nextId={nextId}
              />
            ) : (
              <TextField
                size="small"
                value={form.run_filter}
                onChange={(e) => set({ run_filter: e.target.value })}
                placeholder={placeholder}
                error={!!errors.run_filter}
                helperText={
                  errors.run_filter ||
                  (form.run_filter.trim()
                    ? "Finished runs that match, read again on every visit"
                    : "Empty: every finished run on these datasets")
                }
                inputProps={{
                  "aria-label": "Runs where",
                  style: { fontFamily: "monospace" },
                }}
              />
            )}
            {rowsIncomplete && (
              <Typography
                variant="caption"
                color="error.main"
                data-testid="leaderboard-rows-incomplete"
              >
                Fill in or remove the empty condition.
              </Typography>
            )}
            {mode === "rows" && errors.run_filter && (
              <Typography variant="caption" color="error.main">
                {errors.run_filter}
              </Typography>
            )}
            {liveLine && (
              <Typography
                variant="body2"
                color="text.secondary"
                aria-live="polite"
                data-testid="leaderboard-live-line"
              >
                {liveLine}
              </Typography>
            )}
          </Stack>
          {datasetsError && (
            <Stack gap={1}>
              <Typography variant="body2" color="error.main">
                Could not load datasets.
              </Typography>
              <Button onClick={() => retryDatasets()}>Retry datasets</Button>
            </Stack>
          )}
          {opts.error && (
            <Stack gap={1}>
              <Typography variant="body2" color="error.main">
                Could not load dataset metrics.
              </Typography>
              <Button onClick={() => opts.retry?.()}>
                Retry dataset metrics
              </Button>
            </Stack>
          )}
          {serverError?.message && (
            <Typography variant="body2" color="error.main">
              {serverError.message}
            </Typography>
          )}
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 2, pb: 2, pt: 1, flexWrap: "wrap", gap: 1 }}>
        {todo.length > 0 && (
          <Typography
            variant="caption"
            color="text.secondary"
            data-testid="leaderboard-create-hint"
            sx={{ flex: "1 1 200px" }}
          >
            {missingText}
          </Typography>
        )}
        <Stack
          direction="row"
          gap={1}
          sx={{ ml: "auto", width: phone ? "100%" : "auto" }}
        >
          <Button
            size={phone ? "medium" : "small"}
            variant="outlined"
            color="inherit"
            onClick={onClose}
            sx={{ px: 3, flex: phone ? 1 : "none" }}
          >
            Cancel
          </Button>
          <Button
            size={phone ? "medium" : "small"}
            variant="contained"
            color="primary"
            onClick={save}
            sx={{ flex: phone ? 1 : "none" }}
            disabled={
              saving ||
              incomplete ||
              hiddenSources > 0 ||
              datasetsLoading ||
              datasetsError ||
              opts.loading ||
              !!opts.error ||
              !!filterError
            }
          >
            {saving
              ? initial?.id
                ? "Saving…"
                : "Creating…"
              : initial?.id
                ? "Save"
                : "Create leaderboard"}
          </Button>
        </Stack>
      </DialogActions>
    </ClosableDialog>
  );
}

LeaderboardEditor.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  initial: PropTypes.object,
  onSaved: PropTypes.func,
  unavailableCount: PropTypes.number,
  focusField: PropTypes.oneOf(["name", "datasets"]),
  knownDatasets: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string, name: PropTypes.string }),
  ),
};
