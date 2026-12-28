import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, Button, Chip, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { causeTip, foundNoMove } from "../../why/whyEntry";
import { panel, titleStyle } from "../TopicAttention";

// "Why it happens": the topic's reported cause in plain words, the quotes
// it was read from (a tinted block with a citation chip for each, opening
// that conversation) and the fix it suggests. When an explanation of the
// move is saved, the row leads with the explainer's verdict and "See why"
// instead of the cause's own words, so only one cause shows.

const MAX_QUOTES = 2;

// "Likely cause: Prompt v2.4", not "… · Likely": the label already says
// how sure, so the confidence word that repeats it is left off here (the
// hero's tooltip keeps it).
const verdictLine = (line) =>
  String(line || "").replace(/^(Likely cause: .+) · Likely$/, "$1");

export default function WhyItHappens({
  rootCause,
  why,
  whyHref,
  whyState,
  onOpenExample,
}) {
  // A run that found no move names no cause: the topic's own cause leads.
  const verdict =
    whyHref && !foundNoMove(why) ? verdictLine(causeTip(why)) : "";
  const text = String(rootCause?.text || "").trim();
  const lead = verdict || text;
  const evidence = Array.isArray(rootCause?.evidence) ? rootCause.evidence : [];
  const quoted = evidence.filter((item) => String(item?.quote || "").trim());
  const quotes = quoted.slice(0, MAX_QUOTES);
  const fix = String(rootCause?.fix || "").trim();
  if (!lead && !quotes.length && !fix) return null;
  return (
    <Stack
      gap={1.25}
      sx={{ ...panel, p: 2 }}
      component="section"
      aria-label="Why it happens"
    >
      <Stack direction="row" alignItems="center" gap={1}>
        <Typography component="h3" sx={titleStyle}>
          Why it happens
        </Typography>
        <Box sx={{ flex: 1 }} />
        {verdict && (
          <Button
            component={RouterLink}
            to={whyHref}
            state={whyState}
            size="small"
            variant="text"
            endIcon={<Iconify icon="solar:arrow-right-linear" width={13} />}
          >
            See why
          </Button>
        )}
      </Stack>
      {lead && (
        <Typography variant="s1" data-testid="why-lead">
          {lead}
        </Typography>
      )}
      {quotes.map((item, i) => (
        <Stack
          key={`${item.unit_id || "q"}-${i}`}
          direction="row"
          alignItems="flex-start"
          gap={1}
          data-testid="why-quote"
          sx={{
            p: 1.25,
            borderRadius: "4px",
            borderLeft: "2px solid",
            borderColor: "primary.main",
            bgcolor: "action.hover",
          }}
        >
          <Typography
            variant="s1"
            sx={{ flex: 1, minWidth: 0, overflowWrap: "anywhere" }}
          >
            “{String(item.quote).trim()}”
          </Typography>
          {item.unit_id && onOpenExample ? (
            <Tooltip title="Open this conversation" arrow>
              <Chip
                size="small"
                variant="outlined"
                label={`#${i + 1}`}
                onClick={() => onOpenExample(item.unit_id)}
                clickable
                aria-label={`Open the conversation quoted as #${i + 1}`}
              />
            </Tooltip>
          ) : (
            <Chip size="small" variant="outlined" label={`#${i + 1}`} />
          )}
        </Stack>
      ))}
      {fix && (
        <Stack direction="row" alignItems="flex-start" gap={0.75}>
          <Iconify
            icon="solar:routing-2-linear"
            width={13}
            aria-hidden="true"
            sx={{ mt: 0.25, color: "text.secondary", flexShrink: 0 }}
          />
          <Typography variant="s1">
            <Box component="span" sx={{ fontWeight: 500 }}>
              Suggested fix:
            </Box>{" "}
            {fix}
          </Typography>
        </Stack>
      )}
    </Stack>
  );
}
WhyItHappens.propTypes = {
  // {text, evidence: [{quote, unit_id}], fix}
  rootCause: PropTypes.object,
  // The lookup ref of a saved explanation: {cause, confidence, ...}.
  why: PropTypes.object,
  whyHref: PropTypes.string,
  whyState: PropTypes.object,
  // Opens a quoted conversation by its unit id.
  onOpenExample: PropTypes.func,
};
