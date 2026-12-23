import { unitWord } from "src/sections/projects/observePopulation";
import {
  CUSTOM,
  datePresetOf,
  defaultScope,
  presetWindow,
  scopeFromSeed,
  scopeLabel,
  splitWindow,
  windowItem,
} from "src/sections/projects/observeScope";
import { handedIds } from "./askPopulation";

/**
 * A hand-over's topic as a scope keeps it: `{lens, topic_id, name, total}`,
 * or null. A topic page hands it over as `{lens, topicId, name, total}`.
 */
export function seedTopic(seed) {
  const topic = seed?.topic;
  const topicId = topic?.topic_id || topic?.topicId;
  if (!topicId || !topic?.lens) return null;
  return {
    lens: topic.lens,
    topic_id: String(topicId),
    name: topic.name || "",
    total: Number.isFinite(topic.total) ? topic.total : null,
  };
}

/**
 * What a new question reads: every unit of a topic handed over (in the
 * hand-over's date range), the rows handed over by id (a selection, fixed),
 * else the hand-over's date and filters, else the past week.
 */
export function seedScope(seed, unit, now = new Date()) {
  if (!seed) return defaultScope(unit, now);
  const scope = scopeFromSeed(seed, unit, now);
  const topic = seedTopic(seed);
  if (topic) return { ...scope, topic, label: topic.name || scope.label };
  const ids = handedIds(seed);
  if (!ids) return scope;
  return {
    ...scope,
    ids,
    label:
      seed.label ||
      `${ids.length.toLocaleString()} selected ${unitWord(unit, ids.length)}`,
  };
}

/**
 * The scope a finished run starts again with. A preset's window moves to
 * now, so "Past 7D" means the past seven days from this moment; a custom
 * range, and a run from before presets were kept, read the same window.
 * Rows named by id are read again as they are (users in the same window). A
 * topic is read again whole, as it stands then, in its window.
 *
 * With `sameRows` (the Insights hub, as the design re-asks the same
 * sessions), a random sample is asked again on the same rows instead: its
 * window stays as it was (the sample's order is fixed, so the same window
 * and filters pick the same rows), named for its dates as a custom range. A
 * topic keeps its window too (the page asks it again on the rows it read,
 * by id, when it can hand them over), named for its topic.
 */
export function rerunScope(
  scope = {},
  fallback = {},
  now = new Date(),
  { sameRows = false } = {},
) {
  const label = scope.label || fallback.label;
  const topic = scope.topic?.topic_id ? scope.topic : null;
  if (scope.ids?.length && !topic)
    return {
      filters: scope.filters || [],
      window: fallback.window ?? null,
      label,
    };
  const asked = topic ? { topic } : {};
  const preset = scope.date_preset;
  const { window, filters } = splitWindow(scope.filters);
  const kept = window || fallback.window || null;
  if (sameRows && scope.sample_size != null && !topic && kept)
    return {
      filters: [...filters, windowItem(kept)],
      window: kept,
      datePreset: CUSTOM,
      label: scopeLabel({ dateOption: CUSTOM, window: kept, filters }),
    };
  if (sameRows && topic && kept)
    return {
      filters: [...filters, windowItem(kept)],
      window: kept,
      datePreset: CUSTOM,
      label,
      topic,
    };
  const fresh = preset && preset !== CUSTOM ? presetWindow(preset, now) : null;
  if (!fresh)
    return {
      filters: scope.filters || [],
      window: window || fallback.window || null,
      datePreset: datePresetOf(preset),
      label,
      ...asked,
    };
  return {
    filters: [...filters, windowItem(fresh)],
    window: fresh,
    datePreset: preset,
    // A topic's run is named for its topic, whatever its date.
    label: topic
      ? label
      : scopeLabel({ dateOption: preset, window: fresh, filters }),
    ...asked,
  };
}
