import { comparisonFor, eventById, formatValue, unitOf } from "./whyApi";

// Rolling back an agent release that caused a change for the worse. The
// release ships from wherever the agent is deployed, which the Why page
// cannot change, so the rollback itself is made there. What the page can do is
// say what rolling back should bring the number to, and record the
// rollback once it is out: as the product records any rollback, a release
// marker named for the version rolled back to, with `kind_note` set to
// "rollback".

/** The click event's id for this action. */
export const ROLLBACK_RELEASE = "rollback_release";

const isText = (value) => typeof value === "string" && value.trim() !== "";
const isNumber = (value) => typeof value === "number" && Number.isFinite(value);
const words = (text) => {
  const spaced = String(text ?? "").replace(/\s+/g, " ");
  return spaced.trim();
};

/**
 * The release behind the cause and the one it replaced, `{ current,
 * previous, component }`, when the cause is an agent release whose marker
 * names the release before it (its `previous`, as CI sends it). Null
 * otherwise.
 */
export function rollbackRelease(result) {
  const event = eventById(result, result?.cause_event_id);
  if (event?.kind !== "agent") return null;
  const meta = event.metadata ?? {};
  const previous = words(meta.previous);
  const current = words(isText(meta.current) ? meta.current : event.label);
  if (!previous || !current) return null;
  if (previous.toLowerCase() === current.toLowerCase()) return null;
  return {
    current,
    previous,
    component: isText(meta.component) ? words(meta.component) : "",
    at: isText(event.at) ? event.at : null,
  };
}

/**
 * The marker that recorded the rollback, from a list of the project's
 * releases: one named for the release rolled back to, noted as a
 * rollback, and later than the release that caused the change. Null when
 * none is.
 */
export function rollbackRecorded(markers, release) {
  if (!Array.isArray(markers) || !release) return null;
  const since = Date.parse(release.at ?? "");
  const name = release.previous.toLowerCase();
  return (
    markers.find(
      (marker) =>
        words(marker?.name).toLowerCase() === name &&
        marker?.metadata?.kind_note === "rollback" &&
        (!Number.isFinite(since) || Date.parse(marker?.at ?? "") > since),
    ) ?? null
  );
}

/**
 * "Restore Agent 1.8": the verdict's one action when an agent release
 * caused a change for the worse and its marker names the release before
 * it. `{ id, label, tip, release }`, or null. The button says "Restore",
 * as the design shortens "Roll back to …"; its tooltip starts with the
 * button's words, as the prompt Restore's does, then gives the level the
 * sessions without the release held and where the rollback is made.
 */
export function rollbackReleaseAction(result, { worse = null } = {}) {
  if (result?.verdict?.kind !== "cause" || worse !== true) return null;
  // A better release that the later of two periods ran less of: going back to
  // the one before it is what made the number worse. One whose later releases
  // kept what it did (`lasted`) did not go away with it.
  const shares = result.comparisons?.[result.cause_event_id]?.shares;
  const had = shares?.lasted ?? shares;
  if (had?.after < had?.before) return null;
  const release = rollbackRelease(result);
  if (!release) return null;
  const without = comparisonFor(result, result.cause_event_id)?.withoutValue;
  const label = `Restore ${release.previous}`;
  return {
    id: ROLLBACK_RELEASE,
    label,
    tip: [
      label,
      isNumber(without)
        ? `back near ${formatValue(without, unitOf(result))}`
        : "",
      "Made where the agent is deployed",
    ]
      .filter(Boolean)
      .join(" · "),
    release,
  };
}

/**
 * The release marker that records the rollback, for recordMarker(): named
 * for the release rolled back to, at `at`, with the release it replaced.
 */
export function rollbackMarker(projectId, release, at) {
  return {
    projectId,
    name: release.previous,
    at,
    kind: "release",
    metadata: {
      kind_note: "rollback",
      previous: release.current,
      current: release.previous,
      ...(release.component ? { component: release.component } : {}),
    },
  };
}
