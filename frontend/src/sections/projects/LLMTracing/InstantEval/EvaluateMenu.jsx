import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Divider,
  Menu,
  MenuItem,
  Typography,
} from "@mui/material";
import { visuallyHidden } from "@mui/utils";
import { Link as RouterLink } from "react-router-dom";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { CAPABILITY, useFeatureDenied } from "src/hooks/useCapabilities";
import { useInsightsHubEnabled } from "src/sections/insights-hub/insightsHubFlag";
import { askScopeWords, unitMeta } from "./instantEvalUnits";
import { pillSx } from "../toolbarStyles";

// Marks an action whose feature this deployment doesn't include. Rendered
// inside the open menu only, so the toolbar itself needs no capability read.
function ActionLock({ feature, sx }) {
  return useFeatureDenied(feature) ? <EnterpriseMark sx={sx} /> : null;
}

ActionLock.propTypes = {
  feature: PropTypes.string.isRequired,
  sx: PropTypes.object,
};

/**
 * The toolbar's one entry point for judging the rows in view: ask Jev a
 * question about each of them (Instant eval), start an Insights report on
 * them, or run saved evaluators. Each action shows only when its handler is
 * given; with none, nothing renders. Instant eval and Insights are
 * Enterprise: without them an action is marked and still opens, onto the
 * upgrade gate its page shows. With `addEvaluatorsDisabledReason` "Add
 * evaluators" stays listed, switched off, and says why in place of its detail.
 *
 * With the Insights hub on, each item says in one short line what it does
 * and its tooltip says the rest and where the result lands (Insights › Ask,
 * the Insights tab or Insights › Topics). `topicsHref` then adds, after a
 * divider, "Sort into topics · Always on", a link to the project's Topics.
 */
