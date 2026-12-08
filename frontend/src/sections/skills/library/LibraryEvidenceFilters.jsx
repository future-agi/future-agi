import { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Autocomplete,
  Button,
  Checkbox,
  FormControlLabel,
  Stack,
  TextField,
} from "@mui/material";
import { useLibraryAgents } from "src/api/skills";
import { useDebounce } from "src/hooks/use-debounce";
import { LIMITS } from "src/sections/skills/constants";
import {
  contentSearchEnabled,
  validContentSearch,
  validLoadDays,
} from "./libraryEvidence";

const AGENT_SEARCH_DELAY_MS = 300;

// "Used by" means attached to the agent's current version, as in the Used by
// column. Suggestions load once the list opens, one request per pause in
// typing; the server matches names, so options are shown as they come back.
// `chosen` is the agent last picked here, held by the caller so its name
// outlives both the suggestions and this row.
function AgentPicker({ agentId, chosen, onChange }) {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const debouncedSearch = useDebounce(search, AGENT_SEARCH_DELAY_MS);
  const query = useLibraryAgents(debouncedSearch, open);
  const suggestions = query.data || [];
  const name =
    (chosen?.id === agentId && chosen.name) ||
    suggestions.find((agent) => agent.id === agentId)?.name;
  // One value per agent and name: a new value would reset the text being
  // typed. A linked agent shows its id until its name is known.
  const value = useMemo(
    () => (agentId ? { id: agentId, name: name || agentId } : null),
    [agentId, name],
  );
  const options =
    value && !suggestions.some((agent) => agent.id === value.id)
      ? [value, ...suggestions]
      : suggestions;
  return (
    <Autocomplete
      size="small"
      open={open}
      onOpen={() => setOpen(true)}
      onClose={() => setOpen(false)}
      options={options}
      value={value}
      loading={open && query.isFetching}
      loadingText="Loading agents…"
      noOptionsText={
        query.isError ? "Couldn't load agents." : "No matching agents"
      }
      filterOptions={(items) => items}
      getOptionKey={(agent) => agent.id}
      getOptionLabel={(agent) => agent.name || agent.id}
      isOptionEqualToValue={(option, selected) => option.id === selected.id}
      // A reset puts the chosen name back in the field (after a choice or on
      // blur); that is not a search, so the next list starts from all agents.
      onInputChange={(_event, text, reason) =>
        setSearch(reason === "reset" ? "" : text)
      }
      onChange={(_event, agent) =>
        onChange(agent ? { id: agent.id, name: agent.name } : null)
      }
      sx={{ width: { xs: 1, sm: 220 } }}
      renderInput={(inputParams) => (
        <TextField
          {...inputParams}
          label="Used by agent"
          placeholder="Any agent"
        />
      )}
    />
  );
}
const agentShape = PropTypes.shape({
  id: PropTypes.string.isRequired,
  name: PropTypes.string,
});
AgentPicker.propTypes = {
  agentId: PropTypes.string,
  chosen: agentShape,
  onChange: PropTypes.func.isRequired,
};

/**
 * The library's second filter row: file-text search (when the build allows
 * it), the agent that uses a skill, test and load evidence. File text is
 * applied on submit and kept by the caller in memory, never in the URL; the
 * other filters write their URL params through onChange, and a picked agent
 * also goes to onChooseAgent so the caller can keep its name.
 */
export default function LibraryEvidenceFilters({
  id,
  params,
  traces,
  content,
  chosenAgent,
  onChange,
  onChooseAgent,
  onSearchContent,
}) {
  const [draft, setDraft] = useState(content);
  const draftInvalid = draft.trim() !== "" && !validContentSearch(draft);
  const days = params.get("no_runtime_load_days") || "";
  const daysInvalid = days !== "" && !validLoadDays(days);
  const checkbox = (key, label) => (
    <FormControlLabel
      label={label}
      control={
        <Checkbox
          size="small"
          checked={params.get(key) === "true"}
          onChange={(_event, checked) => onChange({ [key]: checked || null })}
        />
      }
    />
  );
  return (
    <Stack
      id={id}
      role="group"
      aria-label="More filters"
      direction={{ xs: "column", sm: "row" }}
      alignItems={{ xs: "stretch", sm: "flex-start" }}
      spacing={1}
      useFlexGap
      flexWrap="wrap"
    >
      {contentSearchEnabled() && (
        // ph-no-capture keeps the phrase out of PostHog autocapture and replay.
        <Stack
          component="form"
          role="search"
          aria-label="File text"
          className="ph-no-capture"
          direction="row"
          alignItems="flex-start"
          spacing={1}
          onSubmit={(event) => {
            event.preventDefault();
            if (!draftInvalid) onSearchContent(draft.trim());
          }}
        >
          <TextField
            size="small"
            label="Search file text"
            value={draft}
            autoComplete="off"
            error={draftInvalid}
            helperText={
              draftInvalid
                ? `Enter ${LIMITS.MIN_CONTENT_QUERY}–${LIMITS.MAX_CONTENT_QUERY} characters without control characters.`
                : undefined
            }
            onChange={(event) => setDraft(event.target.value)}
            sx={{ flex: { xs: 1, sm: "none" }, width: { sm: 240 } }}
          />
          <Button
            type="submit"
            variant="outlined"
            size="small"
            disabled={draftInvalid || draft.trim() === content}
          >
            Search files
          </Button>
        </Stack>
      )}
      <AgentPicker
        agentId={params.get("used_by_agent_id")}
        chosen={chosenAgent}
        onChange={(agent) => {
          onChooseAgent(agent);
          onChange({ used_by_agent_id: agent?.id ?? null });
        }}
      />
      {traces && (
        <TextField
          size="small"
          type="number"
          label="No loads recorded (days)"
          value={days}
          error={daysInvalid}
          helperText={
            daysInvalid
              ? `Enter 1–${LIMITS.MAX_NO_LOAD_DAYS} days.`
              : "Only skills that can record loads."
          }
          inputProps={{
            min: 1,
            max: LIMITS.MAX_NO_LOAD_DAYS,
            inputMode: "numeric",
          }}
          onChange={(event) =>
            onChange({ no_runtime_load_days: event.target.value })
          }
          sx={{ width: { xs: 1, sm: 180 } }}
        />
      )}
      {checkbox("latest_test_failed", "Latest test run failed")}
      {traces &&
        checkbox(
          "regressed_after_last_label_move",
          "Worse after the last label move",
        )}
    </Stack>
  );
}
LibraryEvidenceFilters.propTypes = {
  id: PropTypes.string,
  params: PropTypes.shape({ get: PropTypes.func.isRequired }).isRequired,
  traces: PropTypes.bool.isRequired,
  content: PropTypes.string.isRequired,
  chosenAgent: agentShape,
  onChange: PropTypes.func.isRequired,
  onChooseAgent: PropTypes.func.isRequired,
  onSearchContent: PropTypes.func.isRequired,
};
