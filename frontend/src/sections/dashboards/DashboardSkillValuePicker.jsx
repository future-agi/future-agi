import React, { useCallback, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, ButtonBase, ClickAwayListener, Paper, Popper, Stack, TextField, Typography } from "@mui/material";
import { useRuntimeFilterValues, runtimeErrorKind } from "src/api/skills/runtime";
import { useSkillV11Scope } from "src/api/skills/testing";
import { useDebounce } from "src/hooks/use-debounce";
import { FILTER_VALUE_SEARCH_DEBOUNCE_MS } from "src/config/runtime_limits";
import { FILTER_CONTRACT } from "src/api/contracts/filter-contract.generated";
import { getUtf8ByteLength } from "src/api/contracts/filter-contract";
import {
  dashboardSkillFields,
  getDashboardSkillWindowState,
} from "./dashboardSkillFilters";

export function FilterValuePickerFrame({ anchorEl, onClose, children }) {
  return (
    <Popper open={Boolean(anchorEl)} anchorEl={anchorEl} placement="bottom-start" sx={{ zIndex: 1400 }}>
      <ClickAwayListener onClickAway={(event) => {
        if (!anchorEl?.contains(event.target)) onClose(event);
      }}>
        <Paper elevation={8} sx={{ width: 300, display: "flex", flexDirection: "column" }}>
          {children}
        </Paper>
      </ClickAwayListener>
    </Popper>
  );
}

const projectMessage = "Select one observability project to see skill values.";
const unavailableMessage = "Skill values are unavailable.";

const { maxValues, stringMaxUtf8Bytes, configMaxUtf8Bytes } = FILTER_CONTRACT.limits;
const oversized = (value) => getUtf8ByteLength(value) > stringMaxUtf8Bytes;

function SkillValuePage({ projectId, field, loadResult, operator, bounds, q, selected, toggle, apply }) {
  const [cursor, setCursor] = useState(null);
  const query = useRuntimeFilterValues({ projectId, field, loadResult: loadResult === "failed" ? "failed" : undefined, ...bounds, q, cursor, limit: 10 });
  const restarting = useRef(false);
  const { refetch } = query;
  useEffect(() => {
    if (!cursor && restarting.current) {
      // Even a fresh cached first page might carry the expired cursor.
      restarting.current = false;
      void refetch({ cancelRefetch: false });
    }
  }, [cursor, refetch]);

  if (query.isPending || query.isFetching || query.isPlaceholderData) {
    return <Typography role="status">Loading skill values…</Typography>;
  }
  if (query.isError) {
    const kind = runtimeErrorKind(query.error);
    if (kind === "denied") return <Typography role="status">You cannot view skill values for this project.</Typography>;
    const expired = kind === "invalid" && cursor;
    return (
      <Box role="status">
        {expired ? "This page has expired." : unavailableMessage}
        <Button onClick={() => {
          if (expired) {
            restarting.current = true;
            setCursor(null);
          } else void refetch();
        }}>
          {expired ? "Restart at first page" : "Retry"}
        </Button>
      </Box>
    );
  }
  const rows = query.data.values.map(({ value, label }) => ({
    value,
    label: field === "skill.agent" && value === "" ? "Unnamed agent" : label,
  }));
  const members = [...selected.keys()];
  const oversizedSelected = members.some(oversized);
  const configBytes = getUtf8ByteLength(JSON.stringify({
    col_type: "SKILL", filter_type: "text", filter_op: operator === "not_contains" ? "not_in" : "in", filter_value: members,
  }));
  const exceedsBudget = (value) => !selected.has(value) &&
    configBytes + (members.length ? 1 : 0) + getUtf8ByteLength(JSON.stringify(value)) > configMaxUtf8Bytes;
  const applyPage = () => {
    const selection = new Map(selected);
    for (const { value, label } of rows) {
      if (selection.has(value)) selection.set(value, label);
    }
    apply(selection);
  };
  return <>
    <Stack sx={{ maxHeight: 240, overflowY: "auto" }}>
      {rows.length === 0 && <Typography role="status">No values found</Typography>}
      {rows.map(({ value, label }) => (
          <Button
            key={value}
            aria-pressed={selected.has(value)}
            disabled={!selected.has(value) && (selected.size >= maxValues || oversized(value) || exceedsBudget(value))}
            onClick={() => toggle(value, label)}
            variant={selected.has(value) ? "outlined" : "text"}
            sx={{ justifyContent: "flex-start" }}
          >
            {label}
          </Button>
      ))}
    </Stack>
    {query.data.nextCursor && <Button onClick={() => setCursor(query.data.nextCursor)}>Next page</Button>}
    {selected.size >= maxValues && <Typography role="status">Select up to {maxValues} values per filter.</Typography>}
    {(oversizedSelected || rows.some(({ value }) => oversized(value))) &&
      <Typography role="status">Values longer than {stringMaxUtf8Bytes} UTF-8 bytes cannot be selected.</Typography>}
    {(configBytes > configMaxUtf8Bytes || rows.some(({ value }) => exceedsBudget(value))) &&
      <Typography role="status">The combined filter cannot exceed {configMaxUtf8Bytes} UTF-8 bytes.</Typography>}
    <Button variant="contained" disabled={!selected.size || selected.size > maxValues || oversizedSelected || configBytes > configMaxUtf8Bytes} onClick={applyPage}>Add</Button>
  </>;
}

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
    // Browser timeouts cannot exceed a signed 32-bit delay.
    const delay = Math.min(windowState.retryAt - Date.now(), 2_147_483_647);
    const timer = setTimeout(() => {
      setWindowState(getDashboardSkillWindowState(timePreset, customDateRange));
    }, Math.max(0, delay));
    return () => clearTimeout(timer);
  }, [windowState, timePreset, customDateRange]);
  const [search, setSearch] = useState("");
  const q = useDebounce(search, FILTER_VALUE_SEARCH_DEBOUNCE_MS);
  // A retained predicate may not occur in this window. Keep it in the draft,
  // without treating its stored value as a visible label or suggestion.
  const [selected, setSelected] = useState(
    () => new Map(reselect ? [] : filter.value.map((v) => [v, null])),
  );
  if (!bounds)
    return (
      <Typography role="status" sx={{ p: 2 }}>
        {retryAt != null
          ? "Waiting for the selected time range to become available."
          : "Select a valid time range of up to 30 days to see skill values."}
      </Typography>
    );
  const toggle = (value, label) => setSelected((previous) => {
    const next = new Map(previous);
    if (next.has(value)) next.delete(value);
    else next.set(value, label);
    return next;
  });
  return <Stack spacing={1} sx={{ p: 1.5 }}>
    {reselect && <Typography variant="caption">Choosing new values will replace the saved predicate.</Typography>}
    <TextField autoFocus size="small" placeholder="Search..." value={search} inputProps={{ maxLength: 200, "aria-label": "Search skill values" }}
      onChange={(event) => setSearch(event.target.value.slice(0, 200))} />
    {search !== q ? <Typography role="status">Loading skill values…</Typography> :
      <SkillValuePage key={q} operator={filter.operator} {...{ projectId, field, loadResult, bounds, q, selected, toggle }} apply={onApply} />}
  </Stack>;
}

