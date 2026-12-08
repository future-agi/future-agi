import { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Autocomplete, TextField } from "@mui/material";
import { useLibraryAgents } from "src/api/skills";
import { useDebounce } from "src/hooks/use-debounce";
import { dsSize } from "src/theme/ds-tokens";

const AGENT_SEARCH_DELAY_MS = 300;

// An agent whose name is not known yet reads as a short id, never a blank.
export const agentLabel = (id, name) => name || `Agent ${id.slice(0, 8)}`;

/**
 * The library's "Used by" agent picker. "Used by" means attached to the
 * agent's current version, as in the Used by column. Suggestions load once
 * the list opens, one request per pause in typing; the server matches names,
 * so options are shown as they come back.
 *
 * `chosen` is the agent whose name the caller holds. A linked agent (a
 * reload or a deep link) is looked up in the first suggestions, and once its
 * name is found it goes to `onNameKnown` and is kept there, so a later
 * search whose results leave it out never turns the field back into an id
 * or resets the text being typed.
 */
export default function AgentPicker({
  agentId = "",
  chosen = null,
  onChange,
  onNameKnown,
  inputRef,
  sx,
}) {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const debouncedSearch = useDebounce(search, AGENT_SEARCH_DELAY_MS);
  const known = agentId && chosen?.id === agentId ? chosen.name : undefined;
  const query = useLibraryAgents(
    debouncedSearch,
    open || (Boolean(agentId) && !known),
  );
  const suggestions = query.data || [];
  const found = agentId
    ? suggestions.find((agent) => agent.id === agentId)
    : undefined;
  useEffect(() => {
    if (found?.name && found.name !== known)
      onNameKnown?.({ id: found.id, name: found.name });
  }, [found?.id, found?.name, known, onNameKnown]);
  const name = known || found?.name;
  // One value per agent and name: a new value would reset the text being
  // typed.
  const value = useMemo(
    () => (agentId ? { id: agentId, name: agentLabel(agentId, name) } : null),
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
      sx={{
        "& .MuiOutlinedInput-root": { height: dsSize.control.sm, py: 0 },
        ...sx,
      }}
      renderInput={(inputParams) => (
        <TextField
          {...inputParams}
          inputRef={inputRef}
          placeholder="Any agent"
          inputProps={{
            ...inputParams.inputProps,
            "aria-label": "Used by agent",
          }}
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
  onNameKnown: PropTypes.func,
  inputRef: PropTypes.oneOfType([PropTypes.func, PropTypes.object]),
  sx: PropTypes.object,
};
