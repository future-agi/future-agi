import React, { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Fade from "@mui/material/Fade";
import IconButton from "@mui/material/IconButton";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import useMediaQuery from "@mui/material/useMediaQuery";

import useSearchHighlight from "src/components/traceDetail/useSearchHighlight";
import { countLabel } from "src/sections/common/Find/findModel";

import { GatewayFilterBar } from "../components/frame";
import { maskSecrets } from "./maskSecrets";
import { CopyButton, SettingsPanel } from "./ui";
import { GATEWAY_MONO } from "../utils/fonts";
import { GatewayIcon } from "../shell/gateway-icons";

// Sections the console does not offer on this gateway. The view leaves one
// out while it holds nothing ({}, [], null); one that holds something is
// shown as stored. The config itself is never changed.
const UNOFFERED_SECTIONS = ["mcp", "a2a", "tool_policy"];

const isEmptySection = (value) =>
  value == null ||
  (Array.isArray(value) && value.length === 0) ||
  (typeof value === "object" &&
    !Array.isArray(value) &&
    Object.keys(value).length === 0);

function shownConfig(config) {
  const shown = { ...(config || {}) };
  UNOFFERED_SECTIONS.forEach((key) => {
    if (key in shown && isEmptySection(shown[key])) delete shown[key];
  });
  return shown;
}

// The organization's gateway config as the gateway receives it, read-only,
// less the empty sections it does not offer (shownConfig). The config read
// masks stored org-config secrets; maskSecrets masks any other
// credential-shaped value too, so no secret is ever painted. Reading is open
// to every member, as the read endpoint is.
export default function FullConfigTab({ config }) {
  const [search, setSearch] = useState("");
  const reducedMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const json = useMemo(
    () => JSON.stringify(maskSecrets(shownConfig(config)), null, 2),
    [config],
  );
  const configRef = useRef(null);
  const { matchCount, activeIndex, next, prev } = useSearchHighlight(
    configRef,
    search,
  );
  const count = countLabel(activeIndex, matchCount, search);

  const stepOnEnter = (event) => {
    if (event.key !== "Enter" || event.target.tagName !== "INPUT") return;
    event.preventDefault();
    if (event.shiftKey) prev();
    else next();
  };

  return (
    <SettingsPanel
      title="Full config"
      description="What this organization's gateway config holds, read-only. Stored secret slots, credential-named fields, header values and recognized URL credential fields are masked. Other text can contain credentials."
      actions={<CopyButton text={json} label="Copy config" />}
    >
      <Box onKeyDown={stepOnEnter}>
        <GatewayFilterBar
          search={search}
          onSearchChange={setSearch}
          searchPlaceholder="Search the config"
          actions={
            <Fade in={Boolean(count)} timeout={reducedMotion ? 0 : undefined}>
              <Stack direction="row" alignItems="center" gap={0.5}>
                <Typography
                  typography="s2"
                  color="text.secondary"
                  aria-live="polite"
                  noWrap
                >
                  {count}
                </Typography>
                <IconButton
                  size="small"
                  aria-label="Previous match"
                  disabled={!matchCount}
                  onClick={prev}
                >
                  <GatewayIcon name="chevronUp" size={16} />
                </IconButton>
                <IconButton
                  size="small"
                  aria-label="Next match"
                  disabled={!matchCount}
                  onClick={next}
                >
                  <GatewayIcon name="chevronDown" size={16} />
                </IconButton>
              </Stack>
            </Fade>
          }
        />
      </Box>
      <Box
        component="pre"
        ref={configRef}
        data-testid="full-config-json"
        sx={{
          m: 0,
          p: 2,
          borderRadius: 1,
          bgcolor: "background.neutral",
          border: 1,
          borderColor: "divider",
          fontFamily: GATEWAY_MONO,
          typography: "s2",
          whiteSpace: "pre-wrap",
          overflowWrap: "anywhere",
          maxHeight: 600,
          overflow: "auto",
          "& > span::highlight(trace-search-active)": { color: "common.black" },
        }}
      >
        <span>{json}</span>
      </Box>
    </SettingsPanel>
  );
}

FullConfigTab.propTypes = { config: PropTypes.object };
