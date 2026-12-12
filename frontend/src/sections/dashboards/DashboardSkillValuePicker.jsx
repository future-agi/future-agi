import { useCallback, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  Checkbox,
  CircularProgress,
  ClickAwayListener,
  Divider,
  FormControlLabel,
  InputAdornment,
  Paper,
  Popper,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  runtimeErrorKind,
  useRuntimeFilterValues,
} from "src/api/skills/runtime";
import { useSkillV11Scope } from "src/api/skills/testing";
import {
  FILTER_STRING_MAX_UTF8_BYTES,
  getUtf8ByteLength,
} from "src/api/contracts/filter-contract";
import { FILTER_CONTRACT } from "src/api/contracts/filter-contract.generated";
import { FILTER_VALUE_SEARCH_DEBOUNCE_MS } from "src/config/runtime_limits";
import { useDebounce } from "src/hooks/use-debounce";
import {
  dashboardSkillFields,
  getDashboardSkillWindowState,
} from "./dashboardSkillFilters";

// What the popup needs from the element it opens from: focus to return to
// on Escape, and a containment check for clicks.
const anchorElementProp = PropTypes.shape({
  focus: PropTypes.func,
  contains: PropTypes.func,
});

/**
 * Popup shell for the widget filter value pickers (the generic one and the
 * skill one). Escape closes it and hands focus back to the control that
 * opened it. If nothing inside takes focus when it opens, as in a popup that
 * only shows a message, the shell focuses itself so Escape still works from
 * the keyboard.
 */
export function FilterValuePickerFrame({ anchorEl, onClose, children }) {
  // Kept in state rather than a ref: the Popper's portal mounts the Paper
  // only after this component's own effects have run.
  const [surface, setSurface] = useState(null);

  useEffect(() => {
    // The popup is not positioned yet, so taking focus must not scroll.
    if (surface && !surface.contains(document.activeElement)) {
      surface.focus({ preventScroll: true });
    }
  }, [surface]);

  const closeOnEscape = (event) => {
    if (event.key !== "Escape") return;
    event.stopPropagation();
    onClose?.(event);
    anchorEl?.focus?.();
  };

  const closeOnClickAway = (event) => {
    // A newly added filter opens this picker by itself about 150 ms after it
    // renders, so a click on the trigger can arrive while the popup is
    // already open. Treated as a click away, it would close the popup in the
    // same event that reopens it, and the close would win. The trigger owns
    // the popup, so a click on it never counts as away.
    if (anchorEl?.contains?.(event.target)) return;
    onClose?.(event);
  };

  return (
    <Popper
      open={Boolean(anchorEl)}
      anchorEl={anchorEl}
      placement="bottom-start"
      sx={{ zIndex: 1400 }}
    >
      <ClickAwayListener onClickAway={closeOnClickAway}>
        <Paper
          ref={setSurface}
          tabIndex={-1}
          elevation={8}
          onKeyDown={closeOnEscape}
          sx={{
            width: 300,
            display: "flex",
            flexDirection: "column",
            outline: "none",
          }}
        >
          {children}
        </Paper>
      </ClickAwayListener>
    </Popper>
  );
}

FilterValuePickerFrame.propTypes = {
  anchorEl: anchorElementProp,
  onClose: PropTypes.func,
  children: PropTypes.node,
};

const VALUES_PER_PAGE = 10;
const MAX_SEARCH_CHARS = 200;
// setTimeout cannot wait longer than a signed 32-bit number of milliseconds.
const LONGEST_TIMER_MS = 2 ** 31 - 1;
const FOCUS_TARGETS = "input:not(:disabled), button:not(:disabled)";

const COPY = {
  needsProject: "Select one observability project to see skill values.",
  unavailable: "Skill values are unavailable.",
  expired: "This page has expired.",
  loading: "Loading skill values…",
  empty: "No values found",
  windowPending: "Skill values for this time range will appear shortly.",
  windowInvalid:
    "Select a valid time range of up to 30 days to see skill values.",
  reselect: "Choose new values to replace the saved filter.",
  placeholder: "Select value...",
  unnamedAgent: "Unnamed agent",
};

