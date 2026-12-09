import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import { Box, Stack, Typography } from "@mui/material";
import { highlightMatches } from "src/components/VoiceDetailDrawerV2/highlightMatches";
import CodeBlock from "../world/CodeBlock";
import { OVERVIEW_COPY } from "./overview.constants";
import { DebouncedSearch } from "./StartingDataGrid";

const LINE_HEIGHT = 20;

const countOf = (haystack, needle) => {
  let n = 0;
  for (let i = haystack.indexOf(needle); i !== -1; n += 1)
    i = haystack.indexOf(needle, i + needle.length);
  return n;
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
  const { lower, lines, widest } = useMemo(() => {
    const split = code.split("\n");
    return {
      lower: code.toLowerCase(),
      lines: split,
      widest: split.reduce((max, line) => Math.max(max, line.length), 0),
    };
  }, [code]);
  const [query, setQuery] = useState("");
  const matches = useMemo(
    () => (query ? countOf(lower, query) : 0),
    [lower, query],
  );
  const body = useRef(null);
  const virtualizer = useVirtualizer({
    count: lines.length,
    getScrollElement: () => body.current,
    // The box's height before it is measured, so the first paint fills it.
    initialRect: { width: 0, height: 360 },
    estimateSize: () => LINE_HEIGHT,
    overscan: 20,
  });

  // Bring the first match into view.
  useEffect(() => {
    const first = query ? lower.indexOf(query) : -1;
    if (first === -1) return;
    const line = lower.slice(0, first).split("\n").length - 1;
    virtualizer.scrollToIndex(line, { align: "center" });
  }, [lower, query, virtualizer]);

  return (
    <Box sx={{ p: 1.5 }}>
      <Stack direction="row" alignItems="center" spacing={1.5} sx={{ mb: 1.5 }}>
        <DebouncedSearch label={OVERVIEW_COPY.searchJson} onQuery={setQuery} />
        {query && (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {OVERVIEW_COPY.jsonMatches(matches)}
          </Typography>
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
              {matches
                ? highlightMatches(lines[item.index], query)
                : lines[item.index]}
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
