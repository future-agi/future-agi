import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, IconButton, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { copyToClipboard } from "src/utils/copyToClipboard";

// Design System code block: monospace 12/18 on bg.muted with a hairline,
// a copy control floating top-right. `wrap` for prose (prompts), off for code.
// `copyText` copies something other than what's shown — a snippet that
// displays keys masked copies the real ones.
// The control is one of: a caller's `action` node, a small outlined "Copy"
// button (`copyLabel`, with `ariaLabel` keeping a caller's accessible name),
// or the default icon button. Every one floats inside the block, and the
// code's right padding grows to its width so no line ends beneath it.
// Unwrapped code scrolls sideways. Padding alone doesn't stop a long line
// painting under the control (overflow shows through the padding box), so
// while more of a line lies to the right, the code fades out over 24px just
// before the reserved width and stays hidden beneath the control.
// Narrow blocks (under COMPACT px of their own width, e.g. a phone) with a
// `label` or a button put the control in a 32px header row above the code
// instead, with the label as a caption on its left: nothing floats over a line there, so the
// code reserves no right padding and only the right-edge fade remains.
// That fade ends at the code's own edge (UX iteration 5, SH2): the last 24px
// of visible code fade out and nothing paints in the 12px padding, so a cut
// line reads as "scroll for more" rather than as text clipped at the border.
// A command never wraps (white-space: pre). A block shown with `wrap` breaks
// only at spaces, so an unbroken token (a URL, a path) can still overflow;
// it is measured and faded the same way.
// `hangingIndent` (with `wrap`) is for a one-line shell command in a narrow
// column: it wraps instead of scrolling, between words and never between a
// flag and its value, and every wrapped line is indented 2ch under the first
// so it reads as one command. The copy is still the single line as written.
// `quietScrollbar` keeps unwrapped code scrollable (trackpad, Shift+wheel,
// arrow keys once focused) but hides the scrollbar track; the edge fade is
// what says there is more. A thin thumb shows on hover and focus.
const COMPACT = 600;
const EDGE = 6;
const GAP = 8;
const FADE = 24;
const PAD = 12;
const LINE = 18;

// A transparent thin scrollbar, so the block's height never changes when the
// thumb shows on hover or focus. The standard properties cover Chrome, Edge
// and Firefox; the -webkit- rules cover Safari, which ignores them.
const quietScrollbarSx = {
  scrollbarWidth: "thin",
  scrollbarColor: "transparent transparent",
  "&:hover, &:focus-visible": {
    scrollbarColor: (theme) => `${theme.palette.text.disabled} transparent`,
  },
  "&::-webkit-scrollbar": { height: 6 },
  "&::-webkit-scrollbar-track": { bgcolor: "transparent" },
  "&::-webkit-scrollbar-thumb": { bgcolor: "transparent", borderRadius: 3 },
  "&:hover::-webkit-scrollbar-thumb, &:focus-visible::-webkit-scrollbar-thumb":
    { bgcolor: "text.disabled" },
};

// A one-line command as unbreakable runs: each word, with a flag kept beside
// its value (`--suite <suite-version-id>`), so a wrap falls only between them,
// never inside a placeholder or after a hyphen. The text is unchanged, so a
// selection copies exactly what the copy button does.
function commandRuns(code) {
  const words = code.split(" ");
  const runs = [];
  for (let i = 0; i < words.length; i += 1) {
    const next = words[i + 1];
    if (words[i].startsWith("-") && next && !next.startsWith("-") && next !== "&&") {
      runs.push(`${words[i]} ${next}`);
      i += 1;
    } else runs.push(words[i]);
  }
  return runs.map((run, i) => (
    <React.Fragment key={i}>
      {i > 0 && " "}
      <Box component="span" sx={{ whiteSpace: "nowrap" }}>
        {run}
      </Box>
    </React.Fragment>
  ));
}

