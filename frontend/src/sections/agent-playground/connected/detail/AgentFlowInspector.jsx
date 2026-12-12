import PropTypes from "prop-types";
import React, { useEffect, useRef, useState } from "react";
import { Box, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { Pill } from "./bits";
import { MONO } from "./format";
import { NodeIcon } from "./AgentFlowNode";
import ToolBindingFlag from "./ToolBindingFlag";

const Secondary = ({ children }) => (
  <Typography sx={{ typography: "s1", color: "text.secondary" }}>
    {children}
  </Typography>
);

Secondary.propTypes = { children: PropTypes.node };

const SectionLabel = ({ children }) => (
  <Typography
    component="dt"
    noWrap
    sx={{
      typography: "s3",
      fontWeight: 500,
      color: "text.tertiary",
      mb: 0.5,
    }}
  >
    {children}
  </Typography>
);

SectionLabel.propTypes = { children: PropTypes.node };

const promptScrollSx = {
  maxHeight: 280,
  overflowY: "auto",
  scrollbarWidth: "thin",
  scrollbarColor: (theme) => `${theme.palette.text.disabled} transparent`,
  "&::-webkit-scrollbar": { width: 6 },
  "&::-webkit-scrollbar-track": { bgcolor: "transparent" },
  "&::-webkit-scrollbar-thumb": {
    bgcolor: "text.disabled",
    borderRadius: "3px",
  },
};

function PromptValue({ text, isFullscreen }) {
  if (!text) {
    return (
      <Box
        sx={{
          px: 1.5,
          py: 1,
          borderRadius: "6px",
          border: "1px dashed",
          borderColor: "divider",
          bgcolor: "background.subtle",
        }}
      >
        <Secondary>No prompt found in the code</Secondary>
      </Box>
    );
  }
  return (
    <Box
      sx={{
        px: 1.5,
        py: 1.25,
        borderRadius: "6px",
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.muted",
        ...promptScrollSx,
        ...(isFullscreen && { maxHeight: 420 }),
      }}
    >
      <Typography
        data-testid="agent-flow-prompt"
        sx={{
          typography: "s1",
          lineHeight: "20px",
          whiteSpace: "pre-wrap",
          overflowWrap: "anywhere",
          color: "text.primary",
        }}
      >
        {text}
      </Typography>
    </Box>
  );
}

PromptValue.propTypes = {
  text: PropTypes.string,
  isFullscreen: PropTypes.bool,
};

function InspectorHeader({ unit, index, total, isChain, onStep }) {
  const [copied, setCopied] = useState(false);
  const timer = useRef(null);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      if (timer.current) clearTimeout(timer.current);
    };
  }, []);

  const handleCopy = () => {
    if (!unit.instructions) return;
    const write = navigator.clipboard?.writeText;
    if (typeof write !== "function") return;
    Promise.resolve(write.call(navigator.clipboard, unit.instructions))
      .then(() => {
        if (!mounted.current) return;
        setCopied(true);
        if (timer.current) clearTimeout(timer.current);
        timer.current = setTimeout(() => {
          if (mounted.current) setCopied(false);
        }, 1800);
      })
      .catch(() => {});
  };

  return (
    <Stack
      direction="row"
      alignItems="center"
      justifyContent="space-between"
      spacing={1}
      sx={{
        px: 2,
        py: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "background.subtle",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ minWidth: 0 }}
      >
        <NodeIcon unit={unit} index={index} isChain={isChain} accent />
        <Typography
          noWrap
          sx={{ typography: "s1", fontWeight: 600, color: "text.primary" }}
        >
          {unit.name}
        </Typography>
        <Pill>{`${index + 1} / ${total}`}</Pill>
      </Stack>
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.25}
        sx={{ flexShrink: 0 }}
      >
        {unit.instructions && (
          <CustomTooltip
            show
            arrow
            size="small"
            title={copied ? "Copied prompt" : "Copy prompt"}
          >
            <IconButton
              size="small"
              aria-label={copied ? "Copied prompt" : "Copy prompt"}
              onClick={handleCopy}
              sx={{ color: copied ? "status.success.fg" : "text.secondary" }}
            >
              <Iconify
                icon={copied ? "solar:check-read-linear" : "solar:copy-linear"}
                width={15}
              />
            </IconButton>
          </CustomTooltip>
        )}
        <CustomTooltip show arrow size="small" title="Previous agent">
          <IconButton
            size="small"
            aria-label="Previous agent"
            onClick={() => onStep(-1)}
            sx={{ color: "text.secondary" }}
          >
            <Iconify icon="solar:alt-arrow-left-linear" width={15} />
          </IconButton>
        </CustomTooltip>
        <CustomTooltip show arrow size="small" title="Next agent">
          <IconButton
            size="small"
            aria-label="Next agent"
            onClick={() => onStep(1)}
            sx={{ color: "text.secondary" }}
          >
            <Iconify icon="solar:alt-arrow-right-linear" width={15} />
          </IconButton>
        </CustomTooltip>
      </Stack>
    </Stack>
  );
}

InspectorHeader.propTypes = {
  unit: PropTypes.object.isRequired,
  index: PropTypes.number.isRequired,
  total: PropTypes.number.isRequired,
  isChain: PropTypes.bool,
  onStep: PropTypes.func.isRequired,
};

