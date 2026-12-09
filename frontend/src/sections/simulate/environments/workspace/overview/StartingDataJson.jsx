import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import { Box, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CodeBlock from "../world/CodeBlock";
import { OVERVIEW_COPY } from "./overview.constants";
import { DebouncedSearch } from "./StartingDataGrid";

const LINE_HEIGHT = 20;
const MARK_SX = {
  bgcolor: "warning.lighter",
  color: "warning.darker",
  px: "2px",
  borderRadius: "4px",
};
const ACTIVE_MARK_SX = {
  ...MARK_SX,
  bgcolor: "warning.main",
  color: "warning.contrastText",
};

// Index of the first value in the sorted list that is >= target.
const lowerBound = (sorted, target) => {
  let lo = 0;
  let hi = sorted.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (sorted[mid] < target) lo = mid + 1;
    else hi = mid;
  }
  return lo;
};

// Only the lines in view render, so a few MB of JSON scrolls and searches
// without stalling; matches are marked line by line.
export default function StartingDataJson({ baseEnvironment }) {
  const code = useMemo(
    () =>
      typeof baseEnvironment === "string"
        ? baseEnvironment
        : JSON.stringify(baseEnvironment, null, 2),
    [baseEnvironment],
  );
  const { lower, lines, lineStarts, widest } = useMemo(() => {
    const split = code.split("\n");
    const starts = [];
    let at = 0;
    for (const line of split) {
      starts.push(at);
      at += line.length + 1;
    }
    return {
      lower: code.toLowerCase(),
      lines: split,
      lineStarts: starts,
      widest: split.reduce((max, line) => Math.max(max, line.length), 0),
    };
  }, [code]);
  const [query, setQuery] = useState("");
  // Where each match starts in the code, in order.
  const matches = useMemo(() => {
    const found = [];
    if (!query) return found;
    for (
      let i = lower.indexOf(query);
      i !== -1;
      i = lower.indexOf(query, i + query.length)
    )
      found.push(i);
    return found;
  }, [lower, query]);
  const [active, setActive] = useState(0);
  useEffect(() => setActive(0), [matches]);
  const step = (by) =>
    matches.length &&
    setActive((at) => (at + by + matches.length) % matches.length);

  const body = useRef(null);
  const virtualizer = useVirtualizer({
    count: lines.length,
    getScrollElement: () => body.current,
    // The box's height before it is measured, so the first paint fills it.
    initialRect: { width: 0, height: 360 },
    estimateSize: () => LINE_HEIGHT,
    overscan: 20,
  });

  // Bring the current match into view, sideways too on long lines.
  useEffect(() => {
    if (!matches.length) return undefined;
    const line = lowerBound(lineStarts, matches[active] + 1) - 1;
    virtualizer.scrollToIndex(line, { align: "center" });
    const frame = requestAnimationFrame(() => {
      const box = body.current;
      const mark = box?.querySelector("mark[data-active]");
      if (!mark) return;
      const left = mark.offsetLeft;
      if (
        left < box.scrollLeft ||
        left + mark.offsetWidth > box.scrollLeft + box.clientWidth
      )
        box.scrollLeft = Math.max(0, left - box.clientWidth / 3);
    });
    return () => cancelAnimationFrame(frame);
  }, [active, matches, lineStarts, virtualizer]);

  const renderLine = (index) => {
    const text = lines[index];
    if (!matches.length) return text;
    const start = lineStarts[index];
    const parts = [];
    let from = 0;
    for (
      let m = lowerBound(matches, start);
      m < matches.length && matches[m] < start + text.length;
      m += 1
    ) {
      const at = matches[m] - start;
      if (at > from) parts.push(text.slice(from, at));
      parts.push(
        <Box
          key={at}
          component="mark"
          data-active={m === active || undefined}
          sx={m === active ? ACTIVE_MARK_SX : MARK_SX}
        >
          {text.slice(at, at + query.length)}
        </Box>,
      );
      from = at + query.length;
    }
    parts.push(text.slice(from));
    return parts;
  };

  return (
    <Box sx={{ p: 1.5 }}>
      <Stack direction="row" alignItems="center" spacing={1.5} sx={{ mb: 1.5 }}>
        <DebouncedSearch
          label={OVERVIEW_COPY.searchJson}
          onQuery={setQuery}
          onKeyDown={(event) => {
            if (event.key !== "Enter") return;
            event.preventDefault();
            step(event.shiftKey ? -1 : 1);
          }}
        />
        {query && (
          <Stack direction="row" alignItems="center" spacing={0.5}>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {OVERVIEW_COPY.jsonMatch(active + 1, matches.length)}
            </Typography>
            <IconButton
              size="small"
              aria-label={OVERVIEW_COPY.previousMatch}
              disabled={matches.length < 2}
              onClick={() => step(-1)}
            >
              <Iconify icon="solar:alt-arrow-up-linear" width={16} />
            </IconButton>
            <IconButton
              size="small"
              aria-label={OVERVIEW_COPY.nextMatch}
              disabled={matches.length < 2}
              onClick={() => step(1)}
            >
              <Iconify icon="solar:alt-arrow-down-linear" width={16} />
            </IconButton>
          </Stack>
        )}
      </Stack>
      <CodeBlock file={OVERVIEW_COPY.startingFile} code={code} bodyRef={body}>
        <Box
          component="span"
          sx={{
            display: "block",
            position: "relative",
            height: virtualizer.getTotalSize(),
            minWidth: `${widest}ch`,
          }}
        >
          {virtualizer.getVirtualItems().map((item) => (
            <Box
              key={item.key}
              component="span"
              sx={{
                display: "block",
                position: "absolute",
                top: 0,
                left: 0,
                height: LINE_HEIGHT,
                lineHeight: `${LINE_HEIGHT}px`,
                transform: `translateY(${item.start}px)`,
              }}
            >
              {renderLine(item.index)}
            </Box>
          ))}
        </Box>
      </CodeBlock>
    </Box>
  );
}

StartingDataJson.propTypes = {
  baseEnvironment: PropTypes.oneOfType([
    PropTypes.object,
    PropTypes.array,
    PropTypes.string,
  ]).isRequired,
};
