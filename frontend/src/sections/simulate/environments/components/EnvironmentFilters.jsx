import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Box,
  Button,
  InputAdornment,
  MenuItem,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ListToolbar from "src/components/list-toolbar";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { useDebounce } from "src/hooks/use-debounce";
import { useConnectedAgents } from "src/api/agents/connectedAgents";
import {
  EMPTY_ENV_FILTERS,
  MAX_ENV_SEARCH_LENGTH,
  hasActiveFilters,
} from "src/api/simulate-environments/environmentListParams";
import { NOT_PROVIDED } from "../myEnvironments.constants";
import { SEARCH_DEBOUNCE_MS, compactInputSx } from "./filterInput.constants";

// The list endpoint's own status values; "completed" reads as Ready.
const STATUS_OPTIONS = [
  { value: "reading", label: "Reading the agent" },
  { value: "reading_sources", label: "Reading sources" },
  { value: "applying_sources", label: "Applying changes" },
  { value: "source_failed", label: "Source failed" },
  { value: "needs_review", label: "Needs review" },
  { value: "needs_input", label: "Needs input" },
  { value: "awaiting_approval", label: "Awaiting approval" },
  { value: "building", label: "Building" },
  { value: "running", label: "Running" },
  { value: "completed", label: "Ready" },
  { value: "failed", label: "Failed" },
];

const AGENT_TYPE_OPTIONS = [
  { value: "voice", label: "Voice" },
  { value: "chat", label: "Chat" },
  { value: "browser", label: "Browser" },
  { value: "computer", label: "Computer use" },
];

const MENU_MAX_HEIGHT = 320;
// The Agent menu lists the first page of connected agents.
const AGENT_OPTIONS_LIMIT = 100;
const AGENT_OPTIONS_STALE_MS = 5 * 60 * 1000;

const selectSx = {
  ...compactInputSx,
  minWidth: 170,
  "& .MuiSelect-select": { typography: "s2", py: 0 },
};
const countSx = {
  color: "text.subtitle",
  fontVariantNumeric: "tabular-nums",
  ml: "auto",
  pl: 1.5,
};

export function FilterCount({ children }) {
  return (
    <Box component="span" sx={countSx}>
      {children}
    </Box>
  );
}
FilterCount.propTypes = { children: PropTypes.node };

function SelectedLabel({ label }) {
  return (
    <OverflowTooltip title={label}>
      <Typography
        component="span"
        noWrap
        sx={{ display: "block", font: "inherit" }}
      >
        {label}
      </Typography>
    </OverflowTooltip>
  );
}
SelectedLabel.propTypes = { label: PropTypes.string.isRequired };

// One single-value select, "All …" sending nothing.
export function FilterSelect({
  label,
  all,
  value,
  options,
  onChange,
  count,
  onOpen,
  notice,
  sx,
}) {
  return (
    <TextField
      select
      size="small"
      value={value}
      onChange={(e) => onChange(e.target.value)}
      SelectProps={{
        displayEmpty: true,
        renderValue: (selected) => (
          <SelectedLabel
            label={options.find((o) => o.value === selected)?.label || all}
          />
        ),
        SelectDisplayProps: { "aria-label": label },
        ...(onOpen && { onOpen }),
        // A long list (dozens of agents) scrolls inside the menu.
        MenuProps: { PaperProps: { sx: { maxHeight: MENU_MAX_HEIGHT } } },
      }}
      sx={{ ...selectSx, ...sx }}
    >
      <MenuItem value="" sx={{ typography: "s2" }}>
        <Box component="span">{all}</Box>
        {count?.("")}
      </MenuItem>
      {options.map((o) => (
        <MenuItem key={o.value} value={o.value} sx={{ typography: "s2" }}>
          <Box component="span">{o.label}</Box>
          {count?.(o.value)}
        </MenuItem>
      ))}
      {notice && (
        <MenuItem disabled sx={{ typography: "s2" }}>
          {notice}
        </MenuItem>
      )}
    </TextField>
  );
}

FilterSelect.propTypes = {
  label: PropTypes.string.isRequired,
  all: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  options: PropTypes.arrayOf(
    PropTypes.shape({ value: PropTypes.string, label: PropTypes.string }),
  ).isRequired,
  onChange: PropTypes.func.isRequired,
  count: PropTypes.func,
  onOpen: PropTypes.func,
  notice: PropTypes.string,
  sx: PropTypes.object,
};

/**
 * The My Environments filter bar: search plus one-value Status, Agent type and
 * Agent menus. Every filter is server-side and always sent; `onChange` gets
 * the whole next filters object.
 */