export default function AgentDetails({
  unit,
  index,
  total,
  isChain,
  nameByKey,
  onSelect,
  onStep,
  isFullscreen,
  toolFlags,
  framework,
}) {
  return (
    <Box
      sx={{
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        bgcolor: "background.paper",
      }}
    >
      <InspectorHeader
        unit={unit}
        index={index}
        total={total}
        isChain={isChain}
        onStep={onStep}
      />
      <Box
        component="dl"
        aria-label={`${unit.name} details`}
        data-testid="agent-flow-details"
        sx={{
          m: 0,
          p: 2,
          minWidth: 0,
          display: "flex",
          flexDirection: "column",
          gap: 1.75,
        }}
      >
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: "minmax(0, 1fr) minmax(0, 1.35fr)",
            gap: 1.5,
          }}
        >
          <Box sx={{ minWidth: 0 }}>
            <SectionLabel>Name</SectionLabel>
            <Box component="dd" sx={{ m: 0, minWidth: 0 }}>
              <Typography
                noWrap
                sx={{ typography: "s1", fontWeight: 500, color: "text.primary" }}
              >
                {unit.name}
              </Typography>
            </Box>
          </Box>
          <Box sx={{ minWidth: 0 }}>
            <SectionLabel>Role</SectionLabel>
            <Box component="dd" sx={{ m: 0, minWidth: 0 }}>
              <Typography sx={{ typography: "s1", color: "text.primary" }}>
                {unit.role}
              </Typography>
            </Box>
          </Box>
        </Box>

        <Box sx={{ minWidth: 0 }}>
          <SectionLabel>Prompt</SectionLabel>
          <Box component="dd" sx={{ m: 0, minWidth: 0 }}>
            <PromptValue text={unit.instructions} isFullscreen={isFullscreen} />
          </Box>
        </Box>

        <Box sx={{ minWidth: 0 }}>
          <SectionLabel>Tools</SectionLabel>
          <Box component="dd" sx={{ m: 0, minWidth: 0 }}>
            {unit.tools.length ? (
              <Stack direction="row" flexWrap="wrap" useFlexGap gap={0.75}>
                {unit.tools.map((tool) => (
                  <Box
                    key={tool}
                    sx={{
                      px: 1,
                      height: 24,
                      display: "inline-flex",
                      alignItems: "center",
                      gap: 0.5,
                      borderRadius: "4px",
                      bgcolor: "background.muted",
                      border: "1px solid",
                      borderColor: "divider",
                    }}
                  >
                    <Iconify
                      icon="solar:widget-linear"
                      width={12}
                      aria-hidden="true"
                      sx={{ color: "text.tertiary", flexShrink: 0 }}
                    />
                    <Typography
                      component="span"
                      sx={{
                        typography: "s2",
                        fontWeight: 500,
                        color: "text.secondary",
                        fontFamily: MONO,
                      }}
                    >
                      {tool}
                    </Typography>
                    {toolFlags?.[tool] && (
                      <ToolBindingFlag
                        flag={toolFlags[tool]}
                        framework={framework}
                      />
                    )}
                  </Box>
                ))}
              </Stack>
            ) : (
              <Secondary>None</Secondary>
            )}
          </Box>
        </Box>

        <Box sx={{ minWidth: 0 }}>
          <SectionLabel>Hands off to</SectionLabel>
          <Box component="dd" sx={{ m: 0, minWidth: 0 }}>
            {unit.transitions.length ? (
              <Stack direction="row" flexWrap="wrap" useFlexGap gap={0.75}>
                {unit.transitions.map((key) => (
                  <Box
                    key={key}
                    component="button"
                    type="button"
                    onClick={() => onSelect(key)}
                    sx={{
                      display: "inline-flex",
                      alignItems: "center",
                      gap: 0.5,
                      px: 1,
                      py: 0.5,
                      m: 0,
                      font: "inherit",
                      cursor: "pointer",
                      borderRadius: "6px",
                      border: "1px solid",
                      borderColor: "divider",
                      bgcolor: "background.paper",
                      color: "text.link",
                      typography: "s1",
                      fontWeight: 500,
                      transition:
                        "border-color 140ms ease, background-color 140ms ease",
                      "&:hover": {
                        borderColor: "status.discovery.border",
                        bgcolor: "status.discovery.bg",
                      },
                      "&:focus-visible": {
                        outline: "2px solid",
                        outlineColor: "primary.main",
                        outlineOffset: "1px",
                      },
                    }}
                  >
                    <Iconify
                      icon="solar:arrow-right-linear"
                      width={13}
                      aria-hidden="true"
                      sx={{ flexShrink: 0 }}
                    />
                    <span>{nameByKey.get(key)}</span>
                  </Box>
                ))}
              </Stack>
            ) : (
              <Secondary>None</Secondary>
            )}
          </Box>
        </Box>
      </Box>
    </Box>
  );
}

AgentDetails.propTypes = {
  unit: PropTypes.object.isRequired,
  index: PropTypes.number.isRequired,
  total: PropTypes.number.isRequired,
  isChain: PropTypes.bool,
  nameByKey: PropTypes.instanceOf(Map).isRequired,
  onSelect: PropTypes.func.isRequired,
  onStep: PropTypes.func.isRequired,
  isFullscreen: PropTypes.bool,
  toolFlags: PropTypes.object,
  framework: PropTypes.string,
};
