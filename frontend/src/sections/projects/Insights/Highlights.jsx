import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Collapse,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { CitationChip, EvidenceQuote } from "./Citation";
import {
  distinctHighlights,
  highlightTitle,
  shortTitle,
} from "./insightsFindings";
import { useReport } from "./reportContext";
import { Swatch } from "./parts";

// Inside the hub the section shows this many cards until "Show all" is used.
const HUB_SHOWN = 3;
const HUB_ABOUT = "Examples that show each finding";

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

// A highlight inside the hub: its title, its citation and its quote. Why it
// was picked and its category are the title's tooltip, and the whole card
// opens the example.
function HubHighlightCard({ highlight }) {
  const report = useReport();
  const category = report.categoriesById.get(highlight.category_id);
  const quote =
    highlight.quote || report.previews.get(highlight.unit_id)?.quote || "";
  // Six words at most, as the design writes a highlight's title: the short
  // title written for it when there is one, else the full one cut. The full
  // one leads its tooltip.
  const full = highlightTitle(highlight, Infinity);
  const own = String(highlight.short_title || "").trim();
  const title = shortTitle(own || full);
  const tip = [full !== title ? full : null, highlight.reason, category?.name]
    .filter(Boolean)
    .join(" · ");
  const open = () => report.openExample(highlight.unit_id);
  return (
    <Box
      role="button"
      tabIndex={0}
      aria-label={`Open example: ${title}`}
      onClick={open}
      onKeyDown={(event) => {
        // The citation inside the card handles its own keys.
        if (event.target !== event.currentTarget) return;
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          open();
        }
      }}
      sx={{
        p: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        display: "flex",
        flexDirection: "column",
        gap: 1,
        minWidth: 0,
        bgcolor: "background.paper",
        cursor: "pointer",
        transition: "border-color 120ms",
        "&:hover": { borderColor: "border.hover" },
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "border.focus",
          outlineOffset: 2,
        },
      }}
    >
      <Stack direction="row" spacing={1} alignItems="flex-start">
        <Tooltip describeChild arrow title={tip} enterDelay={300}>
          <Typography
            variant="m3"
            component="p"
            sx={{
              m: 0,
              flex: 1,
              minWidth: 0,
              fontWeight: 600,
              color: "text.primary",
              display: "-webkit-box",
              WebkitLineClamp: 2,
              WebkitBoxOrient: "vertical",
              overflow: "hidden",
            }}
          >
            {title}
          </Typography>
        </Tooltip>
        <CitationChip n={highlight.ref} unitId={highlight.unit_id} />
      </Stack>
      {/* The quote as plain italic text, not a tinted block. */}
      <EvidenceQuote
        quote={quote}
        dense
        sx={{
          py: 0,
          px: 0,
          borderLeft: 0,
          borderRadius: 0,
          bgcolor: "transparent",
          color: "text.secondary",
          display: "-webkit-box",
          WebkitLineClamp: 4,
          WebkitBoxOrient: "vertical",
          overflow: "hidden",
        }}
      />
    </Box>
  );
}

HubHighlightCard.propTypes = { highlight: PropTypes.object.isRequired };

function HubHighlights({ highlights: given }) {
  const report = useReport();
  const runId = report?.runId;
  // A highlight repeating another's quote word for word shows once.
  const highlights = distinctHighlights(
    given,
    (highlight) =>
      highlight.quote || report?.previews?.get(highlight.unit_id)?.quote,
  );
  // "Show all" holds for the run it was chosen on: {runId} or null.
  const [allOf, setAllOf] = useState(null);
  const all = allOf !== null && allOf.runId === runId;
  const many = highlights.length > HUB_SHOWN;
  const shown = all ? highlights : highlights.slice(0, HUB_SHOWN);
  return (
    <Box component="section" aria-labelledby="insights-highlights-title">
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        sx={{ mb: 1.25 }}
      >
        <Typography
          id="insights-highlights-title"
          variant="m3"
          component="h2"
          fontWeight={500}
        >
          Highlights
        </Typography>
        <Tooltip describeChild arrow title={HUB_ABOUT}>
          <Box
            component="span"
            tabIndex={0}
            aria-label={HUB_ABOUT}
            sx={{
              display: "inline-flex",
              color: "text.tertiary",
              borderRadius: "4px",
              "&:focus-visible": {
                outline: "2px solid",
                outlineColor: "border.focus",
              },
            }}
          >
            <Iconify icon="solar:info-circle-linear" width={13} />
          </Box>
        </Tooltip>
        <Box sx={{ flex: 1 }} />
        {many && (
          <Button
            size="small"
            color="inherit"
            onClick={() => setAllOf(all ? null : { runId })}
            aria-expanded={all}
            sx={{ color: "text.secondary" }}
          >
            {all ? `Show ${HUB_SHOWN}` : `Show all ${highlights.length}`}
          </Button>
        )}
      </Stack>
      <Box
        sx={{
          display: "grid",
          gap: 2,
          gridTemplateColumns: {
            xs: "repeat(2, minmax(0, 1fr))",
            md: "repeat(3, minmax(0, 1fr))",
          },
        }}
      >
        {shown.map((highlight) => (
          <HubHighlightCard
            key={`${highlight.ref}-${highlight.unit_id}`}
            highlight={highlight}
          />
        ))}
      </Box>
    </Box>
  );
}

HubHighlights.propTypes = { highlights: PropTypes.array.isRequired };

/** Exemplar conversations the summary points to, as a collapsible grid. */
export default function Highlights({ highlights }) {
  const { inHub } = useInsightsHub();
  const [open, setOpen] = useState(true);
  if (!highlights?.length) return null;
  if (inHub) return <HubHighlights highlights={highlights} />;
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
            width={14}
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
          : `Show ${highlights.length} highlighted examples`}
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
          {highlights.map((highlight) => (
            <HighlightCard
              key={`${highlight.ref}-${highlight.unit_id}`}
              highlight={highlight}
            />
          ))}
        </Box>
      </Collapse>
    </Box>
  );
}

Highlights.propTypes = { highlights: PropTypes.array };
