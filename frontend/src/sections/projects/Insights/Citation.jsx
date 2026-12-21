import Section from "src/components/section";
import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ListSubheader,
  Menu,
  MenuItem,
  Popper,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { useRunUnit } from "./insightsApi";
import { citedLine, parseCitations } from "./insightsCitations";
import { highlightTitle } from "./insightsFindings";
import { useReport } from "./reportContext";
import { Swatch } from "./parts";

const OPEN_DELAY = 220;
const CLOSE_DELAY = 160;

// A fragment of JSON or code (`"status": "failed"`, `{"sent": true}`) is
// shown as written, in monospace; a quote that carries its own quote marks
// is not wrapped in more.
const CODE_LIKE = /^\s*[[{]|"[^"\n]*"\s*:/;
const OWN_QUOTES = /^\s*["'“‘][\s\S]*["'”’]\s*$/;

/** A quote set off as evidence: a tinted block with an accent rule. */
export function EvidenceQuote({ quote, dense, sx }) {
  if (!quote) return null;
  const code = CODE_LIKE.test(quote);
  const bare = code || OWN_QUOTES.test(quote);
  return (
    <Box
      component="blockquote"
      sx={{
        m: 0,
        py: dense ? 0.5 : 0.75,
        px: dense ? 1 : 1.25,
        borderLeft: "2px solid",
        borderColor: "text.disabled",
        borderRadius: "0 4px 4px 0",
        bgcolor: "action.hover",
        color: "text.primary",
        fontSize: (dense ? 12 : 13) - (code ? 1 : 0),
        lineHeight: 1.55,
        fontStyle: code ? "normal" : "italic",
        ...(code && {
          fontFamily: "ui-monospace, SFMono-Regular, monospace",
          whiteSpace: "pre-wrap",
        }),
        overflowWrap: "anywhere",
        ...sx,
      }}
    >
      {bare ? quote : `“${quote}”`}
    </Box>
  );
}

EvidenceQuote.propTypes = {
  quote: PropTypes.string,
  dense: PropTypes.bool,
  sx: PropTypes.object,
};

// The hover card's body. Highlights and findings already carry a title,
// summary or quote; anything missing is read from the unit itself.
function CitationCard({ n, unitId }) {
  const report = useReport();
  const { inHub } = useInsightsHub();
  const known = report?.previews?.get(unitId) || {};
  const needsUnit = !known.summary;
  const unit = useRunUnit(report?.runId, unitId, {
    enabled: needsUnit,
    unitsUrl: report?.unitsUrl,
  });
  const data = unit.data;
  const quote =
    known.quote || data?.facets?.evidence?.find((e) => e?.quote)?.quote || "";
  const summary = known.summary || data?.summary || data?.facets?.summary;
  const title =
    (known.title && highlightTitle({ title: known.title })) ||
    data?.label ||
    (summary ? highlightTitle({ summary }) : "");
  const categoryId =
    known.categoryId || data?.sub_category_id || data?.category_id;
  const category = categoryId && report?.categoriesById?.get(categoryId);
  return (
    <Stack spacing={1}>
      <Stack direction="row" spacing={1} alignItems="center">
        <Typography
          variant="caption"
          fontWeight={600}
          color="text.secondary"
          sx={{ fontVariantNumeric: "tabular-nums" }}
        >
          #{n}
        </Typography>
        {category && (
          <Stack
            direction="row"
            spacing={0.5}
            alignItems="center"
            sx={{ minWidth: 0 }}
          >
            <Swatch color={report.colorOf(category.id)} size={8} />
            <Typography variant="caption" color="text.secondary" noWrap>
              {category.name}
            </Typography>
          </Stack>
        )}
      </Stack>
      {inHub && unitId && (
        <Typography
          variant="caption"
          color="text.secondary"
          data-testid="citation-unit-id"
          title={unitId}
          noWrap
          sx={{ fontFamily: "ui-monospace, SFMono-Regular, monospace" }}
        >
          {unitId}
        </Typography>
      )}
      {needsUnit && unit.isLoading ? (
        <Stack spacing={0.5}>
          <Skeleton variant="text" width="80%" />
          <Skeleton variant="text" />
          <Skeleton variant="text" width="60%" />
        </Stack>
      ) : (
        <>
          {title && (
            <Typography variant="subtitle2" sx={{ lineHeight: 1.4 }}>
              {title}
            </Typography>
          )}
          {summary && (
            <Typography
              variant="body2"
              color="text.secondary"
              sx={{
                typography: "m3",
                display: "-webkit-box",
                WebkitLineClamp: 4,
                WebkitBoxOrient: "vertical",
                overflow: "hidden",
              }}
            >
              {summary}
            </Typography>
          )}
          <EvidenceQuote quote={quote} dense />
          {!title && !summary && unit.isError && (
            <Typography variant="body2" color="text.secondary">
              This example could not be loaded.
            </Typography>
          )}
        </>
      )}
      <Typography variant="caption" color="text.disabled">
        Click to open the example
      </Typography>
    </Stack>
  );
}

CitationCard.propTypes = {
  n: PropTypes.number.isRequired,
  unitId: PropTypes.string,
};

/**
 * "#n": opens the cited example on click and previews it on hover or focus
 * (title, summary and the supporting quote).
 */
export function CitationChip({ n, unitId }) {
  const report = useReport();
  const target = unitId || report?.refIndex?.get(n)?.unitId;
  const [anchor, setAnchor] = useState(null);
  const timers = useRef({});
  const cardId = useId();

  useEffect(() => {
    const own = timers.current;
    return () => {
      clearTimeout(own.open);
      clearTimeout(own.close);
    };
  }, []);

  const scheduleOpen = (element) => {
    clearTimeout(timers.current.close);
    clearTimeout(timers.current.open);
    timers.current.open = setTimeout(() => setAnchor(element), OPEN_DELAY);
  };
  const scheduleClose = () => {
    clearTimeout(timers.current.open);
    clearTimeout(timers.current.close);
    timers.current.close = setTimeout(() => setAnchor(null), CLOSE_DELAY);
  };
  const keep = () => clearTimeout(timers.current.close);

  return (
    <>
      <Box
        component="button"
        type="button"
        onClick={(event) => {
          event.stopPropagation();
          setAnchor(null);
          if (target) report?.openExample?.(target);
        }}
        onMouseEnter={(event) => target && scheduleOpen(event.currentTarget)}
        onMouseLeave={scheduleClose}
        onFocus={(event) => target && setAnchor(event.currentTarget)}
        onBlur={scheduleClose}
        onKeyDown={(event) => {
          if (event.key === "Escape") setAnchor(null);
        }}
        aria-label={`Open example ${n}`}
        aria-describedby={anchor ? cardId : undefined}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          minWidth: 22,
          height: 18,
          px: 0.5,
          mx: 0.25,
          border: "1px solid",
          borderColor: anchor ? "border.selected" : "divider",
          borderRadius: "4px",
          bgcolor: anchor ? "action.selected" : "background.neutral",
          color: anchor ? "text.primary" : "text.secondary",
          font: "inherit",
          typography: "s2",
          fontWeight: 600,
          fontStyle: "normal",
          lineHeight: 1,
          verticalAlign: "1px",
          cursor: "pointer",
          fontVariantNumeric: "tabular-nums",
          "&:hover": { color: "text.primary", borderColor: "border.hover" },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "border.focus",
            outlineOffset: 1,
          },
        }}
      >
        #{n}
      </Box>
      <Popper
        open={Boolean(anchor && target)}
        anchorEl={anchor}
        placement="bottom-start"
        sx={{ zIndex: (theme) => theme.zIndex.modal + 1 }}
        modifiers={[{ name: "offset", options: { offset: [0, 6] } }]}
      >
        <Section
          variant="panel"
          id={cardId}
          role="tooltip"
          onMouseEnter={keep}
          onMouseLeave={scheduleClose}
          sx={{
            bgcolor: "background.paper",
            width: 340,
            p: 1.75,

            borderColor: "divider",

            boxShadow: (theme) => theme.customShadows?.dropdown,
          }}
        >
          {anchor && target && <CitationCard n={n} unitId={target} />}
        </Section>
      </Popper>
    </>
  );
}