export default function EnvironmentFilters({
  value,
  onChange,
  statusCounts,
  shown,
  trailing = null,
}) {
  const [agentMenuOpened, setAgentMenuOpened] = useState(false);
  const {
    data: agents,
    isLoading: agentsLoading,
    isError: agentsFailed,
    refetch: refetchAgents,
  } = useConnectedAgents(
    { page: 0, pageSize: AGENT_OPTIONS_LIMIT, optionsOnly: true },
    {
      enabled: agentMenuOpened || Boolean(value.agentId),
      staleTime: AGENT_OPTIONS_STALE_MS,
    },
  );
  const agentsNotice =
    (agentsLoading && "Loading agents…") ||
    (agentsFailed && !agents && "Couldn't load agents. Reopen to try again.") ||
    null;
  const openAgentMenu = () => {
    setAgentMenuOpened(true);
    if (agentsFailed) refetchAgents();
  };
  const agentOptions = (agents?.items || []).map((a) => ({
    value: a.id,
    label: a.name,
  }));
  // An agent from a shared link that isn't in the menu (still loading, past
  // the first page, or deleted) must not read as "All agents".
  if (value.agentId && !agentOptions.some((o) => o.value === value.agentId)) {
    agentOptions.push({ value: value.agentId, label: "Selected agent" });
  }

  // The box shows what's typed at once; the list hears it once typing stops.
  const [search, setSearch] = useState(
    (value.search || "").slice(0, MAX_ENV_SEARCH_LENGTH),
  );
  const debounced = useDebounce(search, SEARCH_DEBOUNCE_MS);
  const latest = useRef({ value, onChange });
  latest.current = { value, onChange };
  useEffect(() => {
    const { value: current, onChange: emit } = latest.current;
    const next = debounced.slice(0, MAX_ENV_SEARCH_LENGTH);
    if (next !== current.search) emit({ ...current, search: next });
  }, [debounced]);
  // A filter cleared from outside (Clear, or the URL) empties the box too.
  useEffect(
    () => setSearch((value.search || "").slice(0, MAX_ENV_SEARCH_LENGTH)),
    [value.search],
  );

  const set = (key) => (next) => onChange({ ...value, [key]: next });

  const counts =
    statusCounts && statusCounts !== NOT_PROVIDED ? statusCounts : null;
  const total = counts
    ? Object.values(counts).reduce((sum, c) => sum + (c || 0), 0)
    : null;
  const statusOptions = counts
    ? STATUS_OPTIONS.filter(
        (o) => counts[o.value] > 0 || o.value === value.status,
      )
    : STATUS_OPTIONS;

  const statusCount = (status) => {
    if (!counts) return null;
    return <FilterCount>{status ? counts[status] ?? 0 : total}</FilterCount>;
  };

  const filtering = hasActiveFilters(value);
  const clearLabel =
    total != null && shown != null ? `Clear · ${shown} of ${total}` : "Clear";

  return (
    <ListToolbar flexWrap="wrap" rowGap={1}>
      <TextField
        size="small"
        value={search}
        onChange={(e) =>
          setSearch(e.target.value.slice(0, MAX_ENV_SEARCH_LENGTH))
        }
        placeholder="Search by environment or agent name, repository or exact ID"
        inputProps={{ maxLength: MAX_ENV_SEARCH_LENGTH }}
        InputProps={{
          startAdornment: (
            <InputAdornment position="start">
              <Iconify
                icon="solar:magnifer-linear"
                width={14}
                sx={{ color: "text.subtitle" }}
              />
            </InputAdornment>
          ),
        }}
        sx={{ width: 420, maxWidth: "100%", ...compactInputSx }}
      />
      <FilterSelect
        label="Status"
        all="All statuses"
        value={value.status}
        options={statusOptions}
        onChange={set("status")}
        count={statusCount}
      />
      <FilterSelect
        label="Agent type"
        all="All agent types"
        value={value.agentType}
        options={AGENT_TYPE_OPTIONS}
        onChange={set("agentType")}
      />
      <FilterSelect
        label="Agent"
        all="All agents"
        value={value.agentId}
        options={agentOptions}
        onChange={set("agentId")}
        onOpen={openAgentMenu}
        notice={agentsNotice}
      />
      {filtering && (
        <Button
          variant="outlined"
          size="small"
          onClick={() => {
            // Drop half-typed text too, or its pending debounce re-applies it.
            setSearch("");
            onChange(EMPTY_ENV_FILTERS);
          }}
        >
          {clearLabel}
        </Button>
      )}
      {trailing && (
        <>
          <Box sx={{ flex: 1 }} />
          {trailing}
        </>
      )}
    </ListToolbar>
  );
}

EnvironmentFilters.propTypes = {
  value: PropTypes.shape({
    search: PropTypes.string,
    status: PropTypes.string,
    agentType: PropTypes.string,
    agentId: PropTypes.string,
  }).isRequired,
  onChange: PropTypes.func.isRequired,
  statusCounts: PropTypes.oneOfType([PropTypes.object, PropTypes.symbol]),
  shown: PropTypes.number,
  trailing: PropTypes.node,
};
