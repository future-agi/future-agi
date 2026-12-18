import { useEffect } from "react";
import { enqueueSnackbar } from "notistack";
import {
  mergeTraceFilterProperties,
  useTraceFilterProperties,
} from "src/sections/projects/LLMTracing/TraceFilterPanel";
import { hubFilterConfig } from "../TopicsScope";

// A switch to another project in the hub carries its Topics filters along.
// The new project keeps the ones it has and says that it removed the rest.

/**
 * Which carried panel rows a project has: `{kept, dropped}`. A row stays
 * when the project's filter fields list its property. An attribute, eval
 * or annotation the fields don't list also stays while they are not
 * complete (more catalog pages, or a failed read), since that can't prove
 * it missing; System fields are always complete.
 */
export function supportedRows(rows, properties, complete) {
  const kept = [];
  const dropped = [];
  for (const row of rows ?? []) {
    const listed = (properties ?? []).some(
      (property) =>
        property.id === row.field &&
        (!row.fieldCategory ||
          !property.category ||
          property.category === row.fieldCategory),
    );
    const unsure =
      !complete && Boolean(row.fieldCategory) && row.fieldCategory !== "system";
    (listed || unsure ? kept : dropped).push(row);
  }
  return { kept, dropped };
}

/** The notice when a switch removed filters: in the project's name. */
export const removedNote = (name) =>
  `Filters that ${name || "this project"} does not have were removed.`;

/**
 * Applies the filters a project switch carried to this project's Topics,
 * once its filter fields are read: those it has, with a notice when any
 * were removed.
 */
export function useCarriedFilters({
  store,
  projectId,
  unit,
  voice = false,
  projectName,
  onApply,
}) {
  const carried = store?.peekCarried?.() ?? null;
  const config = hubFilterConfig(unit, voice);
  const catalog = useTraceFilterProperties(projectId, {
    enabled: Boolean(carried),
    sourceScope: voice ? "voice_calls" : config.attributeSource || "traces",
    isSimulator: voice,
  });
  // An attribute the catalog's first page does not list can't be called
  // missing while more pages wait, so the catalog is searched for its key:
  // a key this project lacks is then removed rather than kept to match
  // nothing.
  const attributeKey =
    (carried?.rows ?? []).find((row) => row.fieldCategory === "attribute")
      ?.field ?? "";
  const searched = useTraceFilterProperties(projectId, {
    enabled: Boolean(carried) && Boolean(attributeKey),
    sourceScope: voice ? "voice_calls" : config.attributeSource || "traces",
    isSimulator: voice,
    search: attributeKey,
  });
  const ready =
    Boolean(carried) &&
    !catalog.isLoading &&
    !(attributeKey && searched.isLoading);
  useEffect(() => {
    if (!ready) return;
    const taken = store.takeCarried();
    if (!taken) return;
    const properties = mergeTraceFilterProperties({
      tab: config.tab,
      isSpansView: false,
      source: config.source,
      propertyNamespace: config.propertyNamespace,
      dynamicProperties: [
        ...(catalog.data ?? []),
        ...(attributeKey ? searched.data ?? [] : []),
      ],
      filterFields: config.filterFields,
    });
    // The search for the carried attribute's key settles it, read whole.
    const keySettled =
      Boolean(attributeKey) && !searched.hasNextPage && !searched.isError;
    const complete =
      (!catalog.hasNextPage && !catalog.isError) ||
      (keySettled &&
        taken.rows.every(
          (row) =>
            !row.fieldCategory ||
            row.fieldCategory === "system" ||
            row.field === attributeKey,
        ));
    const { kept, dropped } = supportedRows(taken.rows, properties, complete);
    if (kept.length) onApply(kept);
    if (dropped.length)
      enqueueSnackbar(removedNote(projectName), { variant: "info" });
  }, [
    ready,
    store,
    config.tab,
    config.source,
    config.propertyNamespace,
    config.filterFields,
    catalog.data,
    catalog.hasNextPage,
    catalog.isError,
    attributeKey,
    searched.data,
    searched.hasNextPage,
    searched.isError,
    onApply,
    projectName,
  ]);
}
