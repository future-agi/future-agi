import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import SvgColor from "src/components/svg-color";
import { useOrganization } from "src/contexts/OrganizationContext";

import {
  GATEWAY_ADMIN_LEVEL,
  GATEWAY_ADMIN_NOTICE,
  gatewayAdminRequest,
} from "../constants/gatewayAdmin";
import { gatewayAdminRefusal } from "../hooks/useGatewayAdmin";

const COPIED_MS = 2500;

const VISUALLY_HIDDEN_SX = {
  position: "absolute",
  width: "1px",
  height: "1px",
  overflow: "hidden",
  clip: "rect(0 0 0 0)",
  whiteSpace: "nowrap",
};

// A Member's one real step: a ready-to-send request that names this page
// (the frame sets its title as the document title) and links to it, copied
// to paste into whatever the team already uses. When the clipboard is
// unavailable or refuses, the request shows on the page, selected, to copy
// by hand. The address keeps the query, which holds the page's tab, and
// drops the hash.
function CopyRequestButton() {
  const [copied, setCopied] = useState(false);
  const [manualText, setManualText] = useState(null);
  const timer = useRef(null);
  const textRef = useRef(null);
  useEffect(() => () => clearTimeout(timer.current), []);
  useEffect(() => {
    if (manualText && textRef.current) {
      textRef.current.focus();
      textRef.current.select();
    }
  }, [manualText]);

  const copy = async () => {
    const { origin, pathname, search } = window.location;
    const text = gatewayAdminRequest(
      document.title,
      `${origin}${pathname}${search}`,
    );
    try {
      if (!navigator.clipboard?.writeText) throw new Error("no clipboard");
      await navigator.clipboard.writeText(text);
      setManualText(null);
      setCopied(true);
      clearTimeout(timer.current);
      timer.current = setTimeout(() => setCopied(false), COPIED_MS);
    } catch {
      setCopied(false);
      setManualText(text);
    }
  };

  return (
    <>
      <Button
        variant="outlined"
        color="primary"
        size="small"
        onClick={copy}
        sx={{ alignSelf: "flex-start" }}
      >
        {copied ? "Request copied" : "Copy request for an Owner or Admin"}
      </Button>
      <Box component="span" role="status" sx={VISUALLY_HIDDEN_SX}>
        {copied
          ? "Request copied. Paste it to an Owner or Admin of this organization."
          : ""}
      </Box>
      {manualText && (
        <Box
          component="textarea"
          ref={textRef}
          readOnly
          rows={3}
          value={manualText}
          aria-label="Request for an Owner or Admin (copy it by hand)"
          data-testid="gateway-admin-request-text"
          sx={{
            width: "100%",
            maxWidth: 560,
            resize: "vertical",
            p: 1,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            bgcolor: "background.paper",
            color: "text.primary",
            typography: "s2",
            fontFamily: "inherit",
          }}
        />
      )}
    </>
  );
}

// The reason a Member or a Viewer cannot change a gateway config page, as a
// visible line under its title, with a request to copy for an Owner or
// Admin. The disabled controls keep their "Owner or Admin only" tooltip, but
// a tooltip shows only on hover, never on a touch screen or at a glance.
// Before the role has loaded the line stays hidden, so it never flashes for
// an Owner or Admin. An info glyph from the app's own assets: Iconify
// fetches at runtime and draws nothing offline.
//
// Given the `error` of a refused write (403 GATEWAY_ADMIN_ONLY), it shows the
// server's cause and next step instead, whatever role the page had loaded:
// the role may have changed under the page. Plain text, never markup. The
// request to copy stays, since asking an Owner or Admin is still the step.
//
// `text` replaces the sentence on a page where a Member changes some things.
export default function GatewayAdminNotice({
  error = null,
  text = GATEWAY_ADMIN_NOTICE,
}) {
  const { orgLevel } = useOrganization();
  const refusal = gatewayAdminRefusal(error);
  if (
    !refusal &&
    (!Number.isFinite(orgLevel) || orgLevel >= GATEWAY_ADMIN_LEVEL)
  ) {
    return null;
  }
  return (
    <Box
      data-testid="gateway-admin-notice"
      data-refusal-code={refusal?.code}
      sx={{ display: "flex", alignItems: "flex-start", gap: 0.75 }}
    >
      <SvgColor
        src="/assets/icons/ic_info.svg"
        aria-hidden
        sx={{
          width: 14,
          height: 14,
          flexShrink: 0,
          mt: "2px",
          color: "text.secondary",
        }}
      />
      <Box
        sx={{
          minWidth: 0,
          flex: 1,
          display: "flex",
          flexDirection: "column",
          alignItems: "flex-start",
          gap: 0.5,
        }}
      >
        <Typography component="p" typography="s2" color="text.secondary">
          {refusal ? refusal.text : text}
        </Typography>
        <CopyRequestButton />
      </Box>
    </Box>
  );
}

GatewayAdminNotice.propTypes = {
  error: PropTypes.object,
  text: PropTypes.string,
};
