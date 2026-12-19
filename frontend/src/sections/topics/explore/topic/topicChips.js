// The topic page header's state chips, as their tooltips say them.

/**
 * A new topic's chip says what found it, as the design's does: "First seen
 * Dec 13. Found by the nightly run." The other chips are left as they are.
 */
export function withFoundBy(chips) {
  return (chips ?? []).map((chip) =>
    chip?.id === "new" && chip.tip
      ? { ...chip, tip: `${chip.tip}. Found by the nightly run.` }
      : chip,
  );
}
