import React, { useCallback, useEffect, useRef, useState } from "react";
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
import { FILTER_CONTRACT } from "src/api/contracts/filter-contract.generated";
import { getUtf8ByteLength } from "src/api/contracts/filter-contract";
import { FILTER_VALUE_SEARCH_DEBOUNCE_MS } from "src/config/runtime_limits";
import { useDebounce } from "src/hooks/use-debounce";
import {
  dashboardSkillFields,
  getDashboardSkillWindowState,
} from "./dashboardSkillFilters";

/**
 * The popup shell shared by the generic and the skill value pickers. Escape
 * closes it and returns focus to the control that opened it. When the content
 * has nothing that takes focus on open (a message-only state), the shell takes
 * focus itself, so Escape still reaches it from the keyboard.
 */
export function FilterValuePickerFrame({ anchorEl, onClose, children }) {
  // State, not a ref: the Popper portal mounts the Paper after this
  // component's own effects have run.
  const [paper, setPaper] = useState(null);

  useEffect(() => {
    if (!paper || paper.contains(document.activeElement)) return;
    // The popup is not positioned yet, so focusing it must not scroll.
    paper.focus({ preventScroll: true });
  }, [paper]);

  const handleKeyDown = (event) => {
    if (event.key !== "Escape") return;
    event.stopPropagation();
    onClose?.(event);
    anchorEl?.focus?.();
  };

  return (
    <Popper
      open={Boolean(anchorEl)}
      anchorEl={anchorEl}
      placement="bottom-start"
      sx={{ zIndex: 1400 }}
    >
      <ClickAwayListener
        onClickAway={(event) => {
          // A newly added filter auto-opens this picker ~150 ms after it
          // renders. A click on the trigger that lands after that would
          // otherwise close the popup (click-away) in the same event that
          // re-opens it, and the later state update wins: the picker vanishes.
          // The trigger owns the popup, so a click on it is never "away".
          if (anchorEl?.contains?.(event.target)) return;
          onClose?.(event);
        }}
      >
        <Paper
          ref={setPaper}
          tabIndex={-1}
          elevation={8}
          onKeyDown={handleKeyDown}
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
  anchorEl: PropTypes.object,
  onClose: PropTypes.func,
  children: PropTypes.node,
};

const PAGE_SIZE = 10;
const SEARCH_MAX_LENGTH = 200;
// Browser timers cannot wait longer than a signed 32-bit delay.
const MAX_TIMER_DELAY_MS = 2_147_483_647;
const FOCUSABLE = "input:not(:disabled), button:not(:disabled)";

const PROJECT_MESSAGE = "Select one observability project to see skill values.";
const UNAVAILABLE_MESSAGE = "Skill values are unavailable.";
const ERROR_MESSAGES = {
  denied: "You cannot view skill values for this project.",
  expired: "This page has expired.",
  slow: "This took too long. Try a shorter time range.",
};

const { maxValues, stringMaxUtf8Bytes, configMaxUtf8Bytes } =
  FILTER_CONTRACT.limits;
const formatBytes = (bytes) => bytes.toLocaleString("en-US");
const isOversized = (value) => getUtf8ByteLength(value) > stringMaxUtf8Bytes;

const optionLabel = (field, { value, label }) => {
  if (field === "skill.agent" && value === "") return "Unnamed agent";
  return label || String(value ?? "");
};

function SkillValuePage({
  projectId,
  field,
  loadResult,
  operator,
  bounds,
  q,
  typing,
  selected,
  onToggle,
  onApply,
}) {
  // A cursor is bound to this exact read, so pages are a stack of the cursors
  // that reached them. The first page has no cursor.
  const [cursors, setCursors] = useState([null]);
  const cursor = cursors[cursors.length - 1];
  const query = useRuntimeFilterValues({
    projectId,
    field,
    loadResult: loadResult === "failed" ? "failed" : undefined,
    ...bounds,
    q,
    cursor,
    limit: PAGE_SIZE,
  });
  const { refetch } = query;
  const listRef = useRef(null);
  const restartingRef = useRef(false);
  const focusAfterLoadRef = useRef(false);
  const loading = typing || query.isPending || query.isFetching;

  useEffect(() => {
    if (cursor != null || !restartingRef.current) return;
    // A cached first page may be the one that issued the expired cursor, so
    // read it again instead of reusing it.
    restartingRef.current = false;
    void refetch({ cancelRefetch: false });
  }, [cursor, refetch]);

  useEffect(() => {
    if (loading || !focusAfterLoadRef.current) return;
    // Paging and retrying replace the control that had focus. Keep keyboard
    // focus inside the picker once the new content is ready (a cached page
    // may be ready without ever loading, hence the cursor dependency).
    focusAfterLoadRef.current = false;
    const list = listRef.current;
    (list?.querySelector(FOCUSABLE) ?? list)?.focus();
  }, [loading, cursor]);

  const reload = (update) => {
    focusAfterLoadRef.current = true;
    update();
  };
  const nextCursor =
    loading || query.isError ? null : query.data?.nextCursor ?? null;
  const nextPage = () =>
    reload(() => setCursors((stack) => [...stack, nextCursor]));
  const previousPage = () =>
    reload(() => setCursors((stack) => stack.slice(0, -1)));
  const restart = () =>
    reload(() => {
      restartingRef.current = true;
      setCursors([null]);
    });
  const retry = () => reload(() => void refetch());

  const rows =
    loading || query.isError
      ? []
      : (query.data?.values ?? []).map((option) => ({
          value: option.value,
          label: optionLabel(field, option),
        }));

  const members = [...selected.keys()];
  const oversizedSelected = members.some(isOversized);
  const configBytes = getUtf8ByteLength(
    JSON.stringify({
      col_type: "SKILL",
      filter_type: "text",
      filter_op: operator === "not_contains" ? "not_in" : "in",
      filter_value: members,
    }),
  );
  const exceedsBudget = (value) =>
    !selected.has(value) &&
    configBytes +
      (members.length ? 1 : 0) +
      getUtf8ByteLength(JSON.stringify(value)) >
      configMaxUtf8Bytes;
  const isSelectable = (value) =>
    selected.has(value) ||
    (selected.size < maxValues &&
      !isOversized(value) &&
      !exceedsBudget(value));

  const notices = [];
  if (selected.size >= maxValues) {
    notices.push(`Select up to ${maxValues} values per filter.`);
  }
  if (oversizedSelected || rows.some(({ value }) => isOversized(value))) {
    notices.push(
      `Values longer than ${formatBytes(stringMaxUtf8Bytes)} UTF-8 bytes cannot be selected.`,
    );
  }
  if (
    configBytes > configMaxUtf8Bytes ||
    rows.some(({ value }) => exceedsBudget(value))
  ) {
    notices.push(
      `The combined filter cannot exceed ${formatBytes(configMaxUtf8Bytes)} UTF-8 bytes.`,
    );
  }

  const canApply =
    !loading &&
    !query.isError &&
    selected.size > 0 &&
    selected.size <= maxValues &&
    !oversizedSelected &&
    configBytes <= configMaxUtf8Bytes;
  const apply = () => {
    // Retained values gain a label when the current page shows them.
    const selection = new Map(selected);
    rows.forEach(({ value, label }) => {
      if (selection.has(value)) selection.set(value, label);
    });
    onApply(selection);
  };

  let content;
  if (loading) {
    content = (
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        sx={{ px: 1.5, py: 1 }}
      >
        <CircularProgress size={14} aria-hidden />
        <Typography role="status" variant="s1" color="text.secondary">
          Loading skill values…
        </Typography>
      </Stack>
    );
  } else if (query.isError) {
    const kind = runtimeErrorKind(query.error);
    const expired = kind === "invalid" && cursor != null;
    content = (
      <Stack spacing={1} alignItems="flex-start" sx={{ px: 1.5, py: 1 }}>
        <Typography role="status" variant="s1" color="text.secondary">
          {ERROR_MESSAGES[expired ? "expired" : kind] ?? UNAVAILABLE_MESSAGE}
        </Typography>
        {kind !== "denied" && (
          <Button size="small" onClick={expired ? restart : retry}>
            {expired ? "Restart at first page" : "Retry"}
          </Button>
        )}
      </Stack>
    );
  } else if (rows.length === 0) {
    content = (
      <Typography
        role="status"
        variant="s1"
        color="text.disabled"
        sx={{ display: "block", px: 1.5, py: 1 }}
      >
        No values found
      </Typography>
    );
  } else {
    content = rows.map(({ value, label }) => {
      const checked = selected.has(value);
      return (
        <FormControlLabel
          key={JSON.stringify(value)}
          control={
            <Checkbox
              size="small"
              checked={checked}
              disabled={!isSelectable(value)}
              onChange={() => onToggle(value, label)}
              sx={{ p: 0 }}
            />
          }
          label={
            <Typography variant="s1" noWrap title={label} sx={{ minWidth: 0 }}>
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
        aria-busy={loading}
        tabIndex={-1}
        sx={{ maxHeight: 240, overflowY: "auto", py: 0.5, outline: "none" }}
      >
        {content}
      </Box>
      {(cursors.length > 1 || nextCursor) && (
        <Stack
          direction="row"
          justifyContent="space-between"
          sx={{ px: 1, py: 0.5 }}
        >
          <Button
            size="small"
            disabled={loading || cursors.length === 1}
            onClick={previousPage}
          >
            Previous page
          </Button>
          <Button size="small" disabled={!nextCursor} onClick={nextPage}>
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
          disabled={!canApply}
          onClick={apply}
        >
          Add
        </Button>
      </Box>
    </>
  );
}

SkillValuePage.propTypes = {
  projectId: PropTypes.string.isRequired,
  field: PropTypes.string.isRequired,
  loadResult: PropTypes.string,
  operator: PropTypes.string,
  bounds: PropTypes.shape({
    from: PropTypes.string.isRequired,
    to: PropTypes.string.isRequired,
  }).isRequired,
  q: PropTypes.string,
  typing: PropTypes.bool,
  selected: PropTypes.instanceOf(Map).isRequired,
  onToggle: PropTypes.func.isRequired,
  onApply: PropTypes.func.isRequired,
};

function SkillSearch({
  projectId,
  field,
  loadResult,
  reselect,
  timePreset,
  customDateRange,
  filter,
  onApply,
}) {
  const [windowState, setWindowState] = useState(() =>
    getDashboardSkillWindowState(timePreset, customDateRange),
  );
  const { bounds, retryAt } = windowState;
  useEffect(() => {
    if (windowState.retryAt == null) return undefined;
    // Depend on the state object, not retryAt: a capped delay can wake up
    // early with the same retryAt and must schedule the next wake-up.
    const delay = Math.min(
      Math.max(0, windowState.retryAt - Date.now()),
      MAX_TIMER_DELAY_MS,
    );
    const timer = setTimeout(() => {
      setWindowState(getDashboardSkillWindowState(timePreset, customDateRange));
    }, delay);
    return () => clearTimeout(timer);
  }, [windowState, timePreset, customDateRange]);

  const [search, setSearch] = useState("");
  const q = useDebounce(search, FILTER_VALUE_SEARCH_DEBOUNCE_MS);
  // Saved values stay selected without being shown: they may not occur in
  // this window, and their stored text is not a display label.
  const [selected, setSelected] = useState(
    () =>
      new Map(
        reselect || !Array.isArray(filter.value)
          ? []
          : filter.value.map((value) => [value, null]),
      ),
  );

  if (!bounds) {
    return (
      <Typography
        role="status"
        variant="s1"
        color="text.secondary"
        sx={{ display: "block", p: 1.5 }}
      >
        {retryAt != null
          ? "Skill values for this time range will appear shortly."
          : "Select a valid time range of up to 30 days to see skill values."}
      </Typography>
    );
  }

  const toggle = (value, label) =>
    setSelected((previous) => {
      const next = new Map(previous);
      if (next.has(value)) next.delete(value);
      else next.set(value, label);
      return next;
    });

  return (
    <>
      <Stack spacing={1} sx={{ p: 1.5 }}>
        {reselect && (
          <Typography variant="s3" color="text.secondary">
            Choose new values to replace the saved filter.
          </Typography>
        )}
        <TextField
          autoFocus
          fullWidth
          size="small"
          placeholder="Search..."
          value={search}
          onChange={(event) =>
            setSearch(event.target.value.slice(0, SEARCH_MAX_LENGTH))
          }
          inputProps={{
            maxLength: SEARCH_MAX_LENGTH,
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
      <SkillValuePage
        key={q}
        projectId={projectId}
        field={field}
        loadResult={loadResult}
        operator={filter.operator}
        bounds={bounds}
        q={q}
        typing={search !== q}
        selected={selected}
        onToggle={toggle}
        onApply={onApply}
      />
    </>
  );
}

const filterPropType = PropTypes.shape({
  id: PropTypes.string.isRequired,
  value: PropTypes.array.isRequired,
  group: PropTypes.number,
  operator: PropTypes.string,
});

SkillSearch.propTypes = {
  projectId: PropTypes.string.isRequired,
  field: PropTypes.string.isRequired,
  loadResult: PropTypes.string,
  reselect: PropTypes.bool,
  timePreset: PropTypes.string,
  customDateRange: PropTypes.array,
  filter: filterPropType.isRequired,
  onApply: PropTypes.func.isRequired,
};

function SkillControl({
  filter,
  field,
  projectId,
  loadResult,
  reselect,
  timePreset,
  customDateRange,
  anchorEl,
  innerRef,
  onClick,
  open,
  onClose,
  onApply,
  message,
  variant,
}) {
  const [chip, setChip] = useState(null);
  const [labels, setLabels] = useState(() => new Map());
  // A callback ref, so the editor's anchor registry is updated in the same
  // commit as the DOM (a later effect could clear a sibling's new anchor).
  const bindChip = useCallback(
    (element) => {
      setChip(element);
      innerRef?.(element);
    },
    [innerRef],
  );

  // Labels come only from reads made while the picker was open. Drop them
  // whenever it reopens, so the chip never shows a label the current read
  // did not return.
  useEffect(() => {
    if (open) setLabels(new Map());
  }, [open]);

  const values = Array.isArray(filter.value) ? filter.value : [];
  const resolved =
    !open &&
    values.length > 0 &&
    values.every((value) => Boolean(labels.get(value)));
  let chipText = "Select value...";
  if (resolved) chipText = values.map((value) => labels.get(value)).join(", ");
  else if (values.length) chipText = `${values.length} selected`;
  const anchor = anchorEl ?? chip;

  return (
    <>
      {!anchorEl && (
        <ButtonBase
          ref={bindChip}
          onClick={onClick}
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
            variant={variant === "caption" ? "s3" : "s1"}
            noWrap
            sx={{ color: values.length ? "text.primary" : "text.disabled" }}
          >
            {chipText}
          </Typography>
        </ButtonBase>
      )}
      {open && anchor && (
        <FilterValuePickerFrame anchorEl={anchor} onClose={onClose}>
          {message ? (
            <Typography
              role="status"
              variant="s1"
              color="text.secondary"
              sx={{ display: "block", p: 1.5 }}
            >
              {message}
            </Typography>
          ) : (
            <SkillSearch
              projectId={projectId}
              field={field}
              loadResult={loadResult}
              reselect={reselect}
              timePreset={timePreset}
              customDateRange={customDateRange}
              filter={filter}
              onApply={(selection) => {
                setLabels(selection);
                onApply([...selection.keys()]);
              }}
            />
          )}
        </FilterValuePickerFrame>
      )}
    </>
  );
}

const controlPropTypes = {
  filter: filterPropType.isRequired,
  field: PropTypes.string,
  projectId: PropTypes.string,
  loadResult: PropTypes.string,
  reselect: PropTypes.bool,
  timePreset: PropTypes.string,
  customDateRange: PropTypes.array,
  anchorEl: PropTypes.object,
  innerRef: PropTypes.func,
  onClick: PropTypes.func,
  open: PropTypes.bool,
  onClose: PropTypes.func,
  onApply: PropTypes.func.isRequired,
  variant: PropTypes.string,
};

SkillControl.propTypes = { ...controlPropTypes, message: PropTypes.string };

function ScopedSkillControl({ scopeKey, ...props }) {
  const access = useSkillV11Scope();
  // A new principal or scope starts a new draft and forgets resolved labels.
  return (
    <SkillControl
      key={JSON.stringify([access.identity, access.enabled, scopeKey])}
      {...props}
      message={access.enabled ? null : UNAVAILABLE_MESSAGE}
    />
  );
}

ScopedSkillControl.propTypes = {
  ...controlPropTypes,
  scopeKey: PropTypes.string.isRequired,
};

/**
 * Value control for a dashboard skill filter: a chip that opens a bounded,
 * cursor-paged picker over the skills filter-values read. The read runs only
 * with one resolved project, a valid window and an authenticated scope.
 * Pass `anchorEl` to open the picker from another element without a chip.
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
  const field = dashboardSkillFields.find(({ id }) => id === filter.id)?.field;
  const props = {
    filter,
    field,
    projectId,
    loadResult,
    reselect,
    timePreset,
    customDateRange,
    anchorEl,
    innerRef,
    onClick,
    open,
    onClose,
    onApply,
    variant,
  };
  if (!enabled || !field || !projectId) {
    return (
      <SkillControl
        {...props}
        message={enabled && field ? PROJECT_MESSAGE : UNAVAILABLE_MESSAGE}
      />
    );
  }
  const scopeKey = JSON.stringify([
    ownerKey,
    projectId,
    field,
    filter.group,
    loadResult,
    timePreset,
    customDateRange,
  ]);
  return <ScopedSkillControl {...props} scopeKey={scopeKey} />;
}

DashboardSkillValuePicker.propTypes = {
  ...controlPropTypes,
  enabled: PropTypes.bool,
  ownerKey: PropTypes.array,
};
