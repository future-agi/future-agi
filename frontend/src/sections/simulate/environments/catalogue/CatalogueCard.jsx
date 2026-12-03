import PropTypes from "prop-types";
import { forwardRef } from "react";
import { alpha } from "@mui/material/styles";
import { Box, Button, ButtonBase, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { BTN_SX, PANEL_SX, T12, T13, focusRing } from "../buildDrawer/drawerStyles";
import InterestAction from "./InterestAction";
import SupportTag from "./SupportTag";
import { formatCardMetaLine } from "./catalogueParams";

const CLAMP_SX = {
  ...T12,
  color: "text.secondary",
  mt: 0.5,
  display: "-webkit-box",
  WebkitLineClamp: 2,
  WebkitBoxOrient: "vertical",
  overflow: "hidden",
};

/**
 * Single environment card in the T29 Catalogue.
 * Shows the name, exactly one support tag, optional source/tagline (never fabricated
 * for unread external links), one-line tasks/splits/RL access metadata, and status-honest actions.
 */
const CatalogueCard = forwardRef(function CatalogueCard(
  {
    entry,
    highlighted = false,
    canEdit = true,
    isRequesting = false,
    onOpen,
    onRequestInterest,
  },
  ref,
) {
  const showSourceLine =
    entry.source_kind !== "futureagi" || entry.is_user_added;
  const sourceSubtitle = showSourceLine
    ? [entry.source_host || entry.source_label, entry.release_version]
        .filter(Boolean)
        .join(" · ")
    : "";
  const metaLine = formatCardMetaLine(entry);

  return (
    <Box
      ref={ref}
      component="li"
      data-entry-key={entry.entry_key}
      data-highlighted={highlighted ? "true" : undefined}
      sx={{
        ...PANEL_SX,
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        transition: "border-color .12s ease, box-shadow .12s ease",
        ...(highlighted && {
          borderColor: "primary.main",
          boxShadow: (t) => `0 0 0 1px ${alpha(t.palette.primary.main, 0.35)}`,
        }),
        "&:hover": {
          borderColor: (t) =>
            highlighted
              ? t.palette.primary.main
              : alpha(t.palette.text.primary, 0.3),
        },
      }}
    >
      <ButtonBase
        onClick={() => onOpen(entry, "world")}
        sx={{
          p: 1.5,
          pb: 1.25,
          display: "block",
          textAlign: "left",
          flex: 1,
          borderRadius: "inherit",
          "&.Mui-focusVisible": focusRing,
        }}
      >
        <Stack
          component="span"
          direction="row"
          alignItems="center"
          spacing={1}
          minWidth={0}
        >
          <Typography
            component="span"
            noWrap
            sx={{ ...T13, display: "block", fontWeight: 600, flex: 1, minWidth: 0 }}
          >
            {entry.name}
          </Typography>
          <SupportTag
            status={entry.support_status}
            label={entry.support_label}
          />
        </Stack>

        {sourceSubtitle && (
          <Typography
            component="span"
            noWrap
            sx={{ ...T12, display: "block", color: "text.tertiary", mt: 0.25 }}
          >
            {sourceSubtitle}
          </Typography>
        )}

        {Boolean(entry.tagline) && (
          <Typography component="span" sx={CLAMP_SX}>
            {entry.tagline}
          </Typography>
        )}

        {metaLine && (
          <Typography
            component="span"
            noWrap
            sx={{
              ...T12,
              display: "block",
              color: "text.secondary",
              mt: 1,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {metaLine}
          </Typography>
        )}
      </ButtonBase>

      <Stack
        direction="row"
        spacing={1}
        alignItems="center"
        flexWrap="wrap"
        useFlexGap
        sx={{ px: 1.5, pb: 1.5, pt: 0.25 }}
      >
        {entry.can_run ? (
          <>
            <Button
              size="small"
              variant="contained"
              color="primary"
              onClick={() => onOpen(entry, "start")}
              sx={{ ...BTN_SX, flex: "1 1 auto", minWidth: 0, whiteSpace: "nowrap" }}
            >
              Use with my agent
            </Button>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={() => onOpen(entry, "customize")}
              sx={{
                ...BTN_SX,
                minWidth: 0,
                borderColor: "divider",
                whiteSpace: "nowrap",
              }}
            >
              Customize
            </Button>
          </>
        ) : (
          <>
            {entry.source_url && (
              <Button
                component="a"
                href={entry.source_url}
                target="_blank"
                rel="noopener noreferrer"
                size="small"
                variant="outlined"
                color="inherit"
                endIcon={
                  <Iconify icon="solar:arrow-right-up-linear" width={13} />
                }
                sx={{
                  ...BTN_SX,
                  minWidth: 0,
                  borderColor: "divider",
                  whiteSpace: "nowrap",
                }}
              >
                View on source
              </Button>
            )}
            <InterestAction
              entryKey={entry.entry_key}
              userRequested={Boolean(entry.user_requested)}
              interestCount={entry.interest_count || 0}
              canEdit={canEdit}
              isRequesting={isRequesting}
              onRequestInterest={onRequestInterest}
              sx={{ flex: "1 1 auto", justifyContent: "center" }}
            />
          </>
        )}
      </Stack>
    </Box>
  );
});

CatalogueCard.propTypes = {
  entry: PropTypes.shape({
    entry_key: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
    tagline: PropTypes.string,
    source_kind: PropTypes.string,
    source_label: PropTypes.string,
    source_host: PropTypes.string,
    source_url: PropTypes.string,
    support_status: PropTypes.string,
    support_label: PropTypes.string.isRequired,
    can_run: PropTypes.bool,
    tasks_count: PropTypes.number,
    splits: PropTypes.arrayOf(PropTypes.string),
    rl_access: PropTypes.string,
    rl_access_label: PropTypes.string,
    release_version: PropTypes.string,
    interest_count: PropTypes.number,
    user_requested: PropTypes.bool,
    is_user_added: PropTypes.bool,
  }).isRequired,
  highlighted: PropTypes.bool,
  canEdit: PropTypes.bool,
  isRequesting: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
  onRequestInterest: PropTypes.func.isRequired,
};

export default CatalogueCard;
