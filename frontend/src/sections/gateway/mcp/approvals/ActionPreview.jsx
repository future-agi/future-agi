import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import {
  buildActionPreview,
  escapeHidden,
  graphqlArgument,
  literalStyle,
} from "./actionPreview";
import { GATEWAY_MONO } from "../../utils/fonts";

export default function ActionPreview({ approvalId, tool, fields }) {
  const { headline, notice, lines } = useMemo(
    // An identical tool and arguments can belong to a different request.
    () => buildActionPreview(tool, fields),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [approvalId, tool, fields],
  );
  return (
    <Box component="section" aria-label="Action preview">
      <Typography typography="s1" sx={{ fontWeight: 600, ...literalStyle }}>
        {headline}
      </Typography>
      {notice && (
        <Typography typography="s2" color="text.secondary">
          {notice}
        </Typography>
      )}
      {fields.some((field) => field.non_ascii === true) && (
        <Typography typography="caption" color="warning.main">
          Check the exact arguments for non-ASCII characters.
        </Typography>
      )}
      {lines.length > 0 && (
        <Box component="dl" sx={{ display: "grid", gap: 0.75, m: 0, mt: 1 }}>
          {lines.map(({ label, values, code }, index) => (
            // The server supplies ordered leaves, not row IDs.
            // eslint-disable-next-line react/no-array-index-key
            <Box key={`${label}-${index}`}>
              <Typography
                component="dt"
                typography="s2"
                color="text.secondary"
                sx={{ ...literalStyle, fontWeight: 600 }}
              >
                {label}
              </Typography>
              <Typography
                component="dd"
                typography="s2"
                sx={{
                  m: 0,
                  ...literalStyle,
                  ...(code && { fontFamily: GATEWAY_MONO }),
                }}
              >
                {values.map((value, valueIndex) => (
                  // eslint-disable-next-line react/no-array-index-key
                  <Box
                    component="span"
                    key={valueIndex}
                    sx={{ display: "block" }}
                  >
                    {value}
                  </Box>
                ))}
              </Typography>
            </Box>
          ))}
        </Box>
      )}
    </Box>
  );
}

ActionPreview.propTypes = {
  approvalId: PropTypes.string.isRequired,
  tool: PropTypes.string.isRequired,
  fields: PropTypes.arrayOf(PropTypes.object).isRequired,
};

// The arguments the approval binds, every leaf whole: its JSON path and its
// value as the server's JSON literal, with characters that print nothing,
// move text or combine with the one before already written as escapes by the
// server (any still raw are escaped here). Never cut short: values wrap.
const TITLE = "Review the arguments before sending";
const SENT = "These are the arguments that will be sent.";
// The Deny dialog claims only the binding; nothing is about to be sent.
const BOUND = "The arguments this request is bound to.";
// Each path and value shows its code points in the order they are sent: no
// right-to-left letter can reorder digits or punctuation around it, and every
// space keeps its width at a wrap. Monospace, wrapping, never clipped.
const LITERAL_STYLE = {
  direction: "ltr",
  unicodeBidi: "bidi-override",
  whiteSpace: "break-spaces",
};

export function ExactApprovalArguments({ tool, fields, pending, willSend }) {
  return (
    <Box component="details" sx={{ mt: 1 }}>
      <Typography
        component="summary"
        typography="s2"
        sx={{ cursor: "pointer", fontWeight: 600 }}
      >
        Exact arguments
      </Typography>
      <Box sx={{ mt: 1 }}>
        <Typography typography="s2" sx={{ fontWeight: 600 }}>
          {pending ? TITLE : "Arguments"}
        </Typography>
        {pending && (
          <Typography typography="s2" color="text.secondary" sx={{ mb: 0.5 }}>
            {willSend ? SENT : BOUND}
          </Typography>
        )}
        {fields.length === 0 && (
          <Typography typography="s2" sx={{ fontFamily: GATEWAY_MONO }}>
            {"{}"}
          </Typography>
        )}
        {fields.map((field, index) => {
          const document = graphqlArgument(tool, field);
          return (
            <Box
              // eslint-disable-next-line react/no-array-index-key
              key={`${field.name}-${index}`}
              data-testid="approval-argument"
              sx={{ mt: 0.5 }}
            >
              <Typography
                data-testid="approval-argument-name"
                component="div"
                typography="s2"
                color="text.secondary"
                dir="ltr"
                style={LITERAL_STYLE}
                sx={{ fontFamily: GATEWAY_MONO, wordBreak: "break-all" }}
              >
                {escapeHidden(field.name)}
              </Typography>
              <Typography
                data-testid="approval-argument-value"
                component="div"
                typography="s2"
                dir="ltr"
                style={LITERAL_STYLE}
                sx={{ fontFamily: GATEWAY_MONO, wordBreak: "break-all" }}
              >
                {escapeHidden(field.value)}
              </Typography>
              {document !== undefined && (
                <Typography
                  data-testid="approval-argument-readable"
                  component="div"
                  typography="s2"
                  dir="ltr"
                  style={LITERAL_STYLE}
                  sx={{
                    fontFamily: GATEWAY_MONO,
                    wordBreak: "break-all",
                    mt: 0.5,
                  }}
                >
                  {escapeHidden(document, true)}
                </Typography>
              )}
              {field.non_ascii === true && (
                <Typography typography="caption" color="warning.main">
                  Contains non-ASCII characters
                </Typography>
              )}
            </Box>
          );
        })}
      </Box>
    </Box>
  );
}

ExactApprovalArguments.propTypes = {
  tool: PropTypes.string.isRequired,
  fields: PropTypes.arrayOf(PropTypes.object).isRequired,
  pending: PropTypes.bool,
  willSend: PropTypes.bool,
};
