import { create } from "src/utils/zustand";

/**
 * A short note the unsaved changes bar reads out for a dataset ("Image added
 * · saved with the next version"). On a phone the bar takes the note an edit
 * would otherwise raise as a toast, so the two never stack at the bottom of
 * the screen. The bar registers itself while it is on the page and able to
 * show (`claim`); with no bar the caller keeps its toast.
 *
 * State: `bars` dataset id -> number of bars on the page; `notes` dataset
 * id -> {text, seq}.
 */
export const useBarNoteStore = create((set) => ({
  bars: {},
  notes: {},
  claim: (datasetId) =>
    set((s) => ({
      bars: { ...s.bars, [datasetId]: (s.bars[datasetId] ?? 0) + 1 },
    })),
  release: (datasetId) =>
    set((s) => {
      const left = (s.bars[datasetId] ?? 1) - 1;
      const bars = { ...s.bars };
      if (left > 0) bars[datasetId] = left;
      else delete bars[datasetId];
      return { bars };
    }),
  clear: (datasetId, seq) =>
    set((s) => {
      if (s.notes[datasetId]?.seq !== seq) return s;
      const notes = { ...s.notes };
      delete notes[datasetId];
      return { notes };
    }),
}));

let seq = 0;

/**
 * Hands `text` to the dataset's unsaved changes bar when one is on the page.
 * @returns {boolean} true when the bar took the note (raise no toast).
 */
export function noteInBar(datasetId, text) {
  const store = useBarNoteStore.getState();
  if (!datasetId || !store.bars[datasetId]) return false;
  seq += 1;
  useBarNoteStore.setState((s) => ({
    notes: { ...s.notes, [datasetId]: { text, seq } },
  }));
  return true;
}