// Two mask layers (alpha only): in the band beside the control, code fades
// out over FADE px and stays hidden beneath it; below the band, lines fade
// over the last FADE px of the block. Either way the fade says "scroll for more".
function fadeMask(reserve, band) {
  const beside = `linear-gradient(to right, black calc(100% - ${reserve + FADE}px), transparent calc(100% - ${reserve}px))`;
  const below = `linear-gradient(to right, black calc(100% - ${FADE}px), transparent)`;
  const layers = {
    image: `${beside}, ${below}`,
    size: `100% ${band}px, 100% calc(100% - ${band}px)`,
    position: "left top, left bottom",
    repeat: "no-repeat",
  };
  return {
    WebkitMaskImage: layers.image,
    maskImage: layers.image,
    WebkitMaskSize: layers.size,
    maskSize: layers.size,
    WebkitMaskPosition: layers.position,
    maskPosition: layers.position,
    WebkitMaskRepeat: layers.repeat,
    maskRepeat: layers.repeat,
  };
}

export default function CodeBlock({
  code,
  wrap = false,
  onCopy,
  copyText,
  action,
  label,
  copyLabel,
  ariaLabel,
  hangingIndent = false,
  quietScrollbar = false,
}) {
  const [copyState, setCopyState] = useState("idle");
  const copied = copyState === "copied";
  const copyFailed = copyState === "failed";
  const [reserve, setReserve] = useState(null);
  const [more, setMore] = useState(false);
  const [compact, setCompact] = useState(false);
  const rootRef = useRef(null);
  const controlRef = useRef(null);
  const preRef = useRef(null);
  const timer = useRef(null);
  // With `quietScrollbar`, whether the code is wider than the block: the thin
  // scrollbar then sits in place of the bottom padding, so the space under
  // the last line stays the same as a block that doesn't scroll.
  const [overflows, setOverflows] = useState(false);
  useEffect(() => {
    const pre = preRef.current;
    if (!pre || !quietScrollbar) return undefined;
    let alive = true;
    const check = () => {
      if (alive) setOverflows(pre.scrollWidth > pre.clientWidth + 1);
    };
    check();
    document.fonts?.ready?.then(check).catch(() => undefined);
    let observer;
    if (typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(check);
      observer.observe(pre);
    }
    return () => {
      alive = false;
      observer?.disconnect();
    };
  }, [quietScrollbar, code]);
  useEffect(() => () => clearTimeout(timer.current), []);
  const copy = async () => {
    const ok = await copyToClipboard(copyText ?? code);
    if (ok) onCopy?.();
    setCopyState(ok ? "copied" : "failed");
    clearTimeout(timer.current);
    timer.current = setTimeout(() => setCopyState("idle"), 1500);
  };
  const floating = Boolean(action || copyLabel);
  // A narrow block with only the copy icon keeps it beside the code: a header
  // row holding just the icon reads as a blank line above one-line code.
  const header = compact && Boolean(label || floating);
  // The block's own width decides the layout (not the viewport): a block in a
  // narrow column behaves like one on a phone. Unmeasured (0) stays floating.
  useEffect(() => {
    const node = rootRef.current;
    if (!node) return undefined;
    const measure = () => {
      const width = node.getBoundingClientRect().width;
      setCompact(width > 0 && width < COMPACT);
    };
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  // Measure the control (width to reserve, height of the band it covers) so
  // the code never runs under it.
  useEffect(() => {
    const node = controlRef.current;
    if (!node || header) return undefined;
    const measure = () => {
      const box = node.getBoundingClientRect();
      // The band ends on a line boundary (12px padding, 18px lines), so no line is half hidden.
      const lines = Math.ceil(Math.max(0, box.height + EDGE - PAD) / LINE);
      const next = {
        width: Math.ceil(box.width) + EDGE + GAP,
        band: PAD + lines * LINE,
      };
      setReserve((current) =>
        current && current.width === next.width && current.band === next.band
          ? current
          : next,
      );
    };
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, [floating, header]);
  // Track whether more of a line lies to the right: on scroll, on resize and
  // once the fonts have loaded (a wider monospace face changes scrollWidth
  // without resizing the block).
  useEffect(() => {
    const pre = preRef.current;
    if (!pre) return undefined;
    let alive = true;
    const check = () => {
      if (alive)
        setMore(pre.scrollLeft + pre.clientWidth < pre.scrollWidth - 1);
    };
    check();
    pre.addEventListener("scroll", check, { passive: true });
    document.fonts?.ready?.then(check).catch(() => undefined);
    let observer;
    if (typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(check);
      observer.observe(pre);
    }
    return () => {
      alive = false;
      pre.removeEventListener("scroll", check);
      observer?.disconnect();
    };
  }, [wrap, code, reserve, header]);

  let control;
  if (action) control = action;
  else if (copyLabel)
    control = (
      <Button
        variant="outlined"
        size="small"
        color={copyFailed ? "error" : "inherit"}
        onClick={copy}
        aria-label={ariaLabel}
        startIcon={
          <Iconify
            icon={copied ? "solar:check-read-linear" : "solar:copy-linear"}
            width={14}
          />
        }
        sx={{ bgcolor: "background.paper" }}
      >
        {copied ? "Copied" : copyFailed ? "Couldn't copy" : copyLabel}
      </Button>
    );
  else
    control = (
      <Tooltip
        title={copied ? "Copied" : copyFailed ? "Couldn't copy" : "Copy"}
      >
        <IconButton
          size="small"
          color={copyFailed ? "error" : "default"}
          onClick={copy}
          aria-label={ariaLabel || "Copy code"}
          data-copy-status={copyState}
        >
          <Iconify
            icon={copied ? "solar:check-read-linear" : "solar:copy-linear"}
            width={14}
          />
        </IconButton>
      </Tooltip>
    );

  // Fully shown until 24px before the code's right edge, transparent from that edge into the padding.
  const edgeFade = `linear-gradient(to right, black calc(100% - ${PAD + FADE}px), transparent calc(100% - ${PAD}px))`;
  let codeSx;
  if (header)
    codeSx = {
      pt: 0.5,
      pr: `${PAD}px`,
      ...(more && { WebkitMaskImage: edgeFade, maskImage: edgeFade }),
    };
  else
    codeSx = {
      // The default icon keeps its 40px; a floating button reserves its measured width.
      pr: floating ? (reserve?.width ? `${reserve.width}px` : 11) : 5,
      ...(more &&
        fadeMask(
          floating ? reserve?.width || 88 : 40,
          reserve?.band || PAD + 2 * LINE,
        )),
    };

  return (
    <Box
      ref={rootRef}
      data-code-layout={header ? "header" : "floating"}
      sx={{
        position: "relative",
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.muted",
        minWidth: 0,
      }}
    >
      {header ? (
        <Box
          data-code-header
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 1,
            minHeight: 32,
            pt: `${EDGE}px`,
            pl: 1.5,
            pr: `${EDGE}px`,
          }}
        >
          {/* The code keeps its accessible name; the caption only repeats it visually. */}
          <Typography
            variant="s3"
            color="text.secondary"
            aria-hidden
            noWrap
            sx={{ minWidth: 0 }}
          >
            {label}
          </Typography>
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 1,
              flexShrink: 0,
            }}
          >
            {control}
          </Box>
        </Box>
      ) : (
        <Box
          ref={controlRef}
          sx={{
            position: "absolute",
            top: EDGE,
            right: EDGE,
            zIndex: 1,
            display: "flex",
            alignItems: "center",
            gap: 1,
          }}
        >
          {control}
        </Box>
      )}
      <Box
        component="pre"
        ref={preRef}
        aria-label={label}
        tabIndex={0}
        data-fade-end={String(more)}
        sx={{
          m: 0,
          p: 1.5,
          ...codeSx,
          fontFamily: "monospace",
          fontSize: 11,
          lineHeight: `${LINE}px`,
          color: "text.primary",
          overflowX: "auto",
          whiteSpace: wrap ? "pre-wrap" : "pre",
          ...(wrap &&
            hangingIndent && {
              pl: `calc(${PAD}px + 2ch)`,
              textIndent: "-2ch",
            }),
          ...(quietScrollbar && quietScrollbarSx),
          ...(quietScrollbar && overflows && { pb: 0 }),
        }}
      >
        {wrap && hangingIndent && !code.includes("\n")
          ? commandRuns(code)
          : code}
      </Box>
    </Box>
  );
}

CodeBlock.propTypes = {
  action: PropTypes.node,
  label: PropTypes.string,
  code: PropTypes.string.isRequired,
  wrap: PropTypes.bool,
  onCopy: PropTypes.func,
  copyText: PropTypes.string,
  copyLabel: PropTypes.string,
  ariaLabel: PropTypes.string,
  hangingIndent: PropTypes.bool,
  quietScrollbar: PropTypes.bool,
};
