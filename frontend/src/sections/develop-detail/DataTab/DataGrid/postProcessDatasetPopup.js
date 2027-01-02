import { enqueueSnackbar } from "notistack";
import { postProcessPopup } from "../common";

const guardedEditors = new WeakSet();

// The native picker reports "" for both a partial date and a full clear.
// Check the live input only when AG Grid commits, before it passes null to
// the cell setter. Escape cancels without calling isCancelAfterEnd.
function guardDateCommit(popup, api) {
  const input = popup.querySelector(
    'input[type="date"], input[type="datetime-local"]',
  );
  if (!input) return;

  const editor = api
    .getCellEditorInstances()
    .find((item) => item.getValidationElement?.() === input);
  if (!editor) return;

  const cancel = editor.isCancelAfterEnd?.bind(editor);
  editor.isCancelAfterEnd = () => {
    if (cancel?.()) return true;

    const { value, validity } = input;
    const date = editor.getValue();
    const clear = value === "" && !validity.badInput && date == null;
    // Browsers can accept a longer year than the grid can parse.
    const validDate =
      validity.valid &&
      /^\d{4}-/.test(value) &&
      date instanceof Date &&
      Number.isFinite(date.getTime());
    if (clear || validDate) return false;

    enqueueSnackbar(
      "Incomplete or invalid date. The previous value was kept.",
      { variant: "warning" },
    );
    return true;
  };
}

/** Cancel before AG Grid's popup-close listener can take the commit path. */
export function postProcessDatasetPopup(params) {
  if (params.type !== "popupCellEditor") {
    postProcessPopup(params);
    return;
  }
  const popup = params.ePopup;
  // AG can reposition the same popup and call this hook again. The listener
  // lives on the editor element, so it is collected when that popup is removed.
  if (guardedEditors.has(popup)) return;
  guardedEditors.add(popup);
  guardDateCommit(popup, params.api);
  popup.addEventListener(
    "keydown",
    (event) => {
      if (event.key !== "Escape") return;
      // AG Grid 35 defers its normal Escape cancel, but closes popups in the
      // same event. A close/blur may otherwise emit a real cell-value write.
      // Capture runs first, including for popups portalled to document.body.
      event.preventDefault();
      event.stopPropagation();
      params.api.stopEditing(true);
    },
    true,
  );
}
