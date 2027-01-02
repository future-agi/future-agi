import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Collapse from "@mui/material/Collapse";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import Iconify from "src/components/iconify";

// A feature that is switched off on this deployment, in one shape wherever it
// shows: a page header with the feature's name and one sentence on what it
// does, then a card that says it is off, says once who can turn it on, and
// offers one real step (the setup guide, and a link to send to an admin).
// The operator's details (environment variables, config keys, restart) sit in
// a collapsed "For admins" section, mounted only when opened, so the page
// reads for the person who landed here.

const COPIED_MS = 2500;

function CopyLinkButton() {
  const [copied, setCopied] = useState(false);
  const timer = useRef(null);
  useEffect(() => () => clearTimeout(timer.current), []);
  const copy = async () => {
    try {
      // Origin and path only: a query or hash can hold state the admin
      // does not need.
      await navigator.clipboard.writeText(
        `${window.location.origin}${window.location.pathname}`,
      );
      setCopied(true);
      clearTimeout(timer.current);
      timer.current = setTimeout(() => setCopied(false), COPIED_MS);
    } catch {
      setCopied(false);
    }
  };
  // The button says Link copied in place, then goes back to its label. The
  // status line is for screen readers only.
  return (
    <>
      <Button
        variant="outlined"
        color="inherit"
        size="small"
        onClick={copy}
        startIcon={
          <Iconify
            icon={copied ? "solar:check-linear" : "solar:link-linear"}
            width={13}
          />
        }
        sx={{ minWidth: 200 }}
        data-testid="feature-off-copy-link"
      >
        {copied ? "Link copied" : "Copy link for your admin"}
      </Button>
      <Box
        component="span"
        role="status"
        sx={{
          position: "absolute",
          width: "1px",
          height: "1px",
          overflow: "hidden",
          clip: "rect(0 0 0 0)",
          whiteSpace: "nowrap",
        }}
      >
        {copied ? "Link to this page copied to the clipboard" : ""}
      </Box>
    </>
  );
}

function AdminDetails({ children }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  return (
    <Box
      sx={{
        mt: 2,
        pt: 1.5,
        borderTop: "1px solid",
        borderColor: "divider",
      }}
    >
      <Button
        size="small"
        color="inherit"
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
        aria-controls={open ? id : undefined}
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
        sx={{ color: "text.secondary", px: 0.5 }}
        data-testid="feature-off-admin-toggle"
      >
        For admins
      </Button>
      <Collapse in={open} unmountOnExit>
        <Box
          id={id}
          data-testid="feature-off-admin-details"
          sx={{
            pt: 1,
            px: 0.5,
            typography: "s1",
            color: "text.secondary",
            overflowWrap: "anywhere",
            "& p": { m: 0 },
            "& p + p": { mt: 1 },
            "& code": {
              fontFamily: "monospace",
              fontSize: "0.92em",
              color: "text.primary",
              bgcolor: "action.hover",
              borderRadius: 0.5,
              px: 0.5,
            },
          }}
        >
          {children}
        </Box>
      </Collapse>
    </Box>
  );
}

AdminDetails.propTypes = { children: PropTypes.node };

export default function FeatureOffState({
  title,
  summary,
  status,
  adminLine,
  docsHref,
  docsLabel = "Read setup guide",
  copyLink = true,
  adminDetails,
  showHeader = true,
  testId = "feature-off-state",
}) {
  const statusId = useId();
  return (
    <Box
      data-testid={testId}
      sx={{
        flex: 1,
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        gap: 2,
        ...(showHeader ? { p: 2 } : {}),
      }}
    >
      {showHeader && (
        <Box sx={{ minWidth: 0 }}>
          <Typography
            component="h1"
            typography="m2"
            fontWeight="fontWeightSemiBold"
            color="text.primary"
            sx={{ overflowWrap: "anywhere" }}
          >
            {title}
          </Typography>
          {summary && (
            <Typography typography="s1" color="text.secondary" component="p">
              {summary}
            </Typography>
          )}
        </Box>
      )}
      <Box
        component="section"
        aria-labelledby={statusId}
        sx={{
          width: "100%",
          maxWidth: 640,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          bgcolor: "background.paper",
          p: { xs: 2, sm: 3 },
        }}
      >
        <Stack direction="row" spacing={1.5} alignItems="flex-start">
          <Box
            aria-hidden
            sx={{
              width: 36,
              height: 36,
              flexShrink: 0,
              borderRadius: 1,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              color: "text.secondary",
              bgcolor: "action.hover",
            }}
          >
            <Iconify icon="solar:plug-circle-linear" width={18} />
          </Box>
          <Box sx={{ minWidth: 0, flex: 1 }}>
            <Typography
              id={statusId}
              component="h2"
              typography="m3"
              fontWeight="fontWeightMedium"
              color="text.primary"
              sx={{ textWrap: "balance" }}
            >
              {status}
            </Typography>
            {adminLine && (
              <Typography
                typography="s1"
                color="text.secondary"
                component="p"
                sx={{ mt: 0.5 }}
              >
                {adminLine}
              </Typography>
            )}
            <Stack
              direction={{ xs: "column", sm: "row" }}
              spacing={1}
              alignItems={{ xs: "stretch", sm: "center" }}
              sx={{ mt: 2 }}
            >
              {docsHref && (
                <Button
                  variant="contained"
                  color="primary"
                  size="small"
                  href={docsHref}
                  target="_blank"
                  rel="noopener noreferrer"
                  endIcon={
                    <Iconify icon="solar:arrow-right-up-linear" width={13} />
                  }
                  data-testid="feature-off-docs"
                >
                  {docsLabel}
                </Button>
              )}
              {copyLink && <CopyLinkButton />}
            </Stack>
          </Box>
        </Stack>
        {adminDetails && <AdminDetails>{adminDetails}</AdminDetails>}
      </Box>
    </Box>
  );
}

FeatureOffState.propTypes = {
  /** The feature's name, the page header. */
  title: PropTypes.node.isRequired,
  /** One sentence on what the feature does, under the header. */
  summary: PropTypes.node,
  /** The card's heading: the feature is off here. */
  status: PropTypes.node.isRequired,
  /** Who can turn it on, said once. */
  adminLine: PropTypes.node,
  /** The setup guide. */
  docsHref: PropTypes.string,
  docsLabel: PropTypes.string,
  /** False for a reader who has no admin to send the link to. */
  copyLink: PropTypes.bool,
  /** Operator details, inside the collapsed "For admins" section. */
  adminDetails: PropTypes.node,
  /** False when the page's own frame draws the header. */
  showHeader: PropTypes.bool,
  testId: PropTypes.string,
};