function SkillControl({ filter, field, anchorEl, innerRef, onClick, open, onClose, onApply, message, variant, ...scope }) {
  const [chip, setAnchor] = useState(null);
  const anchor = anchorEl || chip;
  const bindAnchor = useCallback((el) => { setAnchor(el); innerRef?.(el); }, [innerRef]);
  const [labels, setLabels] = useState(() => new Map());
  useEffect(() => {
    if (open) setLabels(new Map());
  }, [open]);
  const values = filter.value;
  const resolved = !open && values.length && values.every((v) => labels.has(v) && labels.get(v));
  return <>
    {!anchorEl && <ButtonBase ref={bindAnchor} onClick={onClick}>
      <Typography variant={variant} noWrap>{resolved ? values.map((v) => labels.get(v)).join(", ") :
        values.length ? `${values.length} selected` : "Select value..."}</Typography>
    </ButtonBase>}
    {open && anchor && <FilterValuePickerFrame anchorEl={anchor} onClose={onClose}>
      {message ? <Typography role="status" sx={{ p: 2 }}>{message}</Typography> :
        <SkillSearch {...scope} filter={filter} field={field} onApply={(selection) => {
          setLabels(selection);
          onApply([...selection.keys()]);
        }} />}
    </FilterValuePickerFrame>}
  </>;
}

function ScopedControl(props) {
  const access = useSkillV11Scope();
  return <SkillControl key={JSON.stringify([access.identity, access.enabled, props.scopeKey])} {...props}
    message={access.enabled ? null : unavailableMessage} />;
}

export default function DashboardSkillValuePicker({ filter, enabled, projectId, loadResult, timePreset, customDateRange, ownerKey, ...props }) {
  const field = dashboardSkillFields.find(({ id }) => id === filter.id)?.field;
  const scopeKey = JSON.stringify([ownerKey, projectId, field, filter.group, loadResult, timePreset, customDateRange]);
  const shared = { ...props, filter, field, projectId, loadResult, timePreset, customDateRange, scopeKey };
  if (!enabled || !field || !projectId) return <SkillControl {...shared} message={enabled && field ? projectMessage : unavailableMessage} />;
  return <ScopedControl {...shared} />;
}

FilterValuePickerFrame.propTypes = {
  anchorEl: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  children: PropTypes.node,
};

const filterType = PropTypes.shape({
  id: PropTypes.string.isRequired,
  value: PropTypes.array.isRequired,
  group: PropTypes.number,
  operator: PropTypes.string,
});
const searchProps = {
  projectId: PropTypes.string,
  field: PropTypes.string,
  reselect: PropTypes.bool,
  loadResult: PropTypes.string,
  timePreset: PropTypes.string,
  customDateRange: PropTypes.array,
  filter: filterType.isRequired,
  onApply: PropTypes.func.isRequired,
};
const controlProps = {
  ...searchProps,
  anchorEl: PropTypes.object,
  innerRef: PropTypes.func,
  onClick: PropTypes.func,
  onClose: PropTypes.func.isRequired,
  open: PropTypes.bool,
  variant: PropTypes.string,
};
SkillValuePage.propTypes = {
  projectId: PropTypes.string.isRequired,
  field: PropTypes.string.isRequired,
  operator: PropTypes.string,
  loadResult: PropTypes.string,
  bounds: PropTypes.object.isRequired,
  q: PropTypes.string,
  selected: PropTypes.instanceOf(Map).isRequired,
  toggle: PropTypes.func.isRequired,
  apply: PropTypes.func.isRequired,
};
SkillSearch.propTypes = searchProps;
SkillControl.propTypes = { ...controlProps, message: PropTypes.string };
ScopedControl.propTypes = { ...controlProps, scopeKey: PropTypes.string.isRequired };
DashboardSkillValuePicker.propTypes = {
  ...controlProps,
  enabled: PropTypes.bool,
  ownerKey: PropTypes.array,
};
