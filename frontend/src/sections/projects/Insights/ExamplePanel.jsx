import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { ClosableDialog } from "src/components/custom-dialog";
import {
  Box,
  Button,
  ButtonBase,
  IconButton,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import { useNavigate } from "react-router";
import Iconify from "src/components/iconify";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { UNITS } from "src/sections/projects/observePopulation";
import { CitedLine, EvidenceQuote } from "./Citation";
import SideDrawer from "src/components/side-drawer";
import { useCitedImage, useRunUnit } from "./insightsApi";
import { citedInCategory, refForUnit } from "./insightsCitations";
import { categoriesFor } from "./insightsDistribution";
import {
  evidenceRanges,
  splitByRanges,
  unplacedEvidence,
} from "./insightsEvidence";
import { highlightTitle } from "./insightsFindings";
import {
  formatCost,
  formatCount,
  formatLatency,
  formatSpan,
  formatWhen,
} from "./insightsFormat";
import { unitLink, userPageLink } from "./insightsLinks";
import { useReport } from "./reportContext";
import { AttributePills, ErrorState, FacetLabels, Swatch } from "./parts";

export const EXAMPLE_PANEL_WIDTH = 600;

function metricParts(metrics = {}, unit) {
  return [
    unit === "users" &&
      Number.isFinite(metrics.sessions) &&
      `${formatCount(metrics.sessions)} sessions`,
    unit === "users" &&
      Number.isFinite(metrics.active_days) &&
      `${formatCount(metrics.active_days)} active days`,
    unit !== "traces" &&
      Number.isFinite(metrics.traces) &&
      `${formatCount(metrics.traces)} traces`,
    Number.isFinite(metrics.turns) &&
      `${formatCount(metrics.turns)} ${metrics.turns === 1 ? "turn" : "turns"}`,
    Number.isFinite(metrics.latency_ms) &&
      `${formatLatency(metrics.latency_ms)} median latency`,
    Number.isFinite(metrics.duration_s) &&
      `${formatSpan(metrics.duration_s)} long`,
    Number.isFinite(metrics.errors) &&
      `${formatCount(metrics.errors)} ${metrics.errors === 1 ? "error" : "errors"}`,
    metrics.cost > 0 && formatCost(metrics.cost),
  ].filter(Boolean);
}

function Label({ children }) {
  return (
    <Typography
      variant="s3"
      color="text.secondary"
      component="h3"
      fontWeight="fontWeightMedium"
      sx={{ display: "block", mb: 0.5, lineHeight: "16px" }}
    >
      {children}
    </Typography>
  );
}

Label.propTypes = { children: PropTypes.node };

const MONO = "ui-monospace, SFMono-Regular, monospace";

// "Customer:" / "Assistant:" at the start of a line, optionally after a
// "[Turn 2]" marker: the marker is quiet, the speaker semibold.
const SPEAKER = /(^|\n)(\[Turn (\d+)\] )?([A-Z][\w .'-]{0,24}:)(?= )/g;

function withSpeakers(text, brokeAt) {
  const parts = [];
  let at = 0;
  for (const match of text.matchAll(SPEAKER)) {
    const start = match.index + match[1].length;
    parts.push(text.slice(at, start));
    const broke = match[3] && Number(match[3]) === brokeAt;
    if (match[2])
      parts.push(
        <Box
          component="span"
          key={`t${start}`}
          data-turn={match[3]}
          title={broke ? "The turn where it broke" : undefined}
          sx={
            broke
              ? { color: "status.danger.fg", typography: "s1", fontWeight: 600 }
              : { color: "text.disabled", typography: "s1" }
          }
        >
          {match[2]}
        </Box>,
      );
    parts.push(
      <Box component="b" key={`s${start}`} sx={{ fontWeight: 600 }}>
        {match[4]}
      </Box>,
    );
    at = start + (match[2] || "").length + match[4].length;
  }
  parts.push(text.slice(at));
  return parts;
}

// A "[Turn 2]" marker at the start of a line.
const TURN_MARK = /(^|\n)\[Turn (\d+)\]/g;

// The turns the content holds: its "[Turn N]" markers or, without any, the
// lines of its most frequent speaker. A speaker can take more than one line
// in a turn, so a whole conversation is never counted short. Null when it
// has neither, so there is nothing to count.
function turnsShown(content) {
  const marked = [...content.matchAll(TURN_MARK)].length;
  if (marked) return marked;
  const lines = new Map();
  for (const match of content.matchAll(SPEAKER)) {
    lines.set(match[4], (lines.get(match[4]) || 0) + 1);
  }
  return lines.size ? Math.max(...lines.values()) : null;
}

// Content with fewer turns than the unit has is an excerpt of it; content
// whose turns can't be counted is not called one.
const isExcerpt = (content, turns) => {
  if (!Number.isFinite(turns)) return false;
  const shown = turnsShown(content);
  return shown !== null && shown < turns;
};

// A long conversation opens with the end of the turn before the one where it
// broke still in view, so it reads as the middle of something.
const TURN_LEAD_PX = 48;

/**
 * The unit's full content with every evidence quote marked. A long
 * conversation scrolls in its own box, opened at the turn where it broke
 * (else the first mark), so the panel keeps its summary in view.
 */
function HighlightedContent({ content, evidence, brokeAt }) {
  const ranges = useMemo(
    () => evidenceRanges(content, evidence),
    [content, evidence],
  );
  const segments = useMemo(
    () => splitByRanges(content, ranges),
    [content, ranges],
  );
  const box = useRef(null);
  useEffect(() => {
    const container = box.current;
    if (!container) return;
    const turn =
      Number.isFinite(brokeAt) &&
      container.querySelector(`[data-turn="${brokeAt}"]`);
    const target = turn || container.querySelector("mark");
    if (!target) return;
    container.scrollTop = turn
      ? Math.max(0, target.offsetTop - TURN_LEAD_PX)
      : Math.max(0, target.offsetTop - container.clientHeight / 3);
  }, [segments, brokeAt]);
  return (
    <Box
      ref={box}
      data-testid="example-conversation"
      sx={{
        position: "relative",
        maxHeight: "min(60vh, 520px)",
        overflowY: "auto",
        p: 1.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.neutral",
        typography: "s1_2",
        lineHeight: 1.7,
        whiteSpace: "pre-wrap",
        overflowWrap: "anywhere",
        "& mark": {
          color: "inherit",
          bgcolor: "action.selected",
          borderRadius: "3px",
          boxShadow: (theme) => `0 0 0 2px ${theme.palette.action.selected}`,
        },
      }}
    >
      {segments.map((segment, index) =>
        segment.mark ? (
          <mark
            key={index}
            data-evidence={segment.index}
            title={evidence?.[segment.index]?.supports || undefined}
          >
            {segment.text}
          </mark>
        ) : (
          <React.Fragment key={index}>
            {withSpeakers(segment.text, brokeAt)}
          </React.Fragment>
        ),
      )}
    </Box>
  );
}

HighlightedContent.propTypes = {
  content: PropTypes.string.isRequired,
  evidence: PropTypes.array,
  brokeAt: PropTypes.number,
};

const IMAGE_ALT = "Image cited as evidence";

/**
 * An image the unit's evidence cites, with what the analysis saw in it: a
 * thumbnail that opens full size. The bytes come from the report's own
 * endpoint, as the agent viewed them.
 */
function CitedImage({ runId, unitId, item }) {
  const [open, setOpen] = useState(false);
  const image = useCitedImage(runId, unitId, item.media);
  const caption = item.observation || "";
  // What the analysis saw in it describes the image, small or enlarged.
  const alt = caption || IMAGE_ALT;
  return (
    <Box component="figure" sx={{ m: 0 }}>
      {image.url ? (
        <ButtonBase
          onClick={() => setOpen(true)}
          aria-label="Enlarge image"
          sx={{
            display: "block",
            maxWidth: "100%",
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            overflow: "hidden",
            bgcolor: "background.neutral",
            cursor: "zoom-in",
          }}
        >
          <Box
            component="img"
            src={image.url}
            alt={alt}
            sx={{
              display: "block",
              maxWidth: "100%",
              maxHeight: 200,
              objectFit: "contain",
            }}
          />
        </ButtonBase>
      ) : image.isError ? (
        <Box
          sx={{
            px: 1.25,
            py: 1,
            border: "1px dashed",
            borderColor: "divider",
            borderRadius: 1,
            typography: "s1",
            color: "text.secondary",
          }}
        >
          This image can&apos;t be shown here. It is in the traces of this
          example.
        </Box>
      ) : (
        <Skeleton
          variant="rounded"
          width={240}
          height={140}
          aria-label="Loading image"
        />
      )}
      {(caption || item.supports) && (
        <Typography
          component="figcaption"
          variant="caption"
          color="text.secondary"
          sx={{ display: "block", mt: 0.5 }}
        >
          {caption && (
            <>
              What the analysis saw:{" "}
              <Box component="span" sx={{ color: "text.primary" }}>
                {caption}
              </Box>
            </>
          )}
          {caption && item.supports && <br />}
          {item.supports && `Supports: ${item.supports}`}
        </Typography>
      )}
      <ClosableDialog
        closeLabel="Close image"
        open={open && Boolean(image.url)}
        onClose={() => setOpen(false)}
        maxWidth={false}
        PaperProps={{ "aria-label": IMAGE_ALT }}
      >
        <Box sx={{ position: "relative", p: 1.5 }}>
          <Box
            component="img"
            src={image.url || undefined}
            alt={alt}
            sx={{
              display: "block",
              maxWidth: "min(90vw, 1568px)",
              maxHeight: "80vh",
              objectFit: "contain",
            }}
          />
          {caption && (
            <Typography
              variant="body2"
              sx={{ mt: 1, maxWidth: 640, typography: "s1_2" }}
            >
              {caption}
            </Typography>
          )}
        </Box>
      </ClosableDialog>
    </Box>
  );
}

CitedImage.propTypes = {
  runId: PropTypes.string,
  unitId: PropTypes.string,
  item: PropTypes.shape({
    media: PropTypes.string.isRequired,
    observation: PropTypes.string,
    supports: PropTypes.string,
  }).isRequired,
};

/**
 * One analysed unit: what the model concluded, its facets and numbers, and
 * the unit's own content with the evidence for those conclusions marked.
 */
export default function ExamplePanel({ open, unitId: openedId, onClose }) {
  const navigate = useNavigate();
  const report = useReport();
  const { inHub } = useInsightsHub();
  // The example stays in the panel while it slides shut, with no id by then.
  const last = useRef(openedId);
  if (openedId) last.current = openedId;
  const unitId = last.current;
  const query = useRunUnit(report.runId, unitId, {
    content: true,
    enabled: open,
  });
  const data = query.data;
  const unit = report.unit;
  const noun = (UNITS[unit] || UNITS.traces).noun;
  const link = unitLink(report.projectId, unit, data, {
    window: report.runWindow,
  });
  // "Top › Sub", or one name when the sub is folded into its top.
  const path = data
    ? categoriesFor(
        [data.category_id, data.sub_category_id],
        report.categoriesById,
      )
    : [];
  const facets = data?.facets || {};
  const evidence = Array.isArray(facets.evidence) ? facets.evidence : [];
  const preview = unitId ? report.previews.get(unitId) : null;
  const title =
    (preview?.title && highlightTitle({ title: preview.title })) ||
    data?.label ||
    (data?.summary ? highlightTitle({ summary: data.summary }) : "") ||
    data?.unit_id;
  const content = typeof data?.content === "string" ? data.content : "";
  // In the hub, content holding fewer turns than the unit has is called an
  // excerpt, not the conversation.
  const excerpt =
    inHub && unit !== "traces" && isExcerpt(content, data?.metrics?.turns);
  // Quotes are marked in the content where they are found and listed when
  // not; an image (v2 media evidence) is always shown on its own.
  const ownQuotes = evidence.filter((item) => item?.quote);
  // In the hub, a unit that kept no evidence of its own shows the quote the
  // report cited it for, marked in its content where it is found.
  const quotes =
    inHub && !ownQuotes.length && preview?.quote
      ? [{ quote: preview.quote }]
      : ownQuotes;
  const images = evidence.filter(
    (item) => item?.kind === "media" && item.media,
  );
  const loose = content ? unplacedEvidence(content, quotes) : quotes;
  const metrics = metricParts(data?.metrics, unit);
  // In the hub, as the design shows a cited example: its number, its ID,
  // why the report picked it and more cited from its category.
  const ref = inHub ? refForUnit(report.refIndex, unitId) : null;
  const heading = ref !== null ? `Example #${ref}` : `Example ${noun}`;
  // "Session ID", "Trace ID", "User ID".
  const idLabel = `${noun.charAt(0).toUpperCase()}${noun.slice(1)} ID`;
  const reason = inHub ? preview?.reason : "";
  const topOf = (id) => {
    const category = report.categoriesById?.get(id);
    if (!category) return id;
    return category.level === 2 ? category.parent_id : category.id;
  };
  const related =
    inHub && data
      ? citedInCategory(report.refIndex, report.previews, {
          unitId,
          categoryIds: [data.category_id, data.sub_category_id],
          topOf,
        })
      : [];

  return (
    <SideDrawer
      size="md"
      overlay
      open={open}
      onClose={onClose}
      PaperProps={{
        sx: { width: EXAMPLE_PANEL_WIDTH },
        "aria-label": heading,
      }}
    >
      <Stack sx={{ height: "100%" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.25,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            variant="s3"
            color="text.secondary"
            fontWeight="fontWeightMedium"
            sx={{ flex: 1 }}
          >
            {heading}
          </Typography>
          <IconButton aria-label="Close example" onClick={onClose} size="small">
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Stack>
        <Box sx={{ flex: 1, overflowY: "auto", px: 2.5, py: 2 }}>
          {query.isLoading ? (
            <Stack spacing={1.5}>
              <Skeleton variant="text" width="70%" height={28} />
              <Skeleton variant="text" width="40%" />
              <Skeleton variant="rounded" height={96} />
              <Skeleton variant="rounded" height={240} />
            </Stack>
          ) : query.isError ? (
            <ErrorState
              message="This example could not be loaded."
              onRetry={() => query.refetch()}
            />
          ) : !data ? (
            <Typography variant="body2" color="text.secondary">
              This example is no longer part of the report&apos;s categories.
            </Typography>
          ) : (
            <Stack spacing={2.25}>
              <Box>
                <Typography
                  variant="m1"
                  component="h2"
                  fontWeight={600}
                  sx={{ wordBreak: "break-word" }}
                >
                  {title}
                </Typography>
                <Typography variant="caption" color="text.secondary">
                  {[formatWhen(data.time), data.user_id]
                    .filter(Boolean)
                    .join(" · ")}
                </Typography>
                {path.length > 0 && (
                  <Stack
                    direction="row"
                    alignItems="center"
                    flexWrap="wrap"
                    useFlexGap
                    sx={{ mt: 1, gap: 0.25 }}
                  >
                    {path.map((category, index) => (
                      <React.Fragment key={category.id}>
                        {index > 0 && (
                          <Iconify
                            icon="solar:alt-arrow-right-linear"
                            width={13}
                            sx={{ color: "text.disabled" }}
                          />
                        )}
                        <Button
                          size="small"
                          color="inherit"
                          onClick={() => {
                            onClose();
                            report.openCategory(category.id);
                          }}
                          startIcon={
                            <Swatch
                              color={report.colorOf(category.id)}
                              size={8}
                            />
                          }
                          sx={{
                            px: 0.75,
                            minWidth: 0,
                          }}
                        >
                          {category.name}
                        </Button>
                      </React.Fragment>
                    ))}
                  </Stack>
                )}
              </Box>

              {inHub && data.unit_id && (
                <Box>
                  <Label>{idLabel}</Label>
                  <Typography
                    variant="s1"
                    component="p"
                    data-testid="example-unit-id"
                    sx={{ fontFamily: MONO, overflowWrap: "anywhere" }}
                  >
                    {data.unit_id}
                  </Typography>
                </Box>
              )}

              {data.summary && (
                <Typography variant="body2" sx={{ typography: "s1_2" }}>
                  {data.summary}
                </Typography>
              )}

              {reason && (
                <Box>
                  <Label>Why it was picked</Label>
                  <Typography variant="body2" sx={{ typography: "s1_2" }}>
                    {reason}
                  </Typography>
                </Box>
              )}

              {data.lens_answer && data.lens_answer !== data.summary && (
                <Box
                  sx={{
                    p: 1.25,
                    borderRadius: 1,
                    bgcolor: "background.neutral",
                  }}
                >
                  <Label>Answer to the report&apos;s question</Label>
                  <Typography variant="body2" sx={{ typography: "m3" }}>
                    {data.lens_answer}
                  </Typography>
                  {/* Only what a finding or a highlight says is checked
                      against the whole text. */}
                  {report.readOnce && (
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      sx={{ display: "block", mt: 0.5 }}
                    >
                      One AI reading, not checked again: read the {noun} before
                      you act on it.
                    </Typography>
                  )}
                </Box>
              )}

              {(facets.topic || Object.keys(facets).length > 0) && (
                <Stack spacing={0.75}>
                  <FacetLabels facets={facets} />
                  <AttributePills attributes={facets.attributes} />
                </Stack>
              )}

              {metrics.length > 0 && (
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ fontVariantNumeric: "tabular-nums" }}
                >
                  {metrics.join(" · ")}
                </Typography>
              )}

              {images.length + loose.length > 0 && (
                <Box>
                  <Label>Evidence</Label>
                  <Stack spacing={0.75}>
                    {images.map((item) => (
                      <CitedImage
                        key={item.media}
                        runId={report.runId}
                        unitId={data.unit_id}
                        item={item}
                      />
                    ))}
                    {loose.map((item, index) => (
                      <Box key={index}>
                        <EvidenceQuote quote={item.quote} dense />
                        {item.supports && (
                          <Typography
                            variant="caption"
                            color="text.secondary"
                            sx={{ display: "block", mt: 0.25, pl: 1.25 }}
                          >
                            Supports: {item.supports}
                          </Typography>
                        )}
                      </Box>
                    ))}
                  </Stack>
                </Box>
              )}

              {content ? (
                <Box>
                  <Stack
                    direction="row"
                    alignItems="baseline"
                    justifyContent="space-between"
                  >
                    <Label>
                      {unit === "traces"
                        ? "Trace"
                        : excerpt
                          ? "Excerpt"
                          : "Conversation"}
                    </Label>
                    {quotes.length > loose.length && (
                      <Typography variant="caption" color="text.secondary">
                        Evidence is highlighted
                      </Typography>
                    )}
                  </Stack>
                  {/* As the analysis read it: code looks unindented here
                      however the agent wrote it. */}
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ display: "block", mb: 0.75 }}
                  >
                    Each message is shown on one line, without its line breaks
                    and indentation.
                  </Typography>
                  <HighlightedContent
                    content={content}
                    evidence={quotes}
                    brokeAt={
                      Number.isFinite(facets.broke_at_turn)
                        ? facets.broke_at_turn
                        : undefined
                    }
                  />
                </Box>
              ) : data.excerpt ? (
                <Box>
                  <Label>{unit === "traces" ? "Input" : "First message"}</Label>
                  <Box
                    sx={{
                      p: 1.5,
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: "8px",
                      bgcolor: "background.neutral",
                      typography: "s1_2",
                      lineHeight: 1.7,
                      whiteSpace: "pre-wrap",
                      overflowWrap: "anywhere",
                    }}
                  >
                    {data.excerpt}
                  </Box>
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ display: "block", mt: 0.75 }}
                  >
                    The full {noun} opens in Observe.
                  </Typography>
                </Box>
              ) : null}

              {/* Last, as the design lists a cited example's other
                  citations after its evidence. */}
              {related.length > 0 && (
                <Box component="nav" aria-label="More from this category">
                  <Label>More from this category</Label>
                  <Stack spacing={0.25}>
                    {related.map((other) => (
                      <ButtonBase
                        key={other.unitId}
                        onClick={() => report.openExample(other.unitId)}
                        sx={{
                          justifyContent: "flex-start",
                          alignItems: "baseline",
                          gap: 1,
                          py: 0.75,
                          px: 0.5,
                          borderRadius: "4px",
                          textAlign: "left",
                          "&:hover": { bgcolor: "action.hover" },
                          "&.Mui-focusVisible": {
                            outline: "2px solid",
                            outlineColor: "border.focus",
                          },
                        }}
                      >
                        <Typography
                          variant="s3"
                          component="span"
                          sx={{
                            flexShrink: 0,
                            minWidth: 24,
                            fontWeight: 600,
                            color: "text.secondary",
                            fontVariantNumeric: "tabular-nums",
                          }}
                        >
                          #{other.n}
                        </Typography>
                        <Typography
                          variant="s1"
                          component="span"
                          sx={{ minWidth: 0, overflowWrap: "anywhere" }}
                        >
                          <CitedLine unitId={other.unitId} />
                        </Typography>
                      </ButtonBase>
                    ))}
                  </Stack>
                </Box>
              )}
            </Stack>
          )}
        </Box>
        {link && (
          <Stack
            direction="row"
            justifyContent="flex-end"
            spacing={1}
            sx={{
              pl: 2.5,
              // Clear of the app's floating assistant buttons.
              pr: 10,
              py: 1.25,
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            {unit !== "users" && data?.user_id && (
              <Button
                color="inherit"
                variant="outlined"
                onClick={() =>
                  navigate(
                    userPageLink(data.user_id, {
                      window: report.runWindow,
                      time: data.time,
                    }),
                  )
                }
              >
                Open user
              </Button>
            )}
            <Button
              variant="contained"
              color="primary"
              endIcon={
                <Iconify icon="solar:arrow-right-up-linear" width={14} />
              }
              onClick={() => navigate(link.href)}
            >
              {link.label}
            </Button>
          </Stack>
        )}
      </Stack>
    </SideDrawer>
  );
}

ExamplePanel.propTypes = {
  open: PropTypes.bool.isRequired,
  unitId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
};