export default function EvaluateMenu({
  unit,
  onAsk,
  onFindPatterns,
  onAddEvaluators,
  topicsHref,
  count,
  addEvaluatorsDisabledReason,
  onScoreAnalytics,
}) {
  const [anchor, setAnchor] = useState(null);
  const menuId = useId();
  const hub = useInsightsHubEnabled();
  const sortIntoTopics = hub ? topicsHref : undefined;
  const meta = unitMeta(unit);
  const actions = [
    onAsk && {
      key: "ask",
      icon: "solar:magic-stick-3-linear",
      title: "Ask a question",
      detail: hub
        ? "AI judge answers it"
        : `Jev answers it for a sample or every ${meta.noun} in view; the first answers come in seconds.`,
      tip: `Jev, the AI judge, answers it for ${askScopeWords(count, meta.noun)}. Result: Insights › Ask`,
      feature: CAPABILITY.INSTANT_EVAL,
      onClick: onAsk,
    },
    onFindPatterns && {
      key: "patterns",
      icon: "solar:chart-square-linear",
      title: "Find patterns",
      detail: hub
        ? "New report"
        : `Start an Insights report on these ${meta.plural}.`,
      tip: `A report on these ${meta.plural}. Result: in the Insights tab`,
      feature: CAPABILITY.INSIGHTS,
      onClick: onFindPatterns,
    },
    onAddEvaluators && {
      key: "evaluators",
      icon: "solar:list-check-linear",
      title: "Add evaluators",
      detail:
        addEvaluatorsDisabledReason ||
        (hub
          ? "Saved evaluators"
          : "Run saved evaluators on this view, once or continuously."),
      tip: addEvaluatorsDisabledReason
        ? undefined
        : "Run saved evaluators on this view, once or continuously",
      disabled: Boolean(addEvaluatorsDisabledReason),
      onClick: onAddEvaluators,
    },
    onScoreAnalytics && {
      key: "score-analytics",
      icon: "solar:star-linear",
      title: "Annotation scores",
      detail: "What people, end users and the API scored here.",
      onClick: onScoreAnalytics,
    },
    sortIntoTopics && {
      key: "topics",
      divider: true,
      icon: "solar:widget-4-linear",
      title: "Sort into topics",
      detail: "Always on",
      tip: `Groups every ${meta.noun} by itself. Result: Insights › Topics`,
      feature: CAPABILITY.INSIGHTS,
      // A way to another page is a link, so it opens in a new tab too.
      link: { component: RouterLink, to: sortIntoTopics },
    },
  ].filter(Boolean);
  if (!actions.length) return null;
  const open = Boolean(anchor);

  // The body fills the whole row, padding included, so the tooltip shows
  // wherever the pointer is on the item, not only over its words.
  const itemBody = (action) => (
    <Box
      data-testid={`evaluate-item-${action.key}`}
      sx={{
        display: "flex",
        alignItems: "flex-start",
        gap: 1.25,
        flex: 1,
        alignSelf: "stretch",
        minWidth: 0,
        py: 1,
        px: 1.5,
      }}
    >
      <Box
        sx={{
          width: 28,
          height: 28,
          borderRadius: "6px",
          flexShrink: 0,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          color: "text.secondary",
          bgcolor: "action.hover",
        }}
      >
        <Iconify icon={action.icon} width={14} />
      </Box>
      <Box sx={{ minWidth: 0 }}>
        <Typography variant="body2" fontWeight={600}>
          {action.title}
          {action.feature && (
            <ActionLock feature={action.feature} sx={{ ml: 0.75 }} />
          )}
        </Typography>
        <Typography
          variant="caption"
          color="text.secondary"
          component="p"
          sx={{ lineHeight: 1.4 }}
        >
          {action.detail}
          {/* The tooltip's words, for a reader that never hovers. */}
          {hub && action.tip && (
            <Box component="span" sx={visuallyHidden}>
              {`. ${action.tip}`}
            </Box>
          )}
        </Typography>
      </Box>
    </Box>
  );

  return (
    <>
      <Button
        variant="outlined"
        size="small"
        id={`${menuId}-button`}
        aria-haspopup="menu"
        aria-expanded={open ? "true" : undefined}
        aria-controls={open ? menuId : undefined}
        startIcon={<Iconify icon="solar:magic-stick-3-linear" width={14} />}
        endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
        onClick={(event) => setAnchor(event.currentTarget)}
        sx={{
          ...pillSx,
          ...(open && { bgcolor: "action.hover" }),
          "& .MuiButton-endIcon": { ml: 0.5 },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "border.focus",
            outlineOffset: 1,
          },
        }}
      >
        Evaluate
      </Button>
      <Menu
        id={menuId}
        anchorEl={anchor}
        open={open}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        MenuListProps={{ "aria-labelledby": `${menuId}-button`, dense: true }}
        slotProps={{
          // With the hub on each line is short, so the menu is narrower.
          paper: {
            sx: { mt: 0.5, borderRadius: "8px", width: hub ? 280 : 400 },
          },
        }}
      >
        {actions
          .flatMap((action) => [
            action.divider && <Divider key={`${action.key}-divider`} />,
            <MenuItem
              key={action.key}
              {...action.link}
              disabled={action.disabled}
              onClick={() => {
                if (action.disabled) return;
                setAnchor(null);
                action.onClick?.();
              }}
              sx={{ p: 0, whiteSpace: "normal", alignItems: "stretch" }}
            >
              {/* With the hub on, the tooltip says the rest and where the
                  result lands. */}
              <CustomTooltip
                show={hub}
                describeChild
                title={action.tip}
                placement="left"
              >
                {itemBody(action)}
              </CustomTooltip>
            </MenuItem>,
          ])
          .filter(Boolean)}
      </Menu>
    </>
  );
}

EvaluateMenu.propTypes = {
  unit: PropTypes.oneOf(["traces", "spans", "sessions", "users"]).isRequired,
  onAsk: PropTypes.func,
  onFindPatterns: PropTypes.func,
  onAddEvaluators: PropTypes.func,
  // The project's Topics in the Insights hub (shown with the hub on).
  topicsHref: PropTypes.string,
  // How many rows are in view, when known: Ask's tip names them.
  count: PropTypes.number,
  addEvaluatorsDisabledReason: PropTypes.string,
  onScoreAnalytics: PropTypes.func,
};