// Messages for the read failures that have one; any other failure shows
// COPY.unavailable.
const FAILURE_COPY = {
  denied: "You cannot view skill values for this project.",
  slow: "This took too long. Try a shorter time range.",
};

const MAX_VALUES = FILTER_CONTRACT.limits.maxValues;
const MAX_CONFIG_BYTES = FILTER_CONTRACT.limits.configMaxUtf8Bytes;
const MAX_VALUE_BYTES = FILTER_STRING_MAX_UTF8_BYTES;

const withGrouping = (count) => count.toLocaleString("en-US");
const isTooLong = (value) => getUtf8ByteLength(value) > MAX_VALUE_BYTES;

// UTF-8 size of the SKILL predicate these values would be saved as.
function predicateBytes(values, operator) {
  const predicate = {
    col_type: "SKILL",
    filter_type: "text",
    filter_op: operator === "not_contains" ? "not_in" : "in",
    filter_value: values,
  };
  return getUtf8ByteLength(JSON.stringify(predicate));
}

// What a lookup row shows. An agent recorded without a name is a real
// value, the empty string, and gets a readable label.
function valueLabel(field, option) {
  if (field === "skill.agent" && option.value === "") {
    return COPY.unnamedAgent;
  }
  return option.label || String(option.value ?? "");
}

// Saved values stay chosen without being listed: they may not occur in this
// window, and their stored text is not a display label.
function initialDraft(filter, reselect) {
  const saved = !reselect && Array.isArray(filter.value) ? filter.value : [];
  return new Map(saved.map((value) => [value, null]));
}

/**
 * The lookup window, fixed while the picker is open because every cursor is
 * bound to it. When the window is empty only because its end is held back
 * for clock skew, it is worked out again once that wait is over.
 */
function useLookupWindow(preset, customRange) {
  const [state, setState] = useState(() =>
    getDashboardSkillWindowState(preset, customRange),
  );

  useEffect(() => {
    const { retryAt } = state;
    if (retryAt == null) return undefined;
    // Re-armed for every new state object: a wait capped at the timer limit
    // wakes up early with the same retryAt and must schedule the next one.
    const wait = Math.min(Math.max(retryAt - Date.now(), 0), LONGEST_TIMER_MS);
    const wakeUp = setTimeout(
      () => setState(getDashboardSkillWindowState(preset, customRange)),
      wait,
    );
    return () => clearTimeout(wakeUp);
  }, [state, preset, customRange]);

  return state;
}

