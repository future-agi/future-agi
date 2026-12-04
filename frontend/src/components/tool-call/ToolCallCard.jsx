import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import { Box, Collapse, Typography } from "@mui/material";
import Iconify from "src/components/iconify";

// Neutral surfaces only: a tool call is ordinary content, not a warning.
const cardSx = {
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "4px",
  overflow: "hidden",
  mt: 0.5,
};

const headerSx = {
  display: "flex",
  alignItems: "center",
  gap: 0.5,
  px: 1,
  py: 0.5,
  bgcolor: "background.paper",
  cursor: "pointer",
  "&:hover": { bgcolor: "action.hover" },
  "&:focus-visible": {
    outline: (theme) => `2px solid ${theme.palette.border.focus}`,
    outlineOffset: -2,
  },
};

// Code blocks sit on the subtle background with a divider above them.
const bodySx = {
  p: 1,
  bgcolor: "background.subtle",
  borderTop: 1,
  borderColor: "divider",
  maxHeight: 200,
  overflow: "auto",
};

const preSx = {
  typography: "s3",
  fontFamily: "monospace",
  color: "text.primary",
  m: 0,
  whiteSpace: "pre-wrap",
  wordBreak: "break-all",
};

const iconSx = { color: "text.secondary", flexShrink: 0 };

// A tool name reads as code: mono at regular weight, never bold.
const monoLabelSx = {
  color: "text.primary",
  flex: 1,
  fontFamily: "monospace",
  fontWeight: "fontWeightRegular",
};

const plainLabelSx = {
  color: "text.primary",
  flex: 1,
  fontWeight: "fontWeightMedium",
};

// Shared collapsible card used for both a tool call (name + arguments) and a
// tool result. Kept generic so the trace view and the simulation transcript
// render tool activity identically.
const CollapsibleToolCard = ({
  icon,
  label,
  body,
  monoLabel = false,
  defaultOpen = false,
}) => {
  const [open, setOpen] = useState(defaultOpen);
  const bodyId = useId();
  const labelSx = monoLabel ? monoLabelSx : plainLabelSx;

  const toggle = () => setOpen((prev) => !prev);

  const handleKeyDown = (event) => {
    if (event.key === "Enter" || event.key === " ") {
      // The key belongs to this toggle: no page scroll on Space, and no
      // Enter/Space handler on an enclosing row should also fire.
      event.preventDefault();
      event.stopPropagation();
      toggle();
    }
  };

  return (
    <Box sx={cardSx}>
      <Box
        data-search-skip="true"
        role="button"
        tabIndex={0}
        aria-expanded={open}
        aria-controls={bodyId}
        onClick={toggle}
        onKeyDown={handleKeyDown}
        sx={headerSx}
      >
        <Iconify icon={icon} width={14} sx={iconSx} />
        <Typography typography="s1" sx={labelSx}>
          {label}
        </Typography>
        <Iconify
          icon={
            open ? "solar:alt-arrow-up-linear" : "solar:alt-arrow-down-linear"
          }
          width={14}
          sx={iconSx}
        />
      </Box>
      <Collapse in={open}>
        <Box id={bodyId} sx={bodySx}>
          <Box component="pre" sx={preSx}>
            {body}
          </Box>
        </Box>
      </Collapse>
    </Box>
  );
};

CollapsibleToolCard.propTypes = {
  icon: PropTypes.string,
  label: PropTypes.string,
  body: PropTypes.string,
  monoLabel: PropTypes.bool,
  defaultOpen: PropTypes.bool,
};

const asText = (value) =>
  typeof value === "string" ? value : JSON.stringify(value, null, 2);

export const ToolCallCard = ({
  toolCall,
  label = toolCall.name,
  monoLabel = label === toolCall.name,
  defaultOpen = false,
}) => (
  <CollapsibleToolCard
    icon="solar:toolbox-linear"
    label={label}
    body={asText(toolCall.arguments)}
    monoLabel={monoLabel}
    defaultOpen={defaultOpen}
  />
);

ToolCallCard.propTypes = {
  toolCall: PropTypes.shape({
    name: PropTypes.string.isRequired,
    arguments: PropTypes.oneOfType([PropTypes.string, PropTypes.object]),
  }).isRequired,
  label: PropTypes.string,
  monoLabel: PropTypes.bool,
  defaultOpen: PropTypes.bool,
};

export const ToolResultCard = ({
  content,
  label = "Tool result",
  defaultOpen = false,
}) => (
  <CollapsibleToolCard
    icon="solar:arrow-left-linear"
    label={label}
    body={asText(content)}
    defaultOpen={defaultOpen}
  />
);

ToolResultCard.propTypes = {
  content: PropTypes.oneOfType([PropTypes.string, PropTypes.object]),
  label: PropTypes.string,
  defaultOpen: PropTypes.bool,
};

export default ToolCallCard;
