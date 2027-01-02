import { hasEditableNeighbour } from "src/sections/common/ux/gridTabEnd";
import { textSheetTitle } from "./mediaEditorRoute";

/**
 * The grid's text cell editor (popup, anchored on the cell): a compact box
 * about six lines tall that scrolls past that, with no resize handle over the
 * rows. Enter saves, Shift+Enter adds a line, Esc cancels.
 *
 * It names the cell it edits as the phone sheet does ("Row 3 · question"),
 * keeps to its column's width, shows a desktop Tab hint, and opens upward
 * on a cell near the grid's bottom edge so it never covers the footer.
 *
 * A plain AG Grid cell editor (not a React component): it keeps the popup
 * open and commits through the grid exactly as the stock large text editor
 * does, so Tab, Enter and click-away behave as before.
 */
import { PHONE_QUERY } from "src/sections/common/ux/usePhone";
import { opensTextSheetFromKey } from "./mediaEditorRoute";

const LINE = 20;
const MAX_LINES = 6;

const css = (el, styles) => Object.assign(el.style, styles);

export default class TextCellEditor {
  init(params) {
    this.params = params;
    // AG Grid can ask for an editor before calling onCellKeyDown (e.g. F2).
    // End the phone edit without building or focusing the popup's textarea.
    if (
      opensTextSheetFromKey(
        params,
        params.eventKey,
        window.matchMedia?.(PHONE_QUERY)?.matches,
      )
    ) {
      this.eGui = document.createElement("span");
      this.eGui.hidden = true;
      params.api.stopEditing(true);
      return;
    }

    const start =
      params.charPress ?? (params.value == null ? "" : params.value);

    const title = textSheetTitle(params);
    const columnWidth = params.column?.getActualWidth?.();

    const wrap = document.createElement("div");
    wrap.setAttribute("data-testid", "text-cell-editor");
    css(wrap, {
      width: columnWidth > 0 ? `${columnWidth}px` : "360px",
      maxWidth: "calc(100vw - 32px)",
      boxSizing: "border-box",
      padding: "8px",
      background: "var(--bg-paper, #fff)",
      color: "var(--text-primary, inherit)",
      border: "1px solid var(--border-default, #d0d0d0)",
      borderRadius: "8px",
    });

    const input = document.createElement("textarea");
    input.value = String(start);
    input.maxLength = params.maxLength ?? 100000;
    input.setAttribute("aria-label", title);

    const caption = document.createElement("div");
    caption.textContent = title;
    css(caption, {
      padding: "0 4px 4px",
      fontSize: "11px",
      fontWeight: "500",
      color: "var(--text-secondary, #666)",
      whiteSpace: "nowrap",
      overflow: "hidden",
      textOverflow: "ellipsis",
    });
    css(input, {
      display: "block",
      width: "100%",
      boxSizing: "border-box",
      resize: "none",
      overflowY: "auto",
      border: "0",
      outline: "none",
      padding: "4px",
      background: "transparent",
      color: "inherit",
      font: "inherit",
      lineHeight: `${LINE}px`,
      minHeight: `${LINE * 2 + 8}px`,
      maxHeight: `${LINE * MAX_LINES + 8}px`,
    });
    input.addEventListener("input", () => this.fit());
    input.addEventListener("keydown", (e) => this.onKeyDown(e));

    const hints = document.createElement("div");
    css(hints, {
      display: "flex",
      flexWrap: "wrap",
      gap: "12px",
      padding: "4px 4px 0",
      fontSize: "11px",
      color: "var(--text-secondary, #666)",
    });
    const hasNext = hasEditableNeighbour(params);
    [
      "Enter to save",
      "Esc to cancel",
      "Shift+Enter for a new line",
      hasNext ? "Tab saves and opens the next cell" : "Tab saves and closes",
    ].forEach((text) => {
      const s = document.createElement("span");
      s.textContent = text;
      hints.appendChild(s);
    });

    wrap.append(caption, input, hints);
    this.eGui = wrap;
    this.input = input;
    this.fit();
  }

  fit() {
    const { input } = this;
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, LINE * MAX_LINES + 8)}px`;
    this.place();
  }

  // Opens upward (bottom edge on the cell's bottom edge) when the editor
  // would pass the bottom of the grid's rows, so it never covers the footer
  // or the bar below the grid.
  place() {
    const { eGui } = this;
    const cell = this.params?.eGridCell;
    const rows =
      cell?.closest?.(".ag-body-viewport") ??
      cell?.closest?.(".ag-root-wrapper");
    if (!eGui || !rows) return;
    eGui.style.transform = "";
    eGui.removeAttribute("data-placement");
    const box = eGui.getBoundingClientRect();
    const cellBox = cell.getBoundingClientRect();
    const bottom = rows.getBoundingClientRect().bottom;
    if (!(box.height > 0) || box.bottom <= bottom) return;
    const shift = cellBox.bottom - box.bottom;
    if (shift >= 0) return;
    eGui.style.transform = `translateY(${shift}px)`;
    eGui.setAttribute("data-placement", "above");
  }

  onKeyDown(e) {
    if (e.key === "Enter") {
      if (e.shiftKey || e.isComposing) {
        // Keep the textarea's native newline / IME commit, but stop AG Grid's
        // popup wrapper from treating Enter as save-and-close.
        e.stopPropagation();
        return;
      }
      e.preventDefault();
      e.stopPropagation();
      this.params.api.stopEditing();
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      this.params.api.stopEditing(true);
    }
  }

  getGui() {
    return this.eGui;
  }

  getValue() {
    return this.input ? this.input.value : this.params.value;
  }

  afterGuiAttached() {
    if (!this.input) {
      // AG Grid React can still mount the empty shell during its edit teardown.
      const shell = this.eGui.closest(".ag-popup-editor");
      if (shell) shell.style.display = "none";
      return;
    }
    this.fit();
    this.input.focus();
    const end = this.input.value.length;
    this.input.setSelectionRange(end, end);
  }
}