/** One search's cursor-paged list of values, with paging and Add. */
function SkillValueList({
  lookup,
  searching,
  draft,
  operator,
  onToggle,
  onAdd,
}) {
  // A cursor is bound to this exact read, so the list keeps the trail of
  // cursors that reached each page. The first page has none.
  const [trail, setTrail] = useState([null]);
  const cursor = trail[trail.length - 1];
  const values = useRuntimeFilterValues({
    projectId: lookup.projectId,
    field: lookup.field,
    loadResult: lookup.loadResult === "failed" ? "failed" : undefined,
    from: lookup.from,
    to: lookup.to,
    q: lookup.q,
    cursor,
    limit: VALUES_PER_PAGE,
  });
  const { refetch } = values;
  const listRef = useRef(null);
  const rereadFirstPage = useRef(false);
  const keepFocusInList = useRef(false);
  const busy = searching || values.isPending || values.isFetching;
  const failed = values.isError;

  useEffect(() => {
    if (cursor != null || !rereadFirstPage.current) return;
    rereadFirstPage.current = false;
    // A cached first page may be the one that issued the expired cursor, so
    // it is read again rather than reused.
    void refetch({ cancelRefetch: false });
  }, [refetch, cursor]);

  useEffect(() => {
    if (busy || !keepFocusInList.current) return;
    // Paging and retrying remove the button that had focus. Once the new
    // content is in place, focus goes back inside the list. A cached page can
    // be ready without loading at all, hence the cursor dependency.
    keepFocusInList.current = false;
    const list = listRef.current;
    (list?.querySelector(FOCUS_TARGETS) ?? list)?.focus();
  }, [busy, cursor]);

  const withListFocus = (change) => {
    keepFocusInList.current = true;
    change();
  };
  const nextCursor = busy || failed ? null : (values.data?.nextCursor ?? null);
  const hasNextPage = Boolean(nextCursor);
  const showNextPage = () =>
    withListFocus(() => setTrail((pages) => [...pages, nextCursor]));
  const showPreviousPage = () =>
    withListFocus(() => setTrail((pages) => pages.slice(0, -1)));
  const restartFromFirstPage = () =>
    withListFocus(() => {
      rereadFirstPage.current = true;
      setTrail([null]);
    });
  const retryRead = () => withListFocus(() => void refetch());

  const rows =
    busy || failed
      ? []
      : (values.data?.values ?? []).map((option) => ({
          value: option.value,
          label: valueLabel(lookup.field, option),
        }));

  // The filter contract caps how many values a filter holds, and the UTF-8
  // size of each value and of the whole saved predicate.
  const chosen = [...draft.keys()];
  const usedBytes = predicateBytes(chosen, operator);
  const separatorBytes = chosen.length > 0 ? 1 : 0;
  const exceedsBudget = (value) =>
    !draft.has(value) &&
    usedBytes + separatorBytes + getUtf8ByteLength(JSON.stringify(value)) >
      MAX_CONFIG_BYTES;
  const canChoose = (value) =>
    draft.has(value) ||
    (draft.size < MAX_VALUES && !isTooLong(value) && !exceedsBudget(value));
  const chosenTooLong = chosen.some(isTooLong);

  const notices = [];
  if (draft.size >= MAX_VALUES) {
    notices.push(`Select up to ${MAX_VALUES} values per filter.`);
  }
  if (chosenTooLong || rows.some((row) => isTooLong(row.value))) {
    notices.push(
      `Values longer than ${withGrouping(MAX_VALUE_BYTES)} UTF-8 bytes cannot be selected.`,
    );
  }
  if (
    usedBytes > MAX_CONFIG_BYTES ||
    rows.some((row) => exceedsBudget(row.value))
  ) {
    notices.push(
      `The combined filter cannot exceed ${withGrouping(MAX_CONFIG_BYTES)} UTF-8 bytes.`,
    );
  }

  const canAdd =
    !busy &&
    !failed &&
    draft.size > 0 &&
    draft.size <= MAX_VALUES &&
    !chosenTooLong &&
    usedBytes <= MAX_CONFIG_BYTES;
  const addSelection = () => {
    // A kept value gains its label when the current page lists it.
    const labelled = new Map(draft);
    rows.forEach(({ value, label }) => {
      if (labelled.has(value)) labelled.set(value, label);
    });
    onAdd(labelled);
  };

  let body;
  if (busy) {
    body = (
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        sx={{ px: 1.5, py: 1 }}
      >
        <CircularProgress size={14} aria-hidden />
        <Typography role="status" variant="s1" color="text.secondary">
          {COPY.loading}
        </Typography>
      </Stack>
    );
  } else if (failed) {
    const kind = runtimeErrorKind(values.error);
    // A rejected cursor page means the cursor has expired; the first page
    // can still be read again.
    const expired = kind === "invalid" && cursor != null;
    body = (
      <Stack spacing={1} alignItems="flex-start" sx={{ px: 1.5, py: 1 }}>
        <Typography role="status" variant="s1" color="text.secondary">
          {expired ? COPY.expired : (FAILURE_COPY[kind] ?? COPY.unavailable)}
        </Typography>
        {kind !== "denied" && (
          <Button
            size="small"
            onClick={expired ? restartFromFirstPage : retryRead}
          >
            {expired ? "Restart at first page" : "Retry"}
          </Button>
        )}
      </Stack>
    );
  } else if (rows.length === 0) {
    body = (
      <Typography
        role="status"
        variant="s1"
        color="text.disabled"
        sx={{ display: "block", px: 1.5, py: 1 }}
      >
        {COPY.empty}
      </Typography>
    );
  } else {
    body = rows.map(({ value, label }) => {
      const checked = draft.has(value);
      return (
        <FormControlLabel
          key={`${typeof value}:${String(value)}`}
          control={
            <Checkbox
              size="small"
              checked={checked}
              disabled={!canChoose(value)}
              onChange={() => onToggle(value, label)}
              sx={{ p: 0 }}
            />
          }
          label={
            <Typography
              variant="s1"
              noWrap
              title={label}
              sx={{ minWidth: 0 }}
            >
              {label}
            </Typography>
          }
          sx={{
            display: "flex",
            gap: 1,
            mx: 0,
            px: 1.5,
            py: 0.75,
            minWidth: 0,
            bgcolor: checked ? "action.selected" : "transparent",
            "&:hover": { bgcolor: "action.hover" },
          }}
        />
      );
    });
  }

  return (
    <>
      <Box
        ref={listRef}
        role="group"
        aria-label="Skill values"
        aria-busy={busy}
        tabIndex={-1}
        sx={{ maxHeight: 240, overflowY: "auto", py: 0.5, outline: "none" }}
      >
        {body}
      </Box>
      {(trail.length > 1 || hasNextPage) && (
        <Stack
          direction="row"
          justifyContent="space-between"
          sx={{ px: 1, py: 0.5 }}
        >
          <Button
            size="small"
            disabled={busy || trail.length === 1}
            onClick={showPreviousPage}
          >
            Previous page
          </Button>
          <Button size="small" disabled={!hasNextPage} onClick={showNextPage}>
            Next page
          </Button>
        </Stack>
      )}
      {notices.length > 0 && (
        <Stack spacing={0.5} sx={{ px: 1.5, py: 1 }}>
          {notices.map((notice) => (
            <Typography
              key={notice}
              role="status"
              variant="s3"
              color="text.secondary"
            >
              {notice}
            </Typography>
          ))}
        </Stack>
      )}
      <Box sx={{ p: 1.5, borderTop: 1, borderColor: "divider" }}>
        <Button
          fullWidth
          variant="contained"
          disabled={!canAdd}
          onClick={addSelection}
        >
          Add
        </Button>
      </Box>
    </>
  );
}

