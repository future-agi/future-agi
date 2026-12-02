import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  IconButton,
  Menu,
  MenuItem,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { QuietTag } from "./LandingBits";
import { PANEL_SX } from "./landingStyles";
import {
  TEMPLATE_TYPE_LABEL,
  countsLine,
  shortDate,
} from "../_mock/envTemplates";

/* A saved template, in the ready-environment card's look. */
export default function TemplateCard({ template: t, onUse, onRemove }) {
  const [anchor, setAnchor] = useState(null);
  return (
    <Box
      sx={{
        ...PANEL_SX,
        p: 1.5,
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        textAlign: "left",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ minWidth: 0 }}
      >
        <Typography
          noWrap
          sx={{
            typography: "s2_1",
            fontWeight: 600,
            flex: 1,
            minWidth: 0,
            color: "text.primary",
          }}
        >
          {t.name}
        </Typography>
        <QuietTag>{TEMPLATE_TYPE_LABEL[t.type] || "Chat"}</QuietTag>
        <IconButton
          size="small"
          aria-label="Template actions"
          onClick={(e) => setAnchor(e.currentTarget)}
          /* No taller than the type tag, so the card matches the catalogue's. */
          sx={{ color: "text.tertiary", mr: -0.5, my: -0.75, p: 0.5 }}
        >
          <Iconify icon="solar:menu-dots-bold" width={18} />
        </IconButton>
        <Menu
          anchorEl={anchor}
          open={!!anchor}
          onClose={() => setAnchor(null)}
          anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
          transformOrigin={{ vertical: "top", horizontal: "right" }}
        >
          <MenuItem
            onClick={() => {
              setAnchor(null);
              onRemove(t);
            }}
            sx={{ typography: "s2", color: "status.danger.fg" }}
          >
            Remove template
          </MenuItem>
        </Menu>
      </Stack>
      {/* One text block, like the catalogue card's tagline: the template's
          description, or where it came from when it has none. Same height. */}
      <Tooltip
        arrow
        placement="top-start"
        title={`From ${t.from.envName} · env ${t.from.version} · saved by ${t.savedBy}, ${shortDate(t.savedAt)}`}
      >
        <Typography
          sx={{
            typography: "s2",
            color: "text.secondary",
            mt: 0.5,
            mb: 1.5,
            display: "-webkit-box",
            WebkitLineClamp: 2,
            WebkitBoxOrient: "vertical",
            overflow: "hidden",
          }}
        >
          {t.description || `From ${t.from.envName} · env ${t.from.version}`}
        </Typography>
      </Tooltip>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          mt: "auto",
          pt: 1.25,
          borderTop: "1px solid",
          borderColor: "divider",
          minHeight: 40,
          flexWrap: "wrap",
          rowGap: 0.75,
        }}
      >
        <Typography
          noWrap
          sx={{
            typography: "s2",
            color: "text.secondary",
            fontVariantNumeric: "tabular-nums",
            flex: "1 1 140px",
            minWidth: 0,
          }}
        >
          {`${countsLine(t.counts).split(" · ")[0]} · ${t.savedBy}, ${shortDate(t.savedAt)}`}
        </Typography>
        <Stack direction="row" spacing={1} sx={{ flexBasis: "100%" }}>
          <Button
            size="small"
            variant="outlined"
            onClick={() => onUse(t)}
            sx={{ color: "text.primary", borderColor: "divider" }}
          >
            Use with your agent
          </Button>
        </Stack>
      </Stack>
    </Box>
  );
}
TemplateCard.propTypes = {
  template: PropTypes.object.isRequired,
  onUse: PropTypes.func.isRequired,
  onRemove: PropTypes.func.isRequired,
};
