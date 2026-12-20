import { useLayoutEffect, useRef } from "react";
import PropTypes from "prop-types";
import {
  Box,
  CircularProgress,
  MenuItem,
  PaginationItem,
  Select,
  Stack,
  Typography,
  useTheme,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { OBSERVE_LIST_PAGE_SIZE_OPTIONS } from "src/config/runtime_limits";
import { FAB_GUTTER_PB } from "src/sections/common/ux/useFabGutter";
import { windowedPageNumbers } from "./listPagerState";

const ASSISTANT = '[aria-label="Ask the AI assistant"]';
const TOUCH_HINT = '[data-hint="falcon-ask-ai"]';
const FOOTPRINTS = `${ASSISTANT}, ${TOUCH_HINT}`;
const CLEARANCE = 4;
const BOTTOM_PADDING = 8;
const COMPACT_ATTRIBUTE = "data-compact-pager";

const compactItems = (theme, styles) => ({
  [theme.breakpoints.down("sm")]: styles,
  [`[${COMPACT_ATTRIBUTE}] > &`]: styles,
});

function footprint(element) {
  if (element.hidden || element.getAttribute("aria-hidden") === "true") {
    return null;
  }
  const style = window.getComputedStyle(element);
  if (style.display === "none" || style.visibility === "hidden") return null;
  const rect = element.getBoundingClientRect();
  return rect.width && rect.height ? rect : null;
}

// Measure along the reading direction so the same collision rules work in RTL.
const inlineBounds = ({ left, right }, rtl) =>
  rtl ? { start: -right, end: -left } : { start: left, end: right };

const overlaps = (rect, box, clip) =>
  Math.max(rect.start, box.start, clip.start) <
    Math.min(rect.end, box.end, clip.end) &&
  Math.max(rect.top, box.top, clip.top) <
    Math.min(rect.bottom, box.bottom, clip.bottom);

function verticalClearance(targets, obstacles, clip) {
  let lift = 0;
  let previous;
  do {
    previous = lift;
    for (const box of obstacles) {
      for (const target of targets) {
        if (
          overlaps(
            { ...target, top: target.top - lift, bottom: target.bottom - lift },
            box,
            clip,
          )
        ) {
          lift = Math.ceil(target.bottom - box.top + CLEARANCE);
        }
      }
    }
    // Moving one row above a footprint can bring another row into it.
  } while (lift !== previous);
  return lift;
}

function setInlineClearance(controls, shift) {
  const padding = shift ? `${shift}px` : "";
  if (controls.style.paddingInlineEnd !== padding) {
    controls.style.paddingInlineEnd = padding;
  }
}

function visibleBounds(pager) {
  const bounds = {
    left: 0,
    top: 0,
    right: window.innerWidth,
    bottom: window.innerHeight,
  };
  for (let node = pager.parentElement; node; node = node.parentElement) {
    const { overflow, overflowX, overflowY } = window.getComputedStyle(node);
    const clipsX = /^(auto|scroll|hidden|clip|overlay)$/.test(
      overflowX || overflow,
    );
    const clipsY = /^(auto|scroll|hidden|clip|overlay)$/.test(
      overflowY || overflow,
    );
    if (!clipsX && !clipsY) continue;
    const { left, right, top, bottom } = node.getBoundingClientRect();
    if (clipsX) {
      bounds.left = Math.max(bounds.left, left);
      bounds.right = Math.min(bounds.right, right);
    }
    if (clipsY) {
      bounds.top = Math.max(bounds.top, top);
      bounds.bottom = Math.min(bounds.bottom, bottom);
    }
  }
  return bounds;
}

function usePagerLayout(pagerRef, controlsRef, nextRef, compactWidth) {
  useLayoutEffect(() => {
    const pager = pagerRef.current;
    const controls = controlsRef.current;
    const next = nextRef.current;
    let frame = 0;
    let rise = 0;
    let watched = new Set();
    let preceding = null;

    function watchLayout(footprints) {
      if (!preceding) {
        siblingStyles.disconnect();
        // Earlier content (such as a dashboard notice) can move a fixed-height
        // grid without resizing anything inside it. Follow the layout chain
        // beyond the grid's own scroll pane.
        preceding = new Set();
        for (
          let node = pager;
          node && node !== document.body;
          node = node.parentElement
        ) {
          for (
            let sibling = node.previousElementSibling;
            sibling;
            sibling = sibling.previousElementSibling
          ) {
            preceding.add(sibling);
            // Margins can move the pager without resizing this border box.
            siblingStyles.observe(sibling, {
              attributes: true,
              attributeFilter: ["style", "class"],
            });
          }
        }
      }
      if (!resize) return;
      const targets = new Set(
        [
          pager,
          pager.parentElement,
          controls,
          next,
          ...preceding,
          ...footprints,
        ].filter(Boolean),
      );
      for (const el of watched) {
        if (!targets.has(el)) resize.unobserve(el);
      }
      for (const el of targets) {
        if (!watched.has(el)) {
          resize.observe(
            el,
            preceding.has(el) ? { box: "border-box" } : undefined,
          );
        }
      }
      watched = targets;
    }

    function measure() {
      frame = 0;
      const elements = [...document.querySelectorAll(FOOTPRINTS)];
      watchLayout(elements);
      const pagerBox = pager.getBoundingClientRect();
      if (!pagerBox.width) return;
      // Keep the regular pager in one row when roomy, but allow narrow embeds
      // to wrap even if the viewport itself is wide.
      pager.toggleAttribute(COMPACT_ATTRIBUTE, pagerBox.width < compactWidth);
      // The grids anchor the footer at their bottom edge. Padding moves the
      // controls up within that space without covering preceding rows.
      if (!pager.style.paddingBottom) {
        pager.style.paddingBottom = `${BOTTOM_PADDING}px`;
      }
      const boxes = elements.map(footprint).filter(Boolean);

      let shift = 0;
      let lift = 0;
      if (boxes.length) {
        const style = window.getComputedStyle(pager);
        const rtl = style.direction === "rtl";
        const nextBox = next.getBoundingClientRect();
        const nextMargin = window.getComputedStyle(next);
        const controlsEnd = inlineBounds(
          controls.getBoundingClientRect(),
          rtl,
        ).end;
        // The controls' outer edge stays put even when their contents wrap.
        // Compute Next's resting position from that edge, not its moved box.
        const end =
          controlsEnd -
          (parseFloat(rtl ? nextMargin.marginLeft : nextMargin.marginRight) ||
            0);
        const natural = {
          start: end - nextBox.width,
          end,
          top: nextBox.top + rise,
          bottom: nextBox.bottom + rise,
        };
        const visible = visibleBounds(pager);
        const clip = { ...visible, ...inlineBounds(visible, rtl) };
        const contentStart =
          inlineBounds(pagerBox, rtl).start +
          (parseFloat(rtl ? style.paddingRight : style.paddingLeft) || 0);
        const obstacles = boxes
          .map((box) => ({
            ...inlineBounds(box, rtl),
            top: box.top,
            bottom: box.bottom,
          }))
          .sort((a, b) => b.start - a.start);

        for (const box of obstacles) {
          const moved = {
            ...natural,
            start: natural.start - shift,
            end: end - shift,
          };
          if (overlaps(moved, box, clip)) {
            // Moving past the assistant can put Next under the hint beside it.
            shift = Math.ceil(end - box.start + CLEARANCE);
          }
        }
        if (
          shift &&
          natural.start - shift < Math.max(contentStart, clip.start)
        ) {
          // There isn't room beside the footprint; clear it vertically.
          shift = 0;
        }
        setInlineClearance(controls, shift);

        // A touch hint or a wrapped row can also cover Back, numbers or the
        // page-size picker. Read their actual positions after the inline shift
        // (which can reflow the controls) before deciding whether to lift.
        const targets = [...pager.querySelectorAll('button, [role="combobox"]')]
          .map((element) => element.getBoundingClientRect())
          .map((rect) => ({
            ...inlineBounds(rect, rtl),
            top: rect.top + rise,
            bottom: rect.bottom + rise,
          }));
        lift = verticalClearance(targets, obstacles, clip);
      } else {
        setInlineClearance(controls, 0);
      }
      if (lift !== rise) {
        pager.style.paddingBottom = `${BOTTOM_PADDING + lift}px`;
        rise = lift;
      }
    }

    function schedule() {
      if (!frame) frame = window.requestAnimationFrame(measure);
    }

    const resize =
      typeof ResizeObserver === "undefined"
        ? null
        : new ResizeObserver(schedule);
    const siblingStyles = new MutationObserver(schedule);
    const mutation = new MutationObserver((records) => {
      if (
        preceding &&
        records.some(({ type, target, addedNodes, removedNodes }) => {
          if (
            type !== "childList" ||
            target === pager ||
            !target.contains(pager)
          ) {
            return false;
          }
          return (
            // A detached node has no document order; use its cached membership.
            Array.from(removedNodes).some((node) => preceding.has(node)) ||
            Array.from(addedNodes).some(
              (node) =>
                node.nodeType === Node.ELEMENT_NODE &&
                node.parentNode === target &&
                // A keyed reorder can move the pager rather than its siblings.
                (node === pager ||
                  Boolean(
                    node.compareDocumentPosition(pager) &
                      Node.DOCUMENT_POSITION_FOLLOWING,
                  )),
            )
          );
        })
      ) {
        preceding = null;
      }
      if (
        records.some(({ type, target, addedNodes, removedNodes }) => {
          if (type === "attributes") return true;
          const element =
            target.nodeType === Node.ELEMENT_NODE
              ? target
              : target.parentElement;
          if (
            !element?.isConnected ||
            element.closest('[hidden], [aria-hidden="true"]')
          ) {
            return false;
          }
          if (
            !(
              pager.compareDocumentPosition(target) &
              Node.DOCUMENT_POSITION_FOLLOWING
            )
          ) {
            return true;
          }
          // The floating launcher and its hint can mount after the pager.
          return (
            type === "childList" &&
            [...addedNodes, ...removedNodes].some(
              (node) =>
                node.nodeType === Node.ELEMENT_NODE &&
                (node.matches(FOOTPRINTS) || node.querySelector(FOOTPRINTS)),
            )
          );
        })
      ) {
        schedule();
      }
    });
    mutation.observe(document.body, {
      childList: true,
      characterData: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["aria-hidden", "hidden"],
    });
    window.addEventListener("resize", schedule);
    window.addEventListener("scroll", schedule, true);
    measure();
    return () => {
      resize?.disconnect();
      siblingStyles.disconnect();
      mutation.disconnect();
      window.removeEventListener("resize", schedule);
      window.removeEventListener("scroll", schedule, true);
      if (frame) window.cancelAnimationFrame(frame);
      pager.removeAttribute(COMPACT_ATTRIBUTE);
      pager.style.paddingBottom = "";
      controls.style.paddingInlineEnd = "";
    };
  }, [pagerRef, controlsRef, nextRef, compactWidth]);
}

// Rendered inside the Back/Next buttons. Defined at module scope, not inline in
// `slots`, so React sees a stable component type and reuses the DOM node. An
// inline arrow here is a new type on every render, which remounts this element
// and — while an ancestor re-renders in a loop — destroys the click target
// between pointerdown and pointerup, so no click event is ever produced.
// `pointerEvents: "none"` keeps the button itself the event target, matching
// how MUI treats the ripple span.
const BackLabel = () => (
  <Box
    display="flex"
    alignItems="center"
    gap={0.5}
    sx={{ pointerEvents: "none" }}
  >
    <Iconify icon="solar:alt-arrow-left-linear" width={18} />
    Back
  </Box>
);

const NextLabel = () => (
  <Box
    display="flex"
    alignItems="center"
    gap={0.5}
    sx={{ pointerEvents: "none" }}
  >
    Next
    <Iconify icon="solar:alt-arrow-right-linear" width={18} />
  </Box>
);

const isCount = (value) => Number.isSafeInteger(value) && value >= 0;

// Where the visible page sits in the list: "26–50 of 57" when the caller
// passes an exact total the list API reported, "1–25 of 26+" while the end of
// the list is still unknown and the caller passes a lower bound (the larger of
// that bound and the last row on screen), and the bare range otherwise. Returns null — and
// nothing is drawn — while the rows on this page are unknown (a page not yet
// published, or a caller that does not pass them) or the page is empty, so the
// footer never shows a guessed range.
const visibleRangeLabel = ({
  page,
  pageSize,
  rowCount,
  totalCount,
  totalAtLeast,
  endOpen,
}) => {
  if (!isCount(rowCount) || rowCount === 0) return null;
  if (!Number.isSafeInteger(page) || page < 1) return null;
  if (!Number.isSafeInteger(pageSize) || pageSize < 1) return null;
  const first = (page - 1) * pageSize + 1;
  const last = first + Math.min(rowCount, pageSize) - 1;
  const range = `${first.toLocaleString()}–${last.toLocaleString()}`;
  // A total below the last row on screen is stale; print the range alone
  // rather than "26–50 of 40".
  if (isCount(totalCount) && totalCount >= last) {
    return `${range} of ${totalCount.toLocaleString()}`;
  }
  if (!endOpen || !isCount(totalAtLeast)) return range;
  return `${range} of ${Math.max(last, totalAtLeast).toLocaleString()}+`;
};

// Cursor-paged grids know a page count but usually not an exact total: a
// windowed, numbered pager ("Go to page N", with an ellipsis past the furthest
// page reached), beside the range of rows on screen ("1–25", "1–25 of 57").
export default function CursorGridPagination({
  disabled = false,
  // "Is the end of the list still unknown?" — distinct from `hasMore`, which
  // answers "can you move forward from here". Consumers holding a pagination
  // frontier pass this; those that do not omit it and keep the old behaviour.
  endUnknown,
  // The deepest page this pagination generation has ever reached (the
  // monotone "frontier"), pre-gated by the caller on `canReachPage` so it is
  // 0 (no boundary) whenever the route back to that page no longer exists.
  // Drawn as a right-hand boundary mirroring page 1's left-hand one.
  furthestPage = 0,
  hasMore = false,
  loading = false,
  onPageChange,
  onPageSizeChange,
  page,
  pageSize,
  provenNext = false,
  // Rows on the page now on screen, once that page has been published. Omit
  // (or pass null) while unknown; the range is then not drawn.
  rowCount = null,
  // The list's exact total, passed only when the list API reported one (not a
  // lower bound). Omit (or pass null) otherwise; the range then has no "of N".
  totalCount = null,
  // Rows the list is proven to hold while its end is unknown (the API's lower
  // bound). Shown as "of N+" when there is no exact total. Omit (or pass null)
  // to keep the bare range.
  totalAtLeast = null,
}) {
  const pagerRef = useRef(null);
  const controlsRef = useRef(null);
  const nextRef = useRef(null);
  const theme = useTheme();
  // Below a tablet-sized footer, let the range and a full page window wrap
  // naturally. Observe still forces a separate navigation line only below sm.
  usePagerLayout(pagerRef, controlsRef, nextRef, theme.breakpoints.values.md);

  const showTrailingEllipsis = endUnknown === undefined ? hasMore : endUnknown;
  const { pages: pageNumbers, boundaryPage } = windowedPageNumbers({
    page,
    provenNext,
    furthestPage,
  });
  const rangeLabel = visibleRangeLabel({
    page,
    pageSize,
    rowCount,
    totalCount,
    totalAtLeast,
    endOpen: showTrailingEllipsis,
  });
  return (
    <Stack
      ref={pagerRef}
      direction="row"
      alignItems="center"
      justifyContent="space-between"
      sx={(muiTheme) => ({
        minHeight: 44,
        pt: 1,
        // One row from sm up. `:where()` keeps this at the specificity of the
        // phone rule below, which comes later and wraps the row on phones.
        [`&:where(:not([${COMPACT_ATTRIBUTE}]))`]: { flexWrap: "nowrap" },
        [muiTheme.breakpoints.down("sm")]: {
          flexWrap: "wrap",
          minWidth: 0,
          columnGap: 1,
          rowGap: 0.5,
        },
        [`&[${COMPACT_ATTRIBUTE}]`]: { flexWrap: "wrap" },
        rowGap: 0.5,
        // Reserve the full assistant gutter before layout is measurable.
        pb: `calc(${BOTTOM_PADDING}px + ${FAB_GUTTER_PB})`,
        px: 2,
        borderTop: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      })}
    >
      <Stack gap={1} direction="row" alignItems="center">
        <Typography
          typography="s2"
          color="text.secondary"
          fontWeight="fontWeightRegular"
          sx={(theme) => ({
            [theme.breakpoints.down("sm")]: { whiteSpace: "nowrap" },
          })}
        >
          Rows per page:
        </Typography>
        <Select
          size="small"
          aria-label="Rows per page"
          value={pageSize}
          disabled={disabled}
          onChange={(event) => onPageSizeChange(Number(event.target.value))}
          sx={{ bgcolor: "background.paper" }}
        >
          {OBSERVE_LIST_PAGE_SIZE_OPTIONS.map((size) => (
            <MenuItem key={size} value={size}>
              {size}
            </MenuItem>
          ))}
        </Select>
      </Stack>

      <Box
        sx={(theme) => ({
          flex: 1,
          display: "flex",
          justifyContent: "center",
          ...(!loading && {
            [theme.breakpoints.down("sm")]: { display: "none" },
          }),
        })}
      >
        {loading ? (
          <Stack
            role="status"
            aria-live="polite"
            direction="row"
            alignItems="center"
            gap={1}
          >
            <CircularProgress size={16} />
            <Typography typography="s2" color="text.secondary">
              Loading page…
            </Typography>
          </Stack>
        ) : null}
      </Box>

      {rangeLabel ? (
        <Typography
          data-testid="pager-range"
          typography="s2"
          color="text.secondary"
          fontWeight="fontWeightRegular"
          sx={(muiTheme) => ({
            mr: 1.5,
            flexShrink: 0,
            maxWidth: "100%",
            whiteSpace: "nowrap",
            fontVariantNumeric: "tabular-nums",
            ...compactItems(muiTheme, { whiteSpace: "normal" }),
          })}
        >
          {rangeLabel}
        </Typography>
      ) : null}

      {/* Rendered from PaginationItem rather than plain buttons so the control
          keeps the metrics it had when it was a MUI <Pagination>: 32px items,
          3px gutters, 4px radius, and the Back/Next text labels. Only the item
          *set* is ours — a window plus ellipses, capped at five numbers once
          the furthest-visited-page boundary is drawn — because a cursor list
          has no total to enumerate. */}
      <Stack
        ref={controlsRef}
        direction="row"
        alignItems="center"
        alignSelf="flex-end"
        justifyContent="flex-end"
        sx={(muiTheme) => ({
          boxSizing: "border-box",
          userSelect: "none",
          // Keep the navigation at the inline end on either row, and wrap
          // items without shrinking their hit targets in constrained embeds.
          marginInlineStart: "auto",
          minWidth: 0,
          maxWidth: "100%",
          flexWrap: "nowrap",
          ...compactItems(muiTheme, {
            flexWrap: "wrap",
            justifyContent: "flex-end",
            maxWidth: "100%",
            minWidth: 0,
            rowGap: 0.5,
          }),
          "& .MuiPaginationItem-root": { flexShrink: 0 },
        })}
      >
        <PaginationItem
          type="previous"
          aria-label="Previous page"
          variant="outlined"
          shape="rounded"
          color="primary"
          disabled={disabled || loading || page <= 1}
          onClick={() => onPageChange(page - 1)}
          sx={{ borderRadius: "4px", bgcolor: "background.paper" }}
          slots={{ previous: BackLabel }}
        />

        {pageNumbers.map((pageNumber, index, all) => (
          <Box key={pageNumber} display="contents">
            {index > 0 && pageNumber > all[index - 1] + 1 ? (
              <Box
                component="span"
                data-testid={
                  pageNumber === boundaryPage
                    ? "pager-boundary-ellipsis"
                    : "pager-leading-ellipsis"
                }
                display="contents"
              >
                <PaginationItem
                  type="start-ellipsis"
                  disabled
                  variant="outlined"
                  shape="rounded"
                  sx={{
                    borderRadius: "4px",
                    bgcolor: "background.paper",
                    userSelect: "none",
                  }}
                />
              </Box>
            ) : null}
            <PaginationItem
              type="page"
              page={pageNumber}
              aria-label={`Go to page ${pageNumber}`}
              aria-current={pageNumber === page ? "page" : undefined}
              selected={pageNumber === page}
              variant="outlined"
              shape="rounded"
              color="primary"
              disabled={disabled || loading}
              onClick={() => onPageChange(pageNumber)}
              sx={{ borderRadius: "4px", bgcolor: "background.paper" }}
            />
          </Box>
        ))}

        {showTrailingEllipsis ? (
          <Box
            component="span"
            data-testid="pager-trailing-ellipsis"
            display="contents"
          >
            <PaginationItem
              type="end-ellipsis"
              disabled
              variant="outlined"
              shape="rounded"
              sx={{
                borderRadius: "4px",
                bgcolor: "background.paper",
                userSelect: "none",
              }}
            />
          </Box>
        ) : null}

        <PaginationItem
          ref={nextRef}
          type="next"
          aria-label="Next page"
          variant="outlined"
          shape="rounded"
          color="primary"
          disabled={disabled || loading || !hasMore}
          onClick={() => onPageChange(page + 1)}
          sx={{ borderRadius: "4px", bgcolor: "background.paper" }}
          slots={{ next: NextLabel }}
        />
      </Stack>
    </Stack>
  );
}

CursorGridPagination.propTypes = {
  disabled: PropTypes.bool,
  endUnknown: PropTypes.bool,
  furthestPage: PropTypes.number,
  hasMore: PropTypes.bool,
  loading: PropTypes.bool,
  onPageChange: PropTypes.func.isRequired,
  onPageSizeChange: PropTypes.func.isRequired,
  page: PropTypes.number.isRequired,
  pageSize: PropTypes.number.isRequired,
  provenNext: PropTypes.bool,
  rowCount: PropTypes.number,
  totalCount: PropTypes.number,
  totalAtLeast: PropTypes.number,
};