/** Search field and draft selection over the lookup's pages. */
function SkillValueSearch({ filter, lookup, reselect, timeRange, onAdd }) {
  const { bounds, retryAt } = useLookupWindow(
    timeRange.preset,
    timeRange.customRange,
  );
  const [term, setTerm] = useState("");
  const settledTerm = useDebounce(term, FILTER_VALUE_SEARCH_DEBOUNCE_MS);
  const [draft, setDraft] = useState(() => initialDraft(filter, reselect));

  if (!bounds) {
    return (
      <Typography
        role="status"
        variant="s1"
        color="text.secondary"
        sx={{ display: "block", p: 1.5 }}
      >
        {retryAt == null ? COPY.windowInvalid : COPY.windowPending}
      </Typography>
    );
  }

  const toggleChoice = (value, label) =>
    setDraft((current) => {
      const next = new Map(current);
      if (!next.delete(value)) next.set(value, label);
      return next;
    });

  return (
    <>
      <Stack spacing={1} sx={{ p: 1.5 }}>
        {reselect && (
          <Typography variant="s3" color="text.secondary">
            {COPY.reselect}
          </Typography>
        )}
        <TextField
          autoFocus
          fullWidth
          size="small"
          placeholder="Search..."
          value={term}
          onChange={(event) =>
            setTerm(event.target.value.slice(0, MAX_SEARCH_CHARS))
          }
          inputProps={{
            maxLength: MAX_SEARCH_CHARS,
            "aria-label": "Search skill values",
          }}
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <Iconify
                  icon="solar:magnifier-linear"
                  width={16}
                  sx={{ color: "text.disabled" }}
                />
              </InputAdornment>
            ),
          }}
        />
      </Stack>
      <Divider />
      {/* A new search starts again from its own first page. */}
      <SkillValueList
        key={settledTerm}
        lookup={{ ...lookup, ...bounds, q: settledTerm }}
        searching={term !== settledTerm}
        draft={draft}
        operator={filter.operator}
        onToggle={toggleChoice}
        onAdd={onAdd}
      />
    </>
  );
}

