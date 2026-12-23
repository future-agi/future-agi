// Clicks on a cell's own controls never open the row: buttons, links, chips
// and the audio pill (its play button and its waveform, which seeks).
const ROW_CONTROLS =
  "button, a, [role='button'], .MuiChip-root, .audio-control-btn";

/** Whether a click on `target` belongs to a control inside the cell. */
export const isCellControl = (target) =>
  Boolean(target?.closest?.(ROW_CONTROLS));
