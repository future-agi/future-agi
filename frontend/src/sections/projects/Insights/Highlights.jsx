import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Collapse, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { CitationChip, EvidenceQuote } from "./Citation";
import { highlightTitle } from "./insightsFindings";
import { useReport } from "./reportContext";
import { Swatch } from "./parts";

function HighlightCard({ highlight }) {
  const report = useReport();
  const category = report.categoriesById.get(highlight.category_id);
  const quote =
    highlight.quote || report.previews.get(highlight.unit_id)?.quote || "";
  const title = highlightTitle(highlight);
  return (
    <Box
      sx={{
        p: 1.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        display: "flex",
        flexDirection: "column",
        gap: 1,
        minWidth: 0,
        bgcolor: "background.paper",
      }}
    >
      <Stack direction="row" spacing={1} alignItems="flex-start">
        <Typography
          variant="subtitle2"
          title={highlight.summary}
          sx={{
            flex: 1,
            minWidth: 0,
            lineHeight: 1.45,
            display: "-webkit-box",
            WebkitLineClamp: 3,
            WebkitBoxOrient: "vertical",
            overflow: "hidden",
          }}
        >
          {title}
        </Typography>
        <CitationChip n={highlight.ref} unitId={highlight.unit_id} />
      </Stack>
      {highlight.reason && (
        <Typography
          variant="body2"
          color="text.secondary"
          sx={{ typography: "s1_2" }}
        >
          {highlight.reason}
        </Typography>
      )}
      <EvidenceQuote quote={quote} dense />
      {category && (
        <Stack direction="row" spacing={0.5} alignItems="center">
          <Swatch color={report.colorOf(category.id)} size={8} />
          <Typography
            variant="caption"
            color="text.secondary"
            noWrap
            title={category.name}
          >
            {category.name}
          </Typography>
        </Stack>
      )}
      <Stack
        direction="row"
        spacing={1}
        justifyContent="flex-end"
        sx={{ mt: "auto", pt: 0.25 }}
      >
        {category && (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => report.openCategory(category.id)}
            sx={{
              py: 0.25,
              px: 1,
              whiteSpace: "nowrap",
              flexShrink: 0,
            }}
          >
            View category
          </Button>
        )}
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={() => report.openExample(highlight.unit_id)}
          sx={{
            py: 0.25,
            px: 1,
            whiteSpace: "nowrap",
            flexShrink: 0,
          }}
        >
          Open example
        </Button>
      </Stack>
    </Box>
  );
}

HighlightCard.propTypes = { highlight: PropTypes.object.isRequired };

// In the hub the grid starts with this many cards.
const HUB_FIRST = 3;

/** Exemplar conversations the summary points to, as a collapsible grid. */
export default function Highlights({ highlights }) {
  const { inHub } = useInsightsHub();
  const runId = useReport()?.runId;
  const [open, setOpen] = useState(true);
  // "Show all" holds for the run it was chosen on: {runId} or null.
  const [allOf, setAllOf] = useState(null);
  const all = allOf !== null && allOf.runId === runId;
  if (!highlights?.length) return null;
  const many = inHub && highlights.length > HUB_FIRST;
  const shown = many && !all ? highlights.slice(0, HUB_FIRST) : highlights;
  return (
    <Box component="section" aria-label="Highlighted examples">
      <Button
        color="inherit"
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
        endIcon={
          <Iconify
            icon={
              open ? "solar:alt-arrow-up-linear" : "solar:alt-arrow-down-linear"
            }
            width={16}
          />
        }
        sx={{
          px: 0.75,
          ml: -0.75,
          color: "text.primary",
        }}
      >
        {open
          ? "Hide highlighted examples"
          : `Show ${shown.length} highlighted examples`}
      </Button>
      <Collapse in={open}>
        <Box
          sx={{
            mt: 1,
            display: "grid",
            gap: 1.5,
            gridTemplateColumns: "repeat(auto-fill, minmax(260px, 1fr))",
          }}
        >
          {shown.map((highlight) => (
            <HighlightCard
              key={`${highlight.ref}-${highlight.unit_id}`}
              highlight={highlight}
            />
          ))}
        </Box>
        {many && (
          <Button
            size="small"
            color="inherit"
            onClick={() => setAllOf(all ? null : { runId })}
            aria-expanded={all}
            sx={{ mt: 1, px: 0.75, ml: -0.75, color: "text.secondary" }}
          >
            {all ? `Show ${HUB_FIRST}` : `Show all ${highlights.length}`}
          </Button>
        )}
      </Collapse>
    </Box>
  );
}

Highlights.propTypes = { highlights: PropTypes.array };