/** The value chip, and the popup it opens (or a message in its place). */
function SkillValueChip({ notice, ...control }) {
  const { filter, open, anchorEl, innerRef } = control;
  const [chipNode, setChipNode] = useState(null);
  const [resolvedLabels, setResolvedLabels] = useState(() => new Map());
  // A callback ref updates the editor's anchor registry in the same commit
  // as the DOM; an effect could run after a sibling registered a new anchor.
  const attachChip = useCallback(
    (node) => {
      setChipNode(node);
      innerRef?.(node);
    },
    [innerRef],
  );

  // Labels come only from reads made while the picker was open. They are
  // dropped each time it opens, so the chip never shows a label that the
  // current read did not return.
  useEffect(() => {
    if (open) setResolvedLabels(new Map());
  }, [open]);

  const chosen = Array.isArray(filter.value) ? filter.value : [];
  const labelled =
    !open &&
    chosen.length > 0 &&
    chosen.every((value) => Boolean(resolvedLabels.get(value)));
  let chipText = COPY.placeholder;
  if (labelled) {
    chipText = chosen.map((value) => resolvedLabels.get(value)).join(", ");
  } else if (chosen.length > 0) {
    chipText = `${chosen.length} selected`;
  }
  const popupAnchor = anchorEl ?? chipNode;

  const addChosenValues = (selection) => {
    setResolvedLabels(selection);
    control.onApply([...selection.keys()]);
  };

  return (
    <>
      {!anchorEl && (
        <ButtonBase
          ref={attachChip}
          onClick={control.onClick}
          aria-expanded={Boolean(open)}
          sx={{
            flex: 1,
            minWidth: 0,
            justifyContent: "flex-start",
            borderRadius: 0.5,
            "&:hover .skill-filter-value": { color: "primary.main" },
            "&.Mui-focusVisible": {
              outline: "2px solid",
              outlineColor: "primary.main",
              outlineOffset: 2,
            },
          }}
        >
          <Typography
            className="skill-filter-value"
            variant={control.variant === "caption" ? "s3" : "s1"}
            noWrap
            sx={{ color: chosen.length ? "text.primary" : "text.disabled" }}
          >
            {chipText}
          </Typography>
        </ButtonBase>
      )}
      {open && popupAnchor && (
        <FilterValuePickerFrame
          anchorEl={popupAnchor}
          onClose={control.onClose}
        >
          {notice ? (
            <Typography
              role="status"
              variant="s1"
              color="text.secondary"
              sx={{ display: "block", p: 1.5 }}
            >
              {notice}
            </Typography>
          ) : (
            <SkillValueSearch
              filter={filter}
              lookup={control.lookup}
              reselect={control.reselect}
              timeRange={control.timeRange}
              onAdd={addChosenValues}
            />
          )}
        </FilterValuePickerFrame>
      )}
    </>
  );
}

/** The chip, rebuilt from scratch whenever the reader's access changes. */
function AccessScopedChip({ scopeKey, ...chipProps }) {
  const access = useSkillV11Scope();
  // A new principal or scope starts a new draft and forgets resolved labels.
  const accessKey = JSON.stringify([access.identity, access.enabled, scopeKey]);
  return (
    <SkillValueChip
      key={accessKey}
      {...chipProps}
      notice={access.enabled ? null : COPY.unavailable}
    />
  );
}

/**
 * Value control for a dashboard skill filter: a chip that opens a bounded,
 * cursor-paged picker over the skills filter-values read. The read runs only
 * for one resolved project, a valid time window and an authenticated scope.
 * With `anchorEl` the picker opens from that element and no chip is shown.
 */
