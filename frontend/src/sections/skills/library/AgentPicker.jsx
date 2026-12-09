import { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Autocomplete, TextField } from "@mui/material";
import { useLibraryAgents } from "src/api/skills";
import { useDebounce } from "src/hooks/use-debounce";
import { dsSize } from "src/theme/ds-tokens";
import { agentLabel } from "./libraryFilters";

// Agent names are matched on the server, so a request waits for a short
// pause in typing.
const TYPING_PAUSE_MS = 300;

// The server already matched the names; the list shows its answer as is.
const showAsReturned = (agents) => agents;
const agentKey = (agent) => agent.id;
const nameOf = (agent) => agent.name || agent.id;
const sameAgent = (option, current) => option.id === current.id;

/**
 * "Used by" for the Skills library: the agent whose current version has the
 * skill attached, the same relation the Used by column counts.
 *
 * Suggestions are requested only while the list is open, or while a linked
 * agent still has no name, with one request per pause in typing.
 *
 * `agentId` comes from the URL; `chosen` is the { id, name } the caller
 * remembers. When the URL names an agent the caller can't name yet (a reload
 * or a shared link), the first suggestions are searched for it and its name
 * goes to `onNameKnown`. From then on the caller's copy names it, so a later
 * search that leaves the agent out neither shows its id again nor clears the
 * text being typed.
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
  const [typed, setTyped] = useState("");
  const searchText = useDebounce(typed, TYPING_PAUSE_MS);
  const knownName = agentId && chosen?.id === agentId ? chosen.name : "";
  const needsName = Boolean(agentId) && !knownName;
  const suggestions = useLibraryAgents(searchText, open || needsName);
  const agents = suggestions.data ?? [];

  // The URL's agent among the suggestions, whenever they include it. Its name
  // goes to the caller once, and again only if the server's name has changed.
  const linked = agentId
    ? agents.find((agent) => agent.id === agentId)
    : undefined;
  const linkedId = linked?.id;
  const linkedName = linked?.name;
  useEffect(() => {
    if (linkedId && linkedName && linkedName !== knownName)
      onNameKnown?.({ id: linkedId, name: linkedName });
  }, [linkedId, linkedName, knownName, onNameKnown]);

  const name = knownName || linkedName || "";
  // A fresh value object would make the Autocomplete write the name back over
  // the text being typed, so it changes only with the agent or its name.
  const selected = useMemo(() => {
    if (!agentId) return null;
    return { id: agentId, name: agentLabel(agentId, name) };
  }, [agentId, name]);

  // The selected agent stays among the options when a search leaves it out,
  // so the value always has an option to match.
  const listed =
    selected !== null && agents.some((agent) => agent.id === selected.id);
  const options = selected && !listed ? [selected, ...agents] : agents;

  return (
    <Autocomplete
      size="small"
      open={open}
      onOpen={() => setOpen(true)}
      onClose={() => setOpen(false)}
      options={options}
      value={selected}
      loading={open && suggestions.isFetching}
      loadingText="Loading agents…"
      noOptionsText={
        suggestions.isError ? "Couldn't load agents." : "No matching agents"
      }
      filterOptions={showAsReturned}
      getOptionKey={agentKey}
      getOptionLabel={nameOf}
      isOptionEqualToValue={sameAgent}
      // "reset" is the Autocomplete writing the chosen name back into the
      // field, after a pick or on blur. That is not a search, so the next list
      // opens on every agent.
      onInputChange={(_event, text, reason) =>
        setTyped(reason === "reset" ? "" : text)
      }
      onChange={(_event, agent) =>
        onChange(agent ? { id: agent.id, name: agent.name } : null)
      }
      sx={{
        "& .MuiOutlinedInput-root": { height: dsSize.control.sm, py: 0 },
        ...sx,
      }}
      renderInput={(fieldParams) => (
        <TextField
          {...fieldParams}
          inputRef={inputRef}
          placeholder="Any agent"
          inputProps={{
            ...fieldParams.inputProps,
            "aria-label": "Used by agent",
          }}
        />
      )}
    />
  );
}

const agentPropType = PropTypes.shape({
  id: PropTypes.string.isRequired,
  name: PropTypes.string,
});

AgentPicker.propTypes = {
  agentId: PropTypes.string,
  chosen: agentPropType,
  onChange: PropTypes.func.isRequired,
  onNameKnown: PropTypes.func,
  inputRef: PropTypes.oneOfType([PropTypes.func, PropTypes.object]),
  sx: PropTypes.object,
};
