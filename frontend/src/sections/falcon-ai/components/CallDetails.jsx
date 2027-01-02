import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import Iconify from "src/components/iconify";
import CopyButton from "src/sections/common/ux/CopyButton";

const SHOWN_AT_ONCE = 600;

/**
 * The exact arguments of one call in Falcon's question, folded. With
 * `openAtOnce` (it goes out to others, or the name was not found) they show
 * without a click; of a long text the start, and how much more there is.
 */
export default function CallDetails({ text, details, openAtOnce = false }) {
  const id = useId();
  const isLong = details.length > SHOWN_AT_ONCE;
  const [open, setOpen] = useState(openAtOnce && !isLong);
  const showsStart = !open && openAtOnce && isLong;
  // Never half of an emoji at the end.
  const start = details.slice(0, SHOWN_AT_ONCE).replace(/[\uD800-\uDBFF]$/, "");

  return (
    <>
      <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
        <Button
          size="small"
          color="inherit"
          aria-expanded={open}
          aria-controls={open ? id : undefined}
          aria-label={`Details: ${text}`}
          onClick={() => setOpen((was) => !was)}
          startIcon={
            <Iconify
              icon={
                open
                  ? "solar:alt-arrow-down-linear"
                  : "solar:alt-arrow-right-linear"
              }
              width={13}
            />
          }
          sx={{
            ml: -1,
            px: 1,
            color: "text.secondary",
            "&:hover": { color: "text.primary" },
          }}
        >
          Details
        </Button>
        {(open || showsStart) && (
          <CopyButton value={details} tooltip="Copy details" iconSize={13} />
        )}
      </Box>

      {(open || showsStart) && (
        <Box
          id={id}
          component="pre"
          // Focusable, so that the arrow keys can scroll it.
          tabIndex={0}
          role="region"
          aria-label={`Details: ${text}`}
          sx={{
            typography: "s3",
            fontFamily: "'SF Mono', 'Fira Code', Menlo, Consolas, monospace",
            whiteSpace: "pre-wrap",
            overflowWrap: "anywhere",
            overflow: "auto",
            maxHeight: 320,
            m: 0,
            mb: 0.75,
            p: 1,
            border: 1,
            borderColor: "divider",
            borderRadius: "6px",
            bgcolor: "background.paper",
            color: "text.secondary",
          }}
        >
          {open ? details : `${start}…`}
        </Box>
      )}

      {showsStart && (
        <Typography typography="s3" color="text.secondary">
          {(details.length - start.length).toLocaleString("en-US")} more
          characters in Details
        </Typography>
      )}
    </>
  );
}

CallDetails.propTypes = {
  text: PropTypes.string.isRequired,
  details: PropTypes.string.isRequired,
  openAtOnce: PropTypes.bool,
};
