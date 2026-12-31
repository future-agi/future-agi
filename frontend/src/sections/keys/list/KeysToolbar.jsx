import PropTypes from "prop-types";
import { Box, Button, MenuItem, TextField } from "@mui/material";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import ListToolbar from "src/components/list-toolbar";
import { isFiltered, NO_FILTERS } from "./keyFilters";

function FilterSelect({
  label,
  allLabel,
  compactLabel,
  value,
  options,
  onChange,
}) {
  if (!options) return null;
  return (
    <TextField
      select
      size="small"
      value={value}
      onChange={(event) => onChange(event.target.value)}
      SelectProps={{
        displayEmpty: true,
        renderValue: (picked) =>
          options.find((option) => option.value === picked)?.label ??
          compactLabel ??
          allLabel,
      }}
      inputProps={{ "aria-label": label }}
      sx={{
        width: { xs: "auto", sm: 148 },
        flex: { xs: "1 1 auto", sm: "none" },
      }}
    >
      <MenuItem value="">{allLabel}</MenuItem>
      {options.map((option) => (
        <MenuItem key={option.value} value={option.value}>
          {option.label}
        </MenuItem>
      ))}
    </TextField>
  );
}

FilterSelect.propTypes = {
  label: PropTypes.string.isRequired,
  allLabel: PropTypes.string.isRequired,
  /** Shown in the closed box, in place of `allLabel`, where space is short. */
  compactLabel: PropTypes.string,
  value: PropTypes.string.isRequired,
  /** Left out when the list cannot be filtered this way: nothing shows. */
  options: PropTypes.array,
  onChange: PropTypes.func.isRequired,
};

export default function KeysToolbar({
  filters,
  onChange,
  creators,
  statuses,
  workspaces,
  onCreate,
  compact = false,
}) {
  return (
    <ListToolbar
      useFlexGap
      sx={{ pt: 1.5, pb: 1, flexWrap: { xs: "wrap", md: "nowrap" } }}
    >
      <FormSearchField
        searchQuery={filters.search}
        onChange={(event) => onChange({ search: event.target.value })}
        placeholder="Search by name"
        inputProps={{ "aria-label": "Search by name" }}
        sx={{
          width: { sm: 220 },
          flex: { xs: "1 1 0", sm: "none" },
          minWidth: 0,
        }}
      />
      {/* On a phone the filters take their own row, under search and create. */}
      <Box
        sx={{
          display: "flex",
          gap: 1,
          order: { xs: 1, md: 0 },
          width: { xs: 1, md: "auto" },
          minWidth: 0,
          "& > .MuiTextField-root": { minWidth: 0 },
        }}
      >
        <FilterSelect
          label="Created by"
          allLabel="All creators"
          compactLabel={compact ? "Creator" : undefined}
          value={filters.createdBy}
          options={creators}
          onChange={(createdBy) => onChange({ createdBy })}
        />
        <FilterSelect
          label="Status"
          allLabel="All statuses"
          compactLabel={compact ? "Status" : undefined}
          value={filters.status}
          options={statuses}
          onChange={(status) => onChange({ status })}
        />
        <FilterSelect
          label="Workspace"
          allLabel="All workspaces"
          compactLabel={compact ? "Workspace" : undefined}
          value={filters.workspace}
          options={workspaces}
          onChange={(workspace) => onChange({ workspace })}
        />
        {isFiltered(filters) && (
          <Button
            variant="text"
            color="inherit"
            onClick={() => onChange(NO_FILTERS)}
            sx={{ flexShrink: 0 }}
          >
            Clear
          </Button>
        )}
      </Box>
      <Box sx={{ flex: 1, display: { xs: "none", sm: "block" } }} />
      <Button
        variant="contained"
        color="primary"
        onClick={onCreate}
        startIcon={<Iconify icon="solar:add-linear" width={14} />}
        sx={{ flexShrink: 0 }}
      >
        Create API key
      </Button>
    </ListToolbar>
  );
}

const optionsType = PropTypes.arrayOf(
  PropTypes.shape({ value: PropTypes.string, label: PropTypes.string }),
);

KeysToolbar.propTypes = {
  filters: PropTypes.object.isRequired,
  onChange: PropTypes.func.isRequired,
  creators: optionsType,
  statuses: optionsType,
  workspaces: optionsType,
  onCreate: PropTypes.func.isRequired,
  /** Shorter filter names, for a phone. */
  compact: PropTypes.bool,
};
