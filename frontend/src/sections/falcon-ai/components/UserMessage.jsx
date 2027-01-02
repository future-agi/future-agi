import React, { useState, useMemo } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import useFalconStore from "../store/useFalconStore";
import { skillIcon } from "../helpers/skillIcon";
import AttachedFileChip from "./AttachedFileChip";

function formatTime(timestamp) {
  if (!timestamp) return "";
  const d = new Date(timestamp);
  return d.toLocaleTimeString([], {
    hour: "numeric",
    minute: "2-digit",
    hour12: true,
  });
}

// Render message content with /skill-slug highlighted inline
function RenderContent({ content, theme }) {
  const skills = useFalconStore((s) => s.skills);
  const slugSet = useMemo(
    () => new Set((skills || []).filter((s) => s.slug).map((s) => s.slug)),
    [skills],
  );

  if (!content) return null;

  // Split on /word patterns and highlight matching skill slugs
  const parts = content.split(/(\/[a-z0-9-]+)/gi);
  return parts.map((part, i) => {
    if (part.startsWith("/") && slugSet.has(part.slice(1))) {
      const skill = skills.find((s) => s.slug === part.slice(1));
      return (
        <Box
          key={i}
          component="span"
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 0.4,
            px: 0.75,
            py: 0.15,
            mx: 0.25,
            borderRadius: "6px",
            bgcolor: alpha(theme.palette.primary.main, 0.2),
            color: "primary.main",
            fontSize: 11,
            fontWeight: 600,
            verticalAlign: "baseline",
          }}
        >
          <Iconify
            icon={skillIcon(skill?.icon, "solar:bolt-linear")}
            width={13}
          />
          {part}
        </Box>
      );
    }
    return <span key={i}>{part}</span>;
  });
}

RenderContent.propTypes = {
  content: PropTypes.string,
  theme: PropTypes.object.isRequired,
};

// Stands below a message that has not gone out.
function Delivery({ message, busy, onSendAgain }) {
  if (message.delivery === "sending")
    return (
      <Typography
        variant="caption"
        role="status"
        sx={{
          display: "block",
          textAlign: "right",
          mt: 0.5,
          mr: 0.5,
          fontSize: 11,
          color: "text.secondary",
        }}
      >
        Sending…
      </Typography>
    );
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "flex-end",
        gap: 0.5,
        mt: 0.5,
      }}
    >
      <Typography
        variant="caption"
        role="alert"
        sx={{ fontSize: 11, color: "error.main" }}
      >
        Not sent
      </Typography>
      <Button
        size="small"
        color="inherit"
        disabled={busy}
        onClick={() => onSendAgain?.(message.id)}
        startIcon={<Iconify icon="solar:restart-linear" width={13} />}
        sx={{
          px: 1,
          color: "text.secondary",
          "&:hover": { color: "text.primary" },
        }}
      >
        Send again
      </Button>
    </Box>
  );
}

Delivery.propTypes = {
  message: PropTypes.shape({
    id: PropTypes.string,
    delivery: PropTypes.oneOf(["sending", "failed"]),
  }).isRequired,
  busy: PropTypes.bool,
  onSendAgain: PropTypes.func,
};

export default function UserMessage({ message, busy, onSendAgain }) {
  const theme = useTheme();
  const [hovered, setHovered] = useState(false);

  return (
    <Box
      sx={{
        display: "flex",
        justifyContent: "flex-end",
        px: 0,
        py: 0.75,
        maxWidth: 800,
        width: "100%",
        mx: "auto",
      }}
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
    >
      <Box sx={{ maxWidth: "85%", position: "relative" }}>
        <Box
          sx={{
            bgcolor: "action.selected",
            borderRadius: "12px",
            px: 2,
            py: 1.25,
          }}
        >
          {message.files?.length > 0 && (
            <Box
              sx={{
                display: "flex",
                flexWrap: "wrap",
                gap: 0.5,
                mb: message.content ? 0.75 : 0,
              }}
            >
              {message.files.map((f) => (
                <AttachedFileChip key={f.id} file={f} readOnly />
              ))}
            </Box>
          )}
          <Typography
            variant="body2"
            component="div"
            sx={{
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
              overflowWrap: "break-word",
              fontSize: 11,
              lineHeight: 1.8,
              color: "text.primary",
            }}
          >
            <RenderContent content={message.content} theme={theme} />
          </Typography>
        </Box>

        {/* Timestamp on hover */}
        {message.delivery ? (
          <Delivery message={message} busy={busy} onSendAgain={onSendAgain} />
        ) : (
          <Typography
            variant="caption"
            sx={{
              display: "block",
              textAlign: "right",
              mt: 0.5,
              mr: 0.5,
              fontSize: 11,
              color: "text.disabled",
              opacity: hovered ? 1 : 0,
              transition: "opacity 0.15s ease",
              userSelect: "none",
            }}
          >
            {formatTime(message.created_at)}
          </Typography>
        )}
      </Box>
    </Box>
  );
}

UserMessage.propTypes = {
  message: PropTypes.shape({
    id: PropTypes.string,
    content: PropTypes.string,
    created_at: PropTypes.string,
    delivery: PropTypes.oneOf(["sending", "failed"]),
    files: PropTypes.arrayOf(
      PropTypes.shape({
        id: PropTypes.string,
        name: PropTypes.string,
        size: PropTypes.number,
        url: PropTypes.string,
        load_error: PropTypes.bool,
        skipped: PropTypes.bool,
      }),
    ),
  }).isRequired,
  busy: PropTypes.bool,
  onSendAgain: PropTypes.func,
};
