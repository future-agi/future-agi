import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, Chip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import {
  DEFAULT_VISIBLE_TIER_COUNT,
  EVAL_CATALOG_TIERS,
  isTierFilterActive,
} from "../evalCatalogTiers";

export default function TierFilterChips({ activeTags = [], onToggleTier }) {
  const [expanded, setExpanded] = useState(false);

  const visibleTiers = useMemo(() => {
    if (expanded) return EVAL_CATALOG_TIERS;
    const base = EVAL_CATALOG_TIERS.slice(0, DEFAULT_VISIBLE_TIER_COUNT);
    const activeExtra = EVAL_CATALOG_TIERS.slice(
      DEFAULT_VISIBLE_TIER_COUNT,
    ).filter((tier) => isTierFilterActive(activeTags, tier));
    return [...base, ...activeExtra];
  }, [activeTags, expanded]);

  const hiddenCount = EVAL_CATALOG_TIERS.length - visibleTiers.length;

  return (
    <Box
      role="group"
      aria-label="Evaluation catalog tier filters"
      sx={{
        display: "flex",
        gap: 0.5,
        flexWrap: "wrap",
        alignItems: "center",
      }}
    >
      <Typography
        variant="caption"
        color="text.secondary"
        sx={{ fontWeight: 600, mr: 0.5 }}
      >
        Tiers
      </Typography>
      {visibleTiers.map((tier) => {
        const isActive = isTierFilterActive(activeTags, tier);
        return (
          <Chip
            key={tier.id}
            icon={<Iconify icon={tier.icon} width={13} />}
            label={tier.shortLabel}
            title={tier.label}
            size="small"
            variant={isActive ? "filled" : "outlined"}
            color="default"
            data-tier-id={tier.id}
            data-selected={isActive ? "true" : "false"}
            aria-pressed={isActive}
            onClick={() => onToggleTier(tier)}
            sx={{
              cursor: "pointer",
              ...(isActive && {
                color: "text.primary",
                bgcolor: "action.selected",
                borderColor: "text.secondary",
              }),
            }}
          />
        );
      })}
      {(hiddenCount > 0 || expanded) && (
        <Chip
          label={
            expanded
              ? "Fewer tiers"
              : `All ${EVAL_CATALOG_TIERS.length} tiers`
          }
          size="small"
          variant="outlined"
          color="default"
          onClick={() => setExpanded((prev) => !prev)}
          sx={{
            cursor: "pointer",
            color: "text.secondary",
            borderColor: "divider",
          }}
        />
      )}
    </Box>
  );
}

TierFilterChips.propTypes = {
  activeTags: PropTypes.arrayOf(PropTypes.string),
  onToggleTier: PropTypes.func.isRequired,
};
