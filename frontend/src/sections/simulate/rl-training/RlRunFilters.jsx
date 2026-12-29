import PropTypes from "prop-types";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Button, InputAdornment, TextField } from "@mui/material";
import Iconify from "src/components/iconify";
import ListToolbar from "src/components/list-toolbar";
import { useDebounce } from "src/hooks/use-debounce";
import {
  FilterCount,
  FilterSelect,
} from "src/sections/simulate/environments/components/EnvironmentFilters";
import {
  SEARCH_DEBOUNCE_MS,
  compactInputSx,
} from "src/sections/simulate/environments/components/filterInput.constants";
import {
  EMPTY_RL_FILTERS,
  RL_FILTER_OPTIONS,
  RL_SEARCH_MAX,
  RL_TRAINING_COPY,
  isFiltering,
} from "./rlTraining.constants";

const SELECT_SX = { minWidth: 150, maxWidth: 240 };

export default function RlRunFilters({
  value,
  environments,
  statusCounts,
  shown,
  onChange,
  searchRef,
}) {
  const [search, setSearch] = useState(value.search);
  const debounced = useDebounce(search, SEARCH_DEBOUNCE_MS);
  const latest = useRef({ value, onChange });
  latest.current = { value, onChange };
  const lastSent = useRef(value.search);
  useEffect(() => {
    const { value: current, onChange: emit } = latest.current;
    const next = debounced.trim();
    if (next === current.search) return;
    lastSent.current = next;
    emit({ ...current, search: next });
  }, [debounced]);
  useLayoutEffect(() => {
    if (value.search === lastSent.current) return;
    lastSent.current = value.search;
    setSearch(value.search);
  }, [value.search]);

  const total = Object.values(statusCounts ?? {}).reduce(
    (sum, count) => sum + count,
    0,
  );
  const environmentCounts = Object.fromEntries(
    environments.map(({ id, runCount }) => [id, runCount]),
  );
  const countText = (count) =>
    statusCounts && <FilterCount>{(count ?? 0).toLocaleString()}</FilterCount>;
  const environmentOptions = environments
    .filter(({ id, runCount }) => runCount || id === value.environment)
    .map(({ id, name }) => ({ value: id, label: name }));
  if (
    value.environment &&
    !environments.some(({ id }) => id === value.environment)
  )
    environmentOptions.push({
      value: value.environment,
      label: RL_TRAINING_COPY.selectedEnvironment,
    });
  const selects = [
    {
      name: "environment",
      label: "Environment",
      all: "All environments",
      options: environmentOptions,
      count: (id) => countText(id ? environmentCounts[id] : total),
    },
    {
      name: "status",
      label: "Status",
      all: "All statuses",
      options: RL_FILTER_OPTIONS.status.filter(
        (one) =>
          !statusCounts ||
          statusCounts[one.value] ||
          one.value === value.status,
      ),
      count: (state) => countText(state ? statusCounts?.[state] : total),
    },
    {
      name: "trains",
      label: "Models and agents",
      all: "Models and agents",
      options: RL_FILTER_OPTIONS.trains,
    },
    {
      name: "started",
      label: "Started",
      all: "Any time",
      options: RL_FILTER_OPTIONS.started,
    },
  ];

  return (
    <ListToolbar flexWrap="wrap" rowGap={1}>
      <TextField
        size="small"
        value={search}
        inputRef={searchRef}
        onChange={(event) => setSearch(event.target.value)}
        placeholder={RL_TRAINING_COPY.searchPlaceholder}
        inputProps={{
          "aria-label": RL_TRAINING_COPY.searchPlaceholder,
          maxLength: RL_SEARCH_MAX,
        }}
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
        sx={{ width: 260, maxWidth: "100%", ...compactInputSx }}
      />
      {selects.map(({ name, ...select }) => (
        <FilterSelect
          key={name}
          {...select}
          value={value[name]}
          onChange={(next) => onChange({ ...value, [name]: next })}
          sx={SELECT_SX}
        />
      ))}
      {isFiltering(value) && (
        <Button
          variant="outlined"
          size="small"
          onClick={() => {
            setSearch("");
            onChange(EMPTY_RL_FILTERS);
            searchRef?.current?.focus();
          }}
        >
          {RL_TRAINING_COPY.clear(shown ?? 0, total)}
        </Button>
      )}
    </ListToolbar>
  );
}

RlRunFilters.propTypes = {
  value: PropTypes.shape({
    search: PropTypes.string,
    environment: PropTypes.string,
    status: PropTypes.string,
    trains: PropTypes.string,
    started: PropTypes.string,
  }).isRequired,
  environments: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      name: PropTypes.string,
      runCount: PropTypes.number,
    }),
  ).isRequired,
  statusCounts: PropTypes.objectOf(PropTypes.number),
  shown: PropTypes.number,
  onChange: PropTypes.func.isRequired,
  searchRef: PropTypes.object,
};
