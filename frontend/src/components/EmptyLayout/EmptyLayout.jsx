import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  IconButton,
  Link,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import {
  useCopyCode,
  visuallyHidden,
} from "src/components/empty-state/useCopyCode";
import SvgColor from "../svg-color";

// The DS EmptyState has no title-element or icon-tile slots. Keep its first-run
// body at this compatibility boundary so titleComponent and hideIcon affect the
// actual DOM without changing the shared DS component's native h2 default.
// Steps and Quickstart retain the DS implementations (they are private there).
function Steps({ steps }) {
  return (
    <Stack
      component="ol"
      spacing={1.25}
      sx={{ m: 0, p: 0, listStyle: "none", width: 1, textAlign: "left" }}
    >
      {steps.map((step, i) => (
        <Stack key={i} component="li" direction="row" spacing={1.25}>
          <Box
            sx={{
              width: 20,
              height: 20,
              flexShrink: 0,
              borderRadius: "50%",
              display: "grid",
              placeItems: "center",
              bgcolor: "background.muted",
              color: "text.secondary",
              fontSize: 12,
              lineHeight: "16px",
              fontWeight: 500,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {i + 1}
          </Box>
          <Box sx={{ minWidth: 0 }}>
            <Typography
              sx={{ fontSize: 13, lineHeight: "20px", fontWeight: 500 }}
            >
              {step.title}
            </Typography>
            {step.description && (
              <Typography
                sx={{
                  fontSize: 13,
                  lineHeight: "20px",
                  color: "text.tertiary",
                }}
              >
                {step.description}
              </Typography>
            )}
          </Box>
        </Stack>
      ))}
    </Stack>
  );
}

Steps.propTypes = { steps: PropTypes.array.isRequired };

function Quickstart({ quickstart }) {
  const { title = "Or send from code", snippets = [], waiting } = quickstart;
  const [active, setActive] = useState(0);
  const { codeRef, copy, copied, tooltip, status } = useCopyCode();
  const snippet = snippets[active];
  // A line wider than the block scrolls sideways; say so in words as well as
  // with the scrollbar and the fade.
  const preRef = useRef(null);
  const [wide, setWide] = useState(false);
  const [tall, setTall] = useState(false);
  useEffect(() => {
    const pre = preRef.current;
    if (!pre) return undefined;
    const measure = () => {
      setWide(pre.scrollWidth > pre.clientWidth + 1);
      setTall(pre.scrollHeight > pre.clientHeight + 1);
    };
    measure();
    window.addEventListener("resize", measure);
    return () => window.removeEventListener("resize", measure);
  }, [snippet?.code]);
  if (!snippet) return null;
  return (
    <Box
      sx={{
        width: 1,
        maxWidth: 640,
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        overflow: "hidden",
        textAlign: "left",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ px: 1.5, py: 1, borderBottom: 1, borderColor: "divider" }}
      >
        <Typography
          sx={{ fontSize: 13, lineHeight: "20px", fontWeight: 500, mr: "auto" }}
        >
          {title}
        </Typography>
        {snippets.length > 1 && (
          <ToggleButtonGroup
            exclusive
            size="small"
            value={active}
            onChange={(_, v) => v !== null && setActive(v)}
          >
            {snippets.map((s, i) => (
              <ToggleButton key={s.label} value={i}>
                {s.label}
              </ToggleButton>
            ))}
          </ToggleButtonGroup>
        )}
        <Tooltip title={tooltip}>
          <IconButton
            size="medium"
            onClick={() => copy(snippet.code)}
            aria-label="Copy code"
          >
            <Iconify
              icon={copied ? "solar:check-read-linear" : "solar:copy-linear"}
              width={18}
            />
          </IconButton>
        </Tooltip>
      </Stack>
      <Box
        component="span"
        role="status"
        aria-live="polite"
        sx={visuallyHidden}
      >
        {status}
      </Box>
      <Box sx={{ position: "relative" }}>
        <Box
          component="pre"
          ref={(node) => {
            preRef.current = node;
            codeRef.current = node;
          }}
          sx={{
            m: 0,
            px: 1.75,
            py: 1.5,
            bgcolor: "background.muted",
            fontFamily: "monospace",
            fontSize: 12,
            lineHeight: "18px",
            color: "text.primary",
            // From md up, code is never wrapped (a wrapped token like
            // your-secret-key is not the token): long lines scroll sideways
            // and the fade at the edge says so. On a phone, lines wrap inside
            // the box, indentation kept, as the Tracing quickstart does, so
            // nothing is cut off. The block scrolls itself when tall, so the
            // card never outgrows a phone screen.
            whiteSpace: { xs: "pre-wrap", md: "pre" },
            overflowWrap: { xs: "anywhere", md: "normal" },
            overflowX: "auto",
            // About 320 px on a desktop and 220 px on a phone; a taller
            // snippet scrolls inside the card, with a fade and the hint
            // saying so.
            maxHeight: { xs: 220, md: 320 },
            overflowY: "auto",
            // A scrollbar that stays drawn, not an overlay that appears only
            // while scrolling: it is the cue that the block scrolls.
            scrollbarWidth: "auto",
            scrollbarColor: (t) =>
              `${t.palette.text.disabled} ${t.palette.background.muted}`,
            "&::-webkit-scrollbar": { height: "10px", width: "10px" },
            "&::-webkit-scrollbar-track": {
              backgroundColor: "background.muted",
            },
            "&::-webkit-scrollbar-thumb": {
              backgroundColor: "text.disabled",
              borderRadius: "5px",
            },
          }}
        >
          {snippet.code}
        </Box>
        {tall && (
          <Box
            data-testid="snippet-fade-bottom"
            aria-hidden
            sx={{
              position: "absolute",
              left: 0,
              right: 0,
              bottom: 0,
              height: 32,
              pointerEvents: "none",
              background: (t) =>
                `linear-gradient(to bottom, transparent, ${t.palette.background.muted})`,
            }}
          />
        )}
        <Box
          data-testid="snippet-fade"
          aria-hidden
          sx={{
            // Lines wrap on a phone, so a fade there would dim real text.
            display: { xs: "none", md: "block" },
            position: "absolute",
            top: 0,
            right: 0,
            bottom: 0,
            width: 40,
            pointerEvents: "none",
            background: (t) =>
              `linear-gradient(to right, transparent, ${t.palette.background.muted})`,
          }}
        />
      </Box>
      {(wide || tall) && (
        <Typography
          data-testid="snippet-scroll-hint"
          sx={{
            px: 1.5,
            py: 0.5,
            fontSize: 12,
            lineHeight: "16px",
            color: "text.secondary",
            textAlign: "right",
            borderTop: 1,
            borderColor: "divider",
          }}
        >
          {wide && tall ? "Scroll ↓ →" : tall ? "Scroll ↓" : "Scroll →"}
        </Typography>
      )}
      {waiting && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ px: 1.5, py: 1, borderTop: 1, borderColor: "divider" }}
        >
          <Box
            sx={{
              width: 8,
              height: 8,
              borderRadius: "50%",
              bgcolor: "status.info.solid",
              animation: "dsPulse 1.6s ease-in-out infinite",
              "@keyframes dsPulse": {
                "0%, 100%": { opacity: 1 },
                "50%": { opacity: 0.3 },
              },
              "@media (prefers-reduced-motion: reduce)": { animation: "none" },
            }}
          />
          <Typography
            sx={{ fontSize: 12, lineHeight: "16px", color: "text.secondary" }}
          >
            {waiting}
          </Typography>
        </Stack>
      )}
    </Box>
  );
}