CitationChip.propTypes = {
  n: PropTypes.number.isRequired,
  unitId: PropTypes.string,
};

// What the "+N" list calls the units it cites; sessions read as conversations.
const LIST_NOUN = { traces: "traces", spans: "spans", users: "users" };

/**
 * "+N": citations folded away. Clicking it sets them out in its place, in
 * the line, so they wrap with the text instead of floating over it. In the
 * Insights hub it opens a list of them instead, each opening its example.
 */
export function MoreRefs({ refs }) {
  const report = useReport();
  const { inHub } = useInsightsHub();
  const [open, setOpen] = useState(false);
  const [menuAnchor, setMenuAnchor] = useState(null);
  const shown = useRef(null);
  const byKeyboard = useRef(false);

  // Opened from the keyboard, focus moves to the first ref set out, not to
  // the page, now that the "+N" it was on is gone.
  useEffect(() => {
    if (open && byKeyboard.current)
      shown.current?.querySelector("button")?.focus();
  }, [open]);

  if (!refs?.length) return null;
  const listed = inHub
    ? refs
        .map((n) => ({ n, unitId: report?.refIndex?.get(n)?.unitId }))
        .filter((ref) => ref.unitId)
    : [];
  if (open)
    return (
      <Box component="span" ref={shown} sx={{ whiteSpace: "normal" }}>
        {refs.map((n) => (
          <CitationChip key={n} n={n} />
        ))}
      </Box>
    );
  const asMenu = inHub && listed.length > 0;
  const button = (
    <Box
      component="button"
      type="button"
      onClick={(event) => {
        event.stopPropagation();
        if (asMenu) {
          setMenuAnchor(event.currentTarget);
          return;
        }
        byKeyboard.current = event.detail === 0;
        setOpen(true);
      }}
      aria-label={`Show ${refs.length} more ${refs.length === 1 ? "example" : "examples"}`}
      aria-haspopup={asMenu ? "menu" : undefined}
      aria-expanded={asMenu ? Boolean(menuAnchor) : undefined}
      sx={{
        display: "inline-flex",
        alignItems: "center",
        height: 18,
        px: 0.5,
        mx: 0.25,
        border: "1px dashed",
        borderColor: "divider",
        borderRadius: "4px",
        bgcolor: "transparent",
        color: "text.secondary",
        font: "inherit",
        typography: "s2",
        fontWeight: 600,
        fontStyle: "normal",
        lineHeight: 1,
        verticalAlign: "1px",
        cursor: "pointer",
        "&:hover": { color: "text.primary", borderColor: "border.hover" },
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "border.focus",
          outlineOffset: 1,
        },
      }}
    >
      +{refs.length}
    </Box>
  );
  if (!asMenu) return button;
  const close = () => setMenuAnchor(null);
  const listTitle = `More cited ${LIST_NOUN[report?.unit] || "conversations"}`;
  return (
    <>
      {button}
      <Menu
        anchorEl={menuAnchor}
        open={Boolean(menuAnchor)}
        onClose={close}
        onClick={(event) => event.stopPropagation()}
        MenuListProps={{
          "aria-label": listTitle,
          dense: true,
          subheader: (
            <ListSubheader
              component="li"
              role="presentation"
              disableSticky
              sx={{ typography: "s3", lineHeight: "25px" }}
            >
              {listTitle}
            </ListSubheader>
          ),
        }}
        PaperProps={{ sx: { width: 340 } }}
      >
        {listed.map(({ n, unitId }) => (
          <MenuItem
            key={n}
            onClick={() => {
              close();
              report?.openExample?.(unitId);
            }}
            sx={{ gap: 1 }}
          >
            <Typography
              variant="caption"
              fontWeight={600}
              color="text.secondary"
              sx={{ fontVariantNumeric: "tabular-nums", flexShrink: 0 }}
            >
              #{n}
            </Typography>
            <Typography variant="body2" noWrap sx={{ typography: "s1" }}>
              {citedLine(report?.previews, unitId)}
            </Typography>
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}

MoreRefs.propTypes = { refs: PropTypes.arrayOf(PropTypes.number) };

// Text that only separates two citations: ", ", " and ", "; ".
const SEPARATOR = /^[\s,;&]*(?:and)?[\s,;&]*$/i;

/**
 * Prose with "#n" citations rendered as chips. `extraRefs` are cited without
 * being written in the text; they follow it. Refs in `hiddenRefs` are left
 * out, and `moreRefs` (if any) render as one "+N" where the first hidden
 * ref was, or at the end.
 */
export function CitedText({
  text,
  extraRefs,
  hiddenRefs,
  moreRefs,
  variant = "body2",
  component = "span",
  sx,
}) {
  const report = useReport();
  const segments = parseCitations(text, report?.refIndex);
  const hide = (n) => hiddenRefs?.has(n);
  let morePlaced = !moreRefs?.length;
  const more = () => {
    if (morePlaced) return null;
    morePlaced = true;
    return <MoreRefs refs={moreRefs} />;
  };
  // Resolve folding first: a grouped segment may place +N while the next
  // individual reference renders nothing at all.
  const rendered = segments.map((segment, i) => {
    if (segment.type === "text") return null;
    const visible = segment.refs.filter((n) => !hide(n));
    const folded = visible.length < segment.refs.length;
    const overflow = folded ? more() : null;
    if (!visible.length && !overflow) return null;
    return (
      <Box component="span" key={i} sx={{ whiteSpace: "nowrap" }}>
        {visible.map((n) => (
          <CitationChip key={n} n={n} />
        ))}
        {overflow}
      </Box>
    );
  });
  const parts = segments.map((segment, i) => {
    if (segment.type !== "text") return rendered[i];
    if (
      SEPARATOR.test(segment.text) &&
      segments[i - 1]?.type === "refs" &&
      segments[i + 1]?.type === "refs" &&
      (!rendered[i - 1] || !rendered[i + 1])
    )
      return null;
    return <React.Fragment key={i}>{segment.text}</React.Fragment>;
  });
  const extra = (extraRefs || []).filter((n) => !hide(n));
  const folded = (extraRefs || []).length > extra.length;
  return (
    <Typography variant={variant} component={component} sx={sx}>
      {parts}
      {(extra.length > 0 || (folded && !morePlaced)) && (
        <Box component="span" sx={{ whiteSpace: "nowrap", ml: 0.25 }}>
          {extra.map((n) => (
            <CitationChip key={n} n={n} />
          ))}
          {more()}
        </Box>
      )}
    </Typography>
  );
}

CitedText.propTypes = {
  text: PropTypes.string,
  extraRefs: PropTypes.arrayOf(PropTypes.number),
  hiddenRefs: PropTypes.instanceOf(Set),
  moreRefs: PropTypes.arrayOf(PropTypes.number),
  variant: PropTypes.string,
  component: PropTypes.elementType,
  sx: PropTypes.object,
};
