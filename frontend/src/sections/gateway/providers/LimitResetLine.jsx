import React from "react";
import PropTypes from "prop-types";
import Link from "@mui/material/Link";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

import { limitResetFacts } from "./limitReset";

/** An account's limit resets in one line; nothing when it has none to tell. */
export default function LimitResetLine({ account, testId }) {
  const facts = limitResetFacts(account.quota?.limit_reset);
  if (!facts) return null;
  return (
    <Tooltip title={facts.reason || ""}>
      <Typography
        variant="s3"
        color="text.secondary"
        data-testid={testId}
        sx={{ display: "block", mt: 0.5, fontVariantNumeric: "tabular-nums" }}
      >
        {facts.href ? (
          <Link href={facts.href} target="_blank" rel="noopener noreferrer">
            {facts.text}
          </Link>
        ) : (
          facts.text
        )}
      </Typography>
    </Tooltip>
  );
}

LimitResetLine.propTypes = {
  account: PropTypes.object.isRequired,
  testId: PropTypes.string,
};
