import React, {
  forwardRef,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Box, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";

export const LANE_MIN = 240;
export const GUTTER = 20;
const PAGER_TARGET = { minHeight: 44, minWidth: 44 };

/** Equal-width lanes, with an optional gutter before every non-baseline lane. */
export function laneTemplate(n, gutters = false) {
  const lane = `minmax(${LANE_MIN}px, 1fr)`;
  if (!gutters) return `repeat(${n}, ${lane})`;
  return [
    lane,
    ...Array.from({ length: Math.max(0, n - 1) }, () => `${GUTTER}px ${lane}`),
  ].join(" ");
}
export const gridMinWidth = (n, gutters = false) =>
  n * LANE_MIN + (gutters ? (n - 1) * GUTTER : 0);

export const phoneLaneProps = (index, active) =>
  active == null
    ? {}
    : {
        "data-lane-page": index,
        inert: index !== active ? "" : undefined,
        "aria-hidden": index !== active ? true : undefined,
      };

/** One scroller owns every lane and aligned row. Phone Steps opt into one
 * measured snap page per lane; other grids keep their usual track sizes. */
const LanesGrid = forwardRef(function LanesGrid(
  {
    header,
    children,
    laneCount,
    gutters,
    toolbar,
    footer,
    sx,
    phone = false,
    fit = false,
    laneIds,
    onActiveLane,
    pagerRef,
  },
  ref,
) {
  const inner = useRef(null);
  const content = useRef(null);
  const ownPagerRef = useRef(null);
  const pager = pagerRef ?? ownPagerRef;
  const settleTimer = useRef(null);
  const [pageWidth, setPageWidth] = useState(0);
  const [page, setPage] = useState({ id: null, index: 0 });
  const onActive = useRef(onActiveLane);
  onActive.current = onActiveLane;
  // IDs, not slots, survive reorder or resize. If the ID disappeared, take
  // the nearest remaining page to its former slot.
  const roster = (laneIds ?? []).join(",");
  const activeIndex = laneIds?.indexOf(page.id) ?? -1;
  const active =
    activeIndex >= 0
      ? activeIndex
      : Math.max(0, Math.min(page.index, laneCount - 1));
  const activeId = laneIds?.[active] ?? null;
  const [edges, setEdges] = useState({
    left: false,
    right: false,
    visible: laneCount,
  });

  const measure = useCallback(() => {
    const el = inner.current;
    if (!el) return;
    if (phone) {
      setPageWidth(el.clientWidth);
      return;
    }
    const hasRange = el.scrollWidth - el.clientWidth > 2;
    const left = hasRange && el.scrollLeft > 2;
    const right =
      hasRange && el.scrollLeft + el.clientWidth < el.scrollWidth - 2;
    let visible = laneCount;
    if (fit && hasRange) {
      const start = el.getBoundingClientRect().left + el.clientLeft;
      const end = start + el.clientWidth;
      const tracks =
        content.current?.querySelectorAll("[data-lane-track]") ?? [];
      visible = Math.max(
        1,
        [...tracks].filter((track) => {
          const { left: x1, right: x2 } = track.getBoundingClientRect();
          return x1 >= start - 2 && x2 <= end + 2;
        }).length,
      );
    } else if (!fit) {
      const per = el.scrollWidth / Math.max(1, laneCount);
      visible = Math.max(
        1,
        Math.min(laneCount, Math.floor((el.clientWidth + 8) / per)),
      );
    }
    setEdges((e) =>
      e.left === left && e.right === right && e.visible === visible
        ? e
        : { left, right, visible },
    );
  }, [fit, laneCount, phone]);

  useLayoutEffect(() => {
    measure();
    const el = inner.current;
    if (!el || typeof ResizeObserver === "undefined") return undefined;
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    if (fit && content.current) ro.observe(content.current);
    return () => ro.disconnect();
  }, [fit, measure]);

  // Only a width/roster change may reposition X from state; following a
  // swipe should never drive the scrollport again.
  useLayoutEffect(() => {
    if (!phone) return;
    clearTimeout(settleTimer.current);
    if (inner.current) inner.current.scrollLeft = active * pageWidth;
    setPage({ id: activeId, index: active });
    onActive.current?.(active);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [phone, pageWidth, roster]);
  useEffect(() => () => clearTimeout(settleTimer.current), []);

  const settle = () => {
    const el = inner.current;
    if (!el || !pageWidth) return;
    const index = Math.max(
      0,
      Math.min(laneCount - 1, Math.round(el.scrollLeft / pageWidth)),
    );
    if (index === active) return;
    const focusedPage = document.activeElement?.closest?.("[data-lane-page]");
    if (
      focusedPage &&
      el.contains(focusedPage) &&
      Number(focusedPage.dataset.lanePage) !== index
    ) {
      pager.current?.focus({ preventScroll: true });
    }
    setPage({ id: laneIds[index], index });
    onActive.current?.(index);
  };
  const go = (index) => {
    if (!inner.current || index < 0 || index >= laneCount) return;
    clearTimeout(settleTimer.current);
    inner.current.scrollLeft = index * pageWidth;
    settle();
  };
  const onScroll = () => {
    if (!phone) {
      measure();
      return;
    }
    clearTimeout(settleTimer.current);
    settleTimer.current = setTimeout(settle, 140);
  };
  const setRef = useCallback(
    (el) => {
      inner.current = el;
      if (typeof ref === "function") ref(el);
      else if (ref) ref.current = el;
    },
    [ref],
  );

  const overflow = edges.left || edges.right;
  const showCue = !phone && (fit ? overflow : edges.visible < laneCount);
  const template = phone
    ? "var(--tc-lane-template)"
    : laneTemplate(laneCount, gutters);
  const pageTrack = pageWidth > 0 ? `${pageWidth}px` : "100%";
  const phoneTemplate = [
    pageTrack,
    ...Array.from({ length: Math.max(0, laneCount - 1) }, () =>
      gutters ? `${GUTTER}px ${Math.max(0, pageWidth - GUTTER)}px` : pageTrack,
    ),
  ].join(" ");
  const shadow = (side) => ({
    position: "absolute",
    top: 0,
    bottom: 0,
    [side]: 0,
    width: 14,
    pointerEvents: "none",
    zIndex: 4,
    background: (t) =>
      `linear-gradient(to ${side === "left" ? "right" : "left"}, ${t.palette.mode === "dark" ? "rgba(0,0,0,0.45)" : "rgba(0,0,0,0.12)"}, transparent)`,
  });
  const pagerButton = (dir) => {
    const next = dir > 0;
    const label = next ? "Next lane" : "Previous lane";
    const target = active + dir;
    return (
      <CustomTooltip describeChild show size="small" title={label}>
        <IconButton
          aria-label={label}
          aria-disabled={target < 0 || target >= laneCount}
          onClick={() => go(target)}
          sx={PAGER_TARGET}
        >
          <Iconify
            icon={
              next
                ? "solar:alt-arrow-right-linear"
                : "solar:alt-arrow-left-linear"
            }
            width={18}
          />
        </IconButton>
      </CustomTooltip>
    );
  };
  return (
    <Box
      sx={{
        position: "relative",
        flex: phone ? "0 0 auto" : 1,
        minWidth: 0,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
        ...sx,
      }}
    >
      {toolbar}
      {phone && laneCount > 0 ? (
        <Stack
          ref={pager}
          role="group"
          aria-label="Steps lanes"
          tabIndex={laneCount > 1 ? 0 : -1}
          onKeyDown={(event) => {
            if (
              laneCount <= 1 ||
              event.altKey ||
              event.metaKey ||
              event.ctrlKey
            )
              return;
            const target = {
              ArrowLeft: active - 1,
              ArrowRight: active + 1,
              Home: 0,
              End: laneCount - 1,
            }[event.key];
            if (target == null) return;
            event.preventDefault();
            event.stopPropagation();
            go(target);
          }}
          sx={{
            px: 1.5,
            py: 0.5,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Stack direction="row" flexWrap="wrap" alignItems="center" gap={1}>
            <Typography typography="s2" aria-live="polite" sx={{ mr: "auto" }}>
              Lane {active + 1} of {laneCount}
            </Typography>
            {laneCount > 1 ? (
              <>
                {pagerButton(-1)}
                {pagerButton(1)}
              </>
            ) : null}
          </Stack>
          {laneCount > 1 ? (
            <Typography typography="s3" color="text.secondary">
              Swipe or use the lane buttons.
            </Typography>
          ) : null}
        </Stack>
      ) : null}
      <Box
        sx={{
          position: "relative",
          flex: phone ? "0 0 auto" : 1,
          minHeight: 0,
          minBlockSize: phone ? "clamp(240px, 48dvh, 420px)" : undefined,
        }}
      >
        {!phone && edges.left ? <Box sx={shadow("left")} /> : null}
        {!phone && edges.right ? <Box sx={shadow("right")} /> : null}
        <Box
          ref={setRef}
          onScroll={onScroll}
          data-lanes-scroller
          role={fit && !phone && overflow ? "region" : undefined}
          aria-label={
            fit && !phone && overflow ? "Scrollable lanes" : undefined
          }
          tabIndex={fit && !phone && overflow ? 0 : undefined}
          sx={{
            position: "absolute",
            inset: 0,
            overflow: "auto",
            minWidth: 0,
            ...(phone
              ? {
                  scrollSnapType: "x mandatory",
                  overscrollBehaviorX: "contain",
                }
              : { overscrollBehavior: "contain" }),
          }}
        >
          <Box
            ref={content}
            style={phone ? { "--tc-lane-template": phoneTemplate } : undefined}
            sx={
              phone
                ? {
                    position: "relative",
                    width: pageWidth ? pageWidth * laneCount : "100%",
                    // Only the lane on screen sets a row's height: the
                    // hidden pages of the header and of every row take none,
                    // so a short lane shows no empty block under its cells.
                    "& > * > [inert]": {
                      height: 0,
                      minHeight: 0,
                      paddingTop: 0,
                      paddingBottom: 0,
                      borderTopWidth: 0,
                      borderBottomWidth: 0,
                      overflow: "hidden",
                    },
                  }
                : {
                    minWidth: gridMinWidth(laneCount, gutters),
                    pr: fit ? 0 : 2,
                  }
            }
          >
            {phone
              ? laneIds.map((id, index) => (
                  // Anchor before the difference gutter and keep the snap
                  // area in view even after scrolling past the lane header.
                  <Box
                    key={id}
                    aria-hidden
                    sx={{
                      position: "absolute",
                      left: index * pageWidth,
                      top: 0,
                      bottom: 0,
                      width: pageTrack,
                      scrollSnapAlign: "none start",
                      pointerEvents: "none",
                    }}
                  />
                ))
              : null}
            <Box
              sx={{
                position: phone ? "static" : "sticky",
                top: 0,
                zIndex: 3,
                display: "grid",
                gridTemplateColumns: template,
                borderBottom: "1px solid",
                borderColor: "divider",
                bgcolor: "background.paper",
              }}
            >
              {typeof header === "function"
                ? header(phone ? active : null)
                : header}
            </Box>
            {typeof children === "function"
              ? children({ active: phone ? active : null, template })
              : children}
          </Box>
        </Box>
        {showCue ? (
          <Typography
            typography="s3"
            sx={{
              position: "absolute",
              right: 12,
              bottom: 8,
              zIndex: 5,
              px: 1,
              py: 0.25,
              borderRadius: 1,
              bgcolor: "background.paper",
              border: "1px solid",
              borderColor: "divider",
              color: "text.secondary",
              boxShadow: 1,
              ...(fit && { pointerEvents: "none" }),
            }}
          >
            Showing {edges.visible} of {laneCount} lanes · scroll sideways
          </Typography>
        ) : null}
      </Box>
      {footer}
    </Box>
  );
});

LanesGrid.propTypes = {
  header: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  children: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  laneCount: PropTypes.number.isRequired,
  gutters: PropTypes.bool,
  toolbar: PropTypes.node,
  footer: PropTypes.node,
  sx: PropTypes.object,
  phone: PropTypes.bool,
  fit: PropTypes.bool,
  laneIds: PropTypes.arrayOf(PropTypes.string),
  onActiveLane: PropTypes.func,
  pagerRef: PropTypes.object,
};

export default LanesGrid;