export default function DashboardSkillValuePicker({
  filter,
  enabled = false,
  projectId,
  loadResult,
  reselect = false,
  timePreset,
  customDateRange,
  ownerKey,
  anchorEl,
  innerRef,
  onClick,
  open = false,
  onClose,
  onApply,
  variant,
}) {
  const lookupField = dashboardSkillFields.find(
    (entry) => entry.id === filter.id,
  )?.field;
  const chipProps = {
    filter,
    lookup: { projectId, field: lookupField, loadResult },
    reselect,
    timeRange: { preset: timePreset, customRange: customDateRange },
    anchorEl,
    innerRef,
    onClick,
    open,
    onClose,
    onApply,
    variant,
  };

  if (!enabled || !lookupField || !projectId) {
    const notice =
      enabled && lookupField ? COPY.needsProject : COPY.unavailable;
    return <SkillValueChip {...chipProps} notice={notice} />;
  }
  // Anything that changes what the picker reads, or for whom, starts it over.
  const scopeKey = JSON.stringify([
    ownerKey,
    projectId,
    lookupField,
    filter.group,
    loadResult,
    timePreset,
    customDateRange,
  ]);
  return <AccessScopedChip {...chipProps} scopeKey={scopeKey} />;
}

const skillFilterProp = PropTypes.shape({
  id: PropTypes.string,
  value: PropTypes.array,
  operator: PropTypes.oneOf(["contains", "not_contains"]),
  group: PropTypes.number,
});

const loadResultProp = PropTypes.oneOf(["loaded", "failed"]);

// Props a chip takes whether or not the lookup can run.
const CONTROL_PROP_TYPES = {
  filter: skillFilterProp.isRequired,
  reselect: PropTypes.bool,
  anchorEl: anchorElementProp,
  innerRef: PropTypes.func,
  onClick: PropTypes.func,
  open: PropTypes.bool,
  onClose: PropTypes.func,
  onApply: PropTypes.func.isRequired,
  variant: PropTypes.oneOf(["caption", "body2"]),
};

const lookupProp = PropTypes.shape({
  projectId: PropTypes.string,
  field: PropTypes.string,
  loadResult: loadResultProp,
});

const timeRangeProp = PropTypes.shape({
  preset: PropTypes.string,
  customRange: PropTypes.array,
});

DashboardSkillValuePicker.propTypes = {
  ...CONTROL_PROP_TYPES,
  enabled: PropTypes.bool,
  projectId: PropTypes.string,
  loadResult: loadResultProp,
  timePreset: PropTypes.string,
  customDateRange: PropTypes.arrayOf(
    PropTypes.oneOfType([
      PropTypes.string,
      PropTypes.number,
      PropTypes.instanceOf(Date),
    ]),
  ),
  // Identifies the filter this control edits; a new owner starts it over.
  ownerKey: PropTypes.arrayOf(
    PropTypes.oneOfType([PropTypes.string, PropTypes.number, PropTypes.bool]),
  ),
};

SkillValueChip.propTypes = {
  ...CONTROL_PROP_TYPES,
  lookup: lookupProp.isRequired,
  timeRange: timeRangeProp.isRequired,
  notice: PropTypes.string,
};

AccessScopedChip.propTypes = {
  ...CONTROL_PROP_TYPES,
  lookup: lookupProp.isRequired,
  timeRange: timeRangeProp.isRequired,
  scopeKey: PropTypes.string.isRequired,
};

SkillValueSearch.propTypes = {
  filter: skillFilterProp.isRequired,
  lookup: lookupProp.isRequired,
  reselect: PropTypes.bool,
  timeRange: timeRangeProp.isRequired,
  onAdd: PropTypes.func.isRequired,
};

SkillValueList.propTypes = {
  lookup: PropTypes.shape({
    projectId: PropTypes.string.isRequired,
    field: PropTypes.string.isRequired,
    loadResult: loadResultProp,
    from: PropTypes.string.isRequired,
    to: PropTypes.string.isRequired,
    q: PropTypes.string,
  }).isRequired,
  searching: PropTypes.bool,
  draft: PropTypes.instanceOf(Map).isRequired,
  operator: PropTypes.oneOf(["contains", "not_contains"]),
  onToggle: PropTypes.func.isRequired,
  onAdd: PropTypes.func.isRequired,
};
