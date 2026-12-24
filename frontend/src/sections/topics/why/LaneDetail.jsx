import React, { useId } from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { shareText } from "./markedDetail";

// What a gateway or knowledge-base change was, as its marker named it
// (laneDetail): the gateway's rule in a code box with the share of runs it
// routes, or the knowledge-base document with how often replies found it
// before and after. Shown in the change's cause row, its ruled-out row and
// its chip's popover. Nothing shows without a detail.

const heading = { fontWeight: 500, mb: 0.75 };

function Figure({ children }) {
  return (
    <Typography
      variant="s1"
      component="span"
      sx={{
        fontWeight: 600,
        color: "text.primary",
        fontVariantNumeric: "tabular-nums",
      }}
    >
      {children}
    </Typography>
  );
}

Figure.propTypes = { children: PropTypes.node };

function GatewayRule({ rule, share, noun }) {
  const headingId = useId();
  return (
    <Box
      role="group"
      aria-labelledby={headingId}
      data-testid="why-gateway-rule"
    >
      <Typography id={headingId} variant="s1" component="p" sx={heading}>
        Gateway rule
      </Typography>
      {rule && (
        <Box
          data-testid="why-gateway-rule-text"
          sx={{
            px: 1.5,
            py: 0.75,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
          }}
        >
          <Typography
            variant="code_sm"
            component="span"
            sx={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}
          >
            {rule}
          </Typography>
        </Box>
      )}
      {share !== null && (
        <Typography
          variant="s1"
          component="p"
          data-testid="why-gateway-routes"
          sx={{ color: "text.secondary", mt: rule ? 1 : 0 }}
        >
          Routes <Figure>{shareText(share)}</Figure> of {noun}
        </Typography>
      )}
    </Box>
  );
}

GatewayRule.propTypes = {
  rule: PropTypes.string,
  share: PropTypes.number,
  noun: PropTypes.string.isRequired,
};

function KnowledgeBaseDoc({ doc, before, after }) {
  const headingId = useId();
  const found = before !== null || after !== null;
  return (
    <Box role="group" aria-labelledby={headingId} data-testid="why-kb-detail">
      <Typography
        id={headingId}
        variant="s1"
        component="p"
        sx={{ ...heading, overflowWrap: "anywhere" }}
      >
        Knowledge base: {doc || "document"}
      </Typography>
      {found && (
        <Stack
          direction="row"
          flexWrap="wrap"
          columnGap={2}
          data-testid="why-kb-found"
          sx={{ color: "text.secondary" }}
        >
          <Typography variant="s1" component="span">
            Found in replies before <Figure>{shareText(before)}</Figure>
          </Typography>
          <Typography variant="s1" component="span">
            after <Figure>{shareText(after)}</Figure>
          </Typography>
        </Stack>
      )}
    </Box>
  );
}

KnowledgeBaseDoc.propTypes = {
  doc: PropTypes.string,
  before: PropTypes.number,
  after: PropTypes.number,
};

export default function LaneDetail({ detail, noun = "traces" }) {
  if (detail?.kind === "gateway") {
    return <GatewayRule rule={detail.rule} share={detail.share} noun={noun} />;
  }
  if (detail?.kind === "kb") {
    return (
      <KnowledgeBaseDoc
        doc={detail.doc}
        before={detail.before}
        after={detail.after}
      />
    );
  }
  return null;
}

LaneDetail.propTypes = {
  /** laneDetail(event): a gateway's rule or a knowledge-base document. */
  detail: PropTypes.shape({
    kind: PropTypes.oneOf(["gateway", "kb"]).isRequired,
    rule: PropTypes.string,
    share: PropTypes.number,
    doc: PropTypes.string,
    before: PropTypes.number,
    after: PropTypes.number,
  }),
  /** What the share counts: "traces", or a topic's "sessions". */
  noun: PropTypes.string,
};
