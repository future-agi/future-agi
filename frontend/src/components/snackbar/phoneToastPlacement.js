export const PHONE_TOAST_CONTAINER_CLASS = "fa-toasts-phone";
export const PHONE_TOAST_TOP_VAR = "--fa-toast-phone-top";
// The 48 px phone header plus an 8 px gap, in addition to the safe area.
export const PHONE_TOAST_HEADER_CLEARANCE = 56;
const EDGE_GAP = 8;

const NATIVE_OR_ROLE = [
  "button",
  "a[href]",
  "input",
  "textarea",
  "select",
  "summary",
  '[contenteditable="true"]',
  ...[
    "button",
    "menuitem",
    "menuitemcheckbox",
    "menuitemradio",
    "option",
    "tab",
    "link",
    "switch",
    "checkbox",
    "radio",
    "combobox",
    "slider",
    "spinbutton",
  ].map((role) => `[role~="${role}"]`),
].join(",");
const CONTROLS = `${NATIVE_OR_ROLE},[tabindex]`;
// MUI marks the background and inactive modal layers aria-hidden.
const INACTIVE =
  '[hidden], [inert], [aria-hidden="true"], .notistack-SnackbarContainer';
const OVERLAYS =
  ".MuiDrawer-paper, .MuiDialog-paper, [role='dialog'], [data-fa-overlay-panel], [data-testid='row-panel-sheet']";
const SHEET_PANELS =
  "[data-testid='row-panel-sheet'], [data-fa-overlay-panel]";
const FLOATING_PORTALS =
  ".MuiPopover-root, .MuiModal-root, [role='menu'], [role='listbox'], [role='dialog']";

/** Topmost visible non-modal row/result sheet spanning the phone stack. */
function activeSheetOverlay(doc, view, stack) {
  const panels = [...doc.querySelectorAll(SHEET_PANELS)];
  for (let i = panels.length - 1; i >= 0; i -= 1) {
    const el = panels[i];
    if (el.closest(INACTIVE)) continue;
    const style = view.getComputedStyle(el);
    if (style.visibility === "hidden" || style.display === "none") continue;
    const rect = el.getBoundingClientRect();
    if (
      rect.width > 0 &&
      rect.height > 0 &&
      rect.left <= stack.left &&
      rect.right >= stack.right
    ) {
      return { el, rect };
    }
  }
  return null;
}

/** An open drawer or dialog over the whole top of the stack hides the header. */
function headerCovered(doc, view, stack, top) {
  return [...doc.querySelectorAll(OVERLAYS)].some((el) => {
    if (el.closest(INACTIVE)) return false;
    const rect = el.getBoundingClientRect();
    return (
      rect.top <= top &&
      rect.bottom >= top + PHONE_TOAST_HEADER_CLEARANCE &&
      rect.left <= stack.left &&
      rect.right >= stack.right &&
      view.getComputedStyle(el).visibility !== "hidden"
    );
  });
}

/** Prefer just under the header, then the bottom, then an interior gap. */
export function choosePhoneToastTop({ stack, controls, minTop, bottom }) {
  const first = Math.ceil(minTop);
  const last = Math.floor(bottom - stack.height);
  if (last <= first) return first;

  const obstacles = [];
  const candidates = new Set([first, last]);
  for (const control of controls) {
    const width =
      Math.min(stack.right, control.right) - Math.max(stack.left, control.left);
    if (width <= 0 || control.bottom <= control.top) continue;
    obstacles.push({ top: control.top, bottom: control.bottom, width });

    // The covered area is piecewise linear. It only changes slope when
    // either edge of the stack passes an edge of a control. Checking those
    // positions finds a clear gap wherever one fits and the least overlap if none do.
    for (const edge of [control.top, control.bottom]) {
      for (const y of [edge, edge - stack.height]) {
        candidates.add(Math.min(last, Math.max(first, Math.floor(y))));
        candidates.add(Math.min(last, Math.max(first, Math.ceil(y))));
      }
    }
  }

  let best = first;
  let leastCovered = Infinity;
  for (const y of candidates) {
    const covered = obstacles.reduce(
      (total, control) =>
        total +
        control.width *
          Math.max(
            0,
            Math.min(y + stack.height, control.bottom) -
              Math.max(y, control.top),
          ),
      0,
    );
    if (covered === 0) return y;
    if (covered < leastCovered) {
      best = y;
      leastCovered = covered;
    }
  }
  return best;
}

