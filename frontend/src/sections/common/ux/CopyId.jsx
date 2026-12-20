import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, ListItemIcon, Menu, MenuItem, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { copyText, useCopiedFlash } from "./CopyButton";
import { notify } from "./toast";

/** `ID 00000012`: the last `short` characters of an id (dashes dropped). */
export const shortId = (id, short = 8) => {
  const s = String(id ?? "").replace(/-/g, "");
  return s.length > short ? s.slice(-short) : s;
};

/**
 * CopyId — an id chip: `ID 00000012` in mono `s3`. Click copies the FULL
 * id (in-place check); Shift+click copies `apiPath` when given; right-click
 * opens `Copy id · Copy API path · Copy as API call · Copy link` (each API
 * item only when its prop is given).
 *
 * Props (frozen):
 * @param {string} props.id
 * @param {number} [props.short=8]
 * @param {string} [props.apiPath]  e.g. `GET /model-hub/rows/<id>`
 * @param {string} [props.apiCall]  a command that sends that request
 * @param {string} [props.link]  a deep link for `Copy link`
 * @param {string} [props.label="ID"]  the prefix word
 * @param {boolean} [props.showValue=true]  false: the chip reads `Copy ID`
 *   and the id itself is only in its tooltip and what it copies
 * @param {object} [props.sx]
 */
export default function CopyId({
  id,
  short = 8,
  apiPath,
  apiCall,
  link,
  label = "ID",
  showValue = true,
  sx,
}) {
  const [copied, flash] = useCopiedFlash();
  const [menu, setMenu] = useState(null);
  if (!id) return null;
  const doCopy = async (text, what) => {
    const ok = await copyText(text);
    if (ok) flash();
    else
      notify("Couldn't copy. Your browser blocked the clipboard.", {
        variant: "error",
        key: "copy-failed",
      });
    return ok && what;
  };
  const tip = copied
    ? "Copied"
    : `Copy ${label === "ID" ? "id" : label.toLowerCase()} ${id}${apiPath ? " · Shift+click: API path" : ""}`;
  return (
    <>
      <CustomTooltip show size="small" placement="top" title={tip}>
        <Box
          component="button"
          type="button"
          aria-label={`Copy ${label} ${id}`}
          data-copy-id={id}
          onClick={(e) => {
            e.stopPropagation();
            if (e.shiftKey && apiPath) doCopy(apiPath, "api");
            else doCopy(id, "id");
          }}
          onContextMenu={(e) => {
            e.preventDefault();
            e.stopPropagation();
            setMenu({ x: e.clientX, y: e.clientY });
          }}
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            px: 0.75,
            height: 22,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 0.75,
            bgcolor: "background.neutral",
            color: "text.secondary",
            cursor: "pointer",
            font: "inherit",
            whiteSpace: "nowrap",
            "&:hover": { color: "text.primary", borderColor: "text.disabled" },
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "primary.main",
            },
            ...sx,
          }}
        >
          <Typography
            component="span"
            typography="s3"
            // The id reads in mono; a `Copy ID` label reads like the text
            // around it.
            sx={
              showValue
                ? {
                    fontFamily: "monospace",
                    fontVariantNumeric: "tabular-nums",
                  }
                : undefined
            }
          >
            {showValue ? `${label} ${shortId(id, short)}` : `Copy ${label}`}
          </Typography>
          <Iconify
            icon={copied ? "solar:check-linear" : "solar:copy-linear"}
            width={12}
            sx={{ color: copied ? "status.success.fg" : "inherit" }}
          />
        </Box>
      </CustomTooltip>
      <Menu
        open={Boolean(menu)}
        onClose={() => setMenu(null)}
        anchorReference="anchorPosition"
        anchorPosition={menu ? { top: menu.y, left: menu.x } : undefined}
      >
        <MenuItem
          onClick={() => {
            setMenu(null);
            doCopy(id, "id");
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:hashtag-linear" width={18} />
          </ListItemIcon>
          Copy id
        </MenuItem>
        {apiPath && (
          <MenuItem
            onClick={() => {
              setMenu(null);
              doCopy(apiPath, "api");
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:programming-linear" width={18} />
            </ListItemIcon>
            Copy API path
          </MenuItem>
        )}
        {apiCall && (
          <MenuItem
            onClick={() => {
              setMenu(null);
              doCopy(apiCall, "call");
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:code-square-linear" width={18} />
            </ListItemIcon>
            Copy as API call
          </MenuItem>
        )}
        <MenuItem
          onClick={() => {
            setMenu(null);
            doCopy(link ?? window.location.href, "link");
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:link-linear" width={18} />
          </ListItemIcon>
          Copy link
        </MenuItem>
      </Menu>
    </>
  );
}

CopyId.propTypes = {
  id: PropTypes.string,
  short: PropTypes.number,
  apiPath: PropTypes.string,
  apiCall: PropTypes.string,
  link: PropTypes.string,
  label: PropTypes.string,
  showValue: PropTypes.bool,
  sx: PropTypes.object,
};
