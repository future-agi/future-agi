import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Tab, Typography } from "@mui/material";

import { CustomTabs } from "src/components/tabs/tabs";
import { copyText } from "src/sections/omega/code/clipboard";

import { GATEWAY_MONO } from "../../utils/fonts";
import GatewayEndpointAlert from "./GatewayEndpointAlert";
import {
  isPlaceholderEndpoint,
  resolveModelEndpoint,
} from "./endpointResolver";
import { buildModelQuickstartSnippets } from "./providerBrand";

export default function QuickstartCodeCard({
  row,
  baseUrl,
  endpoint: endpointProp,
  reportedBaseUrl,
  hosted,
  deploymentModeConfirmed,
}) {
  const [lang, setLang] = useState("python");
  // null, "copied" or "failed": the result of the last copy of this snippet.
  const [copyState, setCopyState] = useState(null);
  const latestAttempt = useRef(0);
  const resetTimer = useRef(null);
  const resolvedEndpoint = resolveModelEndpoint({
    endpoint: endpointProp,
    baseUrl,
    hosted,
    deploymentModeConfirmed,
  });
  const showEndpointHint = isPlaceholderEndpoint(resolvedEndpoint);
  const snippets = buildModelQuickstartSnippets({
    modelId: row.id,
    baseUrl: resolvedEndpoint.url,
  });
  const current = snippets[lang];

  // The result belongs to the snippet on screen: another snippet starts clean,
  // and a copy still pending when it changes or unmounts reports nothing.
  useEffect(() => {
    setCopyState(null);
    return () => {
      latestAttempt.current += 1;
      clearTimeout(resetTimer.current);
    };
  }, [current.code]);

  const handleCopy = async () => {
    latestAttempt.current += 1;
    const attempt = latestAttempt.current;
    clearTimeout(resetTimer.current);
    setCopyState(null);
    const didCopy = await copyText(current.code).catch(() => false);
    if (attempt !== latestAttempt.current) return;
    setCopyState(didCopy ? "copied" : "failed");
    if (didCopy) {
      resetTimer.current = setTimeout(() => setCopyState(null), 1600);
    }
  };

  return (
    <Box
      data-testid="model-quickstart-code"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1.5,
        overflow: "hidden",
        bgcolor: "background.paper",
      }}
    >
      <Box
        sx={{
          px: 2,
          pt: 1.25,
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 2,
            flexWrap: "wrap",
          }}
        >
          <Typography typography="s1" fontWeight={600} sx={{ pb: 1 }}>
            Quickstart
          </Typography>
          {/* The header's own line spans the card, so the tabs drop the
              theme's rail instead of doubling it. */}
          <CustomTabs
            value={lang}
            onChange={(_, v) => setLang(v)}
            sx={{ boxShadow: "none" }}
          >
            {Object.entries(snippets).map(([key, item]) => (
              <Tab
                key={key}
                value={key}
                label={item.label}
                data-testid={`quickstart-tab-${key}`}
              />
            ))}
          </CustomTabs>
        </Box>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={handleCopy}
          sx={{ mb: 1 }}
          data-testid="quickstart-copy-btn"
        >
          {copyState === "copied" ? "Copied!" : "Copy code"}
        </Button>
      </Box>
      {copyState === "failed" && (
        <Typography
          role="alert"
          typography="s2"
          color="status.danger.fg"
          sx={{ px: 2, py: 1 }}
          data-testid="quickstart-copy-error"
        >
          Couldn&apos;t copy. Select the code below and copy it.
        </Typography>
      )}
      <Box
        component="pre"
        sx={{
          m: 0,
          p: 2,
          bgcolor: "background.neutral",
          color: "text.primary",
          fontFamily: GATEWAY_MONO,
          fontSize: 11,
          lineHeight: 1.6,
          overflowX: "auto",
        }}
      >
        {current.code}
      </Box>
      {showEndpointHint && (
        <Box sx={{ px: 2, pt: 1.25 }}>
          <GatewayEndpointAlert
            endpoint={resolvedEndpoint}
            reportedBaseUrl={reportedBaseUrl ?? baseUrl}
            deploymentModeConfirmed={deploymentModeConfirmed}
            testId="quickstart-endpoint-note"
          />
        </Box>
      )}
      <Box
        data-testid="quickstart-key-hint"
        sx={{
          px: 2,
          py: 1,
          borderTop: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        <Typography typography="s3" color="text.secondary">
          Set{" "}
          <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
            AGENTCC_API_KEY
          </Box>{" "}
          to a gateway key (starts with{" "}
          <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
            sk-agentcc-
          </Box>
          ) from Gateway keys.
        </Typography>
      </Box>
    </Box>
  );
}

QuickstartCodeCard.propTypes = {
  row: PropTypes.object.isRequired,
  baseUrl: PropTypes.string,
  endpoint: PropTypes.object,
  reportedBaseUrl: PropTypes.string,
  hosted: PropTypes.bool,
  deploymentModeConfirmed: PropTypes.bool,
};