Quickstart.propTypes = { quickstart: PropTypes.object.isRequired };

const EmptyLayout = ({
  title,
  description,
  link,
  linkText,
  action,
  actionDisabledReason,
  icon,
  onLinkClick,
  sx = {},
  hideIcon = false,
  titleComponent = "div",
  quickstart,
  steps,
}) => {
  const docsHref = linkText ? link : undefined;
  return (
    <Stack
      alignItems="center"
      justifyContent="flex-start"
      spacing={3}
      sx={{
        flexGrow: 1,
        width: 1,
        px: 3,
        pt: "min(8vh, 64px)",
        pb: 8,
        textAlign: "center",
        ...sx,
      }}
    >
      <Stack alignItems="center" spacing={1.5} sx={{ maxWidth: 400 }}>
        {!hideIcon && (
          <Box
            sx={{
              width: 40,
              height: 40,
              borderRadius: 1,
              display: "grid",
              placeItems: "center",
              bgcolor: "background.muted",
              color: "text.secondary",
            }}
          >
            {icon ? (
              <SvgColor src={icon} sx={{ width: 20, height: 20 }} />
            ) : (
              <Iconify icon="solar:inbox-linear" width={20} />
            )}
          </Box>
        )}
        <Stack spacing={0.5} alignItems="center">
          <Typography
            component={titleComponent}
            sx={{
              fontSize: 13,
              lineHeight: "20px",
              fontWeight: 600,
              color: "text.primary",
            }}
          >
            {title}
          </Typography>
          {description && (
            <Typography
              sx={{ fontSize: 12, lineHeight: "18px", color: "text.tertiary" }}
            >
              {description}
            </Typography>
          )}
        </Stack>
        {(action || docsHref) && (
          <Stack
            direction="row"
            spacing={1.5}
            alignItems="center"
            sx={{ pt: 0.5 }}
          >
            {action}
            {docsHref && (
              <Link
                href={docsHref}
                target="_blank"
                rel="noopener noreferrer"
                onClick={onLinkClick}
                underline="hover"
                sx={{
                  fontSize: 13,
                  lineHeight: "20px",
                  color: "text.secondary",
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 0.5,
                }}
              >
                {linkText}
                <Iconify icon="solar:arrow-right-up-linear" width={14} />
              </Link>
            )}
          </Stack>
        )}
        {actionDisabledReason && (
          <Typography
            sx={{ fontSize: 12, lineHeight: "18px", color: "text.secondary" }}
          >
            {actionDisabledReason}
          </Typography>
        )}
      </Stack>
      {steps?.length > 0 && (
        <Box sx={{ width: 1, maxWidth: 400 }}>
          <Steps steps={steps} />
        </Box>
      )}
      {quickstart && <Quickstart quickstart={quickstart} />}
    </Stack>
  );
};

EmptyLayout.propTypes = {
  title: PropTypes.string,
  description: PropTypes.node,
  link: PropTypes.string,
  linkText: PropTypes.string,
  icon: PropTypes.string,
  action: PropTypes.node,
  // Why the action is disabled; shown as text under it (see EmptyState).
  actionDisabledReason: PropTypes.node,
  onLinkClick: PropTypes.func,
  sx: PropTypes.object,
  hideIcon: PropTypes.bool,
  // The title's element: a div unless the page needs it as a heading (e.g.
  // "h2" beside sibling h2 sections). Typography is the same either way.
  titleComponent: PropTypes.elementType,
  quickstart: PropTypes.object,
  steps: PropTypes.array,
};

export default EmptyLayout;
