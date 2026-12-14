import React, { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useDashboardFilterValues } from "src/hooks/useDashboards";
import { useDebounce } from "src/hooks/use-debounce";
import { FILTER_VALUE_SEARCH_DEBOUNCE_MS } from "src/config/runtime_limits";
import { hashColor } from "./tagUtils";
import TagInput from "./TagInput";

// The tag carried by one tag value, as { name, color }. A value may be a plain
// name or a stored tag object (or its JSON text), whose colour is kept. Values
// with no usable name (empty, or an object without a string name) give null.
function tagFromValue(option) {
  let raw =
    option && typeof option === "object" && "value" in option
      ? option.value
      : option;
  if (typeof raw === "string" && raw.trim().startsWith("{")) {
    try {
      raw = JSON.parse(raw);
    } catch {
      // Not JSON: a plain name that starts with a brace.
    }
  }
  const stored = raw && typeof raw === "object" ? raw : null;
  const name = stored ? stored.name : raw;
  if (typeof name !== "string" || !name.trim()) return null;
  const color =
    typeof stored?.color === "string" && stored.color
      ? stored.color
      : hashColor(name);
  return { name, color };
}

/**
 * ProjectTagInput — TagInput that suggests the project's existing tags while
 * typing. The suggestions are the tag values the Tracing "Tag" filter offers
 * for the project, searched by the typed text. Without a projectId it is a
 * plain TagInput with no suggestions.
 *
 * Props: projectId, plus every TagInput prop except suggestions/onQueryChange.
 */
const ProjectTagInput = ({ projectId, ...inputProps }) => {
  const [query, setQuery] = useState("");
  const search = useDebounce(query, FILTER_VALUE_SEARCH_DEBOUNCE_MS);

  const { data = [], isFetching } = useDashboardFilterValues({
    metricName: "tag",
    metricType: "system_metric",
    projectIds: projectId ? [projectId] : [],
    source: "traces",
    search,
    enabled: Boolean(projectId && search),
  });

  // While a newer search is loading, keep offering the last answer (TagInput
  // narrows it to the typed text) so the list does not blink out per keystroke.
  // Clear the cached answer whenever projectId changes so tags from a previous
  // project are never offered for the new project.
  const lastAnswer = useRef([]);
  const lastProjectId = useRef(projectId);
  if (lastProjectId.current !== projectId) {
    lastProjectId.current = projectId;
    lastAnswer.current = [];
  }
  if (!isFetching) lastAnswer.current = data;
  const values = isFetching && data.length === 0 ? lastAnswer.current : data;

  const suggestions = useMemo(() => {
    const list = [];
    const seen = new Set();
    for (const option of values) {
      const tag = tagFromValue(option);
      if (!tag || seen.has(tag.name)) continue;
      seen.add(tag.name);
      list.push(tag);
    }
    return list;
  }, [values]);

  return (
    <TagInput
      {...inputProps}
      suggestions={projectId ? suggestions : undefined}
      onQueryChange={setQuery}
    />
  );
};

ProjectTagInput.propTypes = {
  projectId: PropTypes.string,
};

export default ProjectTagInput;