function controlRects(doc, view, area, activeSheet = null) {
  const styles = new Map();
  const styleOf = (el) => {
    if (!styles.has(el)) styles.set(el, view.getComputedStyle(el));
    return styles.get(el);
  };
  const scrollports = new Map();
  const clipFor = (el) => {
    if (!scrollports.has(el)) {
      const { overflow, overflowX, overflowY } = styleOf(el);
      const x = /^(auto|scroll|hidden|clip|overlay)$/.test(
        overflowX || overflow,
      );
      const y = /^(auto|scroll|hidden|clip|overlay)$/.test(
        overflowY || overflow,
      );
      scrollports.set(
        el,
        x || y ? { x, y, rect: el.getBoundingClientRect() } : null,
      );
    }
    return scrollports.get(el);
  };

  const boxes = [];
  for (const el of doc.querySelectorAll(CONTROLS)) {
    if (el.closest(INACTIVE) || el.matches(":disabled")) continue;
    if (!el.matches(NATIVE_OR_ROLE) && !(el.tabIndex >= 0)) continue;
    const rect = el.getBoundingClientRect();
    let left = Math.max(area.left, rect.left);
    let right = Math.min(area.right, rect.right);
    let top = Math.max(area.top, rect.top);
    let bottom = Math.min(area.bottom, rect.bottom);
    if (left >= right || top >= bottom) continue;

    // Non-modal sheets (ResultDrawer / RowView) do not mark the grid behind
    // them aria-hidden; ignore obscured background controls covered by them.
    if (
      activeSheet &&
      !activeSheet.el.contains(el) &&
      !el.closest(FLOATING_PORTALS)
    ) {
      const cover = activeSheet.rect;
      if (top >= cover.top && bottom <= cover.bottom) continue;
      if (top < cover.top && bottom > cover.top)
        bottom = Math.min(bottom, cover.top);
      else if (top < cover.bottom && bottom > cover.bottom)
        top = Math.max(top, cover.bottom);
      if (top >= bottom) continue;
    }

    const style = styleOf(el);
    if (
      style.visibility === "hidden" ||
      style.visibility === "collapse" ||
      style.pointerEvents === "none" ||
      style.opacity === "0"
    )
      continue;
    if (
      el.checkVisibility?.({
        opacityProperty: true,
        visibilityProperty: true,
      }) === false
    )
      continue;

    // Scrolled-out controls still have a DOM rect. Only count the portion
    // visible through their scrollports; most overlay papers scroll themselves.
    for (
      let child = el;
      child.parentElement && child.parentElement !== doc.body;
      child = child.parentElement
    ) {
      if (styleOf(child).position === "fixed") break;
      const clip = clipFor(child.parentElement);
      if (clip?.x) {
        left = Math.max(left, clip.rect.left);
        right = Math.min(right, clip.rect.right);
      }
      if (clip?.y) {
        top = Math.max(top, clip.rect.top);
        bottom = Math.min(bottom, clip.rect.bottom);
      }
      if (left >= right || top >= bottom) break;
    }
    if (left < right && top < bottom) boxes.push({ left, right, top, bottom });
  }
  return boxes;
}

/** Measure only while the phone stack exists, including controls in portals. */
export function watchPhoneToastPlacement(safeArea) {
  const doc = safeArea.ownerDocument;
  const view = doc.defaultView;
  let stack = null;
  let frame = null;

  function schedule() {
    if (frame !== null) return;
    frame = view.requestAnimationFrame(() => {
      frame = null;
      place();
    });
  }

  const resize = view.ResizeObserver ? new view.ResizeObserver(schedule) : null;
  const mutations = new view.MutationObserver((records) => {
    if (
      records.some(
        ({ target, attributeName }) =>
          target !== stack || attributeName !== "style",
      )
    )
      schedule();
  });
  const tree = { subtree: true, childList: true };
  const activeTree = {
    ...tree,
    attributes: true,
    attributeFilter: [
      "class",
      "style",
      "hidden",
      "inert",
      "open",
      "disabled",
      "role",
      "tabindex",
      "href",
      "aria-hidden",
      "aria-expanded",
    ],
  };
  const viewport = view.visualViewport;

  function place() {
    const next = stack?.isConnected
      ? stack
      : doc.querySelector(`.${PHONE_TOAST_CONTAINER_CLASS}`);
    if (next !== stack) {
      if (stack) resize?.unobserve(stack);
      stack = next;
      if (stack) resize?.observe(stack);
      mutations.observe(doc.body, stack ? activeTree : tree);
    }
    if (!stack) return;

    const rect = stack.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const bounds = safeArea.getBoundingClientRect();
    const viewTop = viewport?.offsetTop ?? 0;
    const viewBottom = viewTop + (viewport?.height ?? view.innerHeight);
    // Under a full-width drawer or dialog the band below its top controls is
    // free, so the header clearance is not needed there.
    const minTop = Math.max(
      bounds.top +
        (headerCovered(doc, view, rect, bounds.top)
          ? EDGE_GAP
          : PHONE_TOAST_HEADER_CLEARANCE),
      viewTop + EDGE_GAP,
    );
    const bottom =
      Math.min(bounds.height ? bounds.bottom : view.innerHeight, viewBottom) -
      EDGE_GAP;
    const sheet = activeSheetOverlay(doc, view, rect);
    const controls = controlRects(
      doc,
      view,
      {
        left: rect.left,
        right: rect.right,
        top: minTop,
        bottom,
      },
      sheet,
    );
    const top = `${choosePhoneToastTop({ stack: rect, controls, minTop, bottom })}px`;
    if (stack.style.getPropertyValue(PHONE_TOAST_TOP_VAR) !== top) {
      stack.style.setProperty(PHONE_TOAST_TOP_VAR, top);
    }
  }

  // Recheck scrolling containers, the mobile keyboard, and overlays that
  // move into or out of the viewport with a CSS transition.
  const events = [
    "resize",
    "scroll",
    "transitionend",
    "transitioncancel",
    "animationend",
  ];
  events.forEach((type) => view.addEventListener(type, schedule, true));
  viewport?.addEventListener("resize", schedule);
  viewport?.addEventListener("scroll", schedule);
  mutations.observe(doc.body, tree);
  resize?.observe(safeArea);
  place();

  return () => {
    mutations.disconnect();
    resize?.disconnect();
    events.forEach((type) => view.removeEventListener(type, schedule, true));
    viewport?.removeEventListener("resize", schedule);
    viewport?.removeEventListener("scroll", schedule);
    if (frame !== null) view.cancelAnimationFrame(frame);
    stack?.style.removeProperty(PHONE_TOAST_TOP_VAR);
  };
}
