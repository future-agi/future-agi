import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonBase from "@mui/material/ButtonBase";
import Chip from "@mui/material/Chip";
import DialogTitle from "@mui/material/DialogTitle";
import Divider from "@mui/material/Divider";
import FormControlLabel from "@mui/material/FormControlLabel";
import IconButton from "@mui/material/IconButton";
import InputAdornment from "@mui/material/InputAdornment";
import Slider from "@mui/material/Slider";
import Switch from "@mui/material/Switch";
import Typography from "@mui/material/Typography";
import useMediaQuery from "@mui/material/useMediaQuery";
import { alpha, useTheme } from "@mui/material/styles";

import { ClosableDialog } from "src/components/custom-dialog";
import FormSearchField from "src/components/FormSearchField/FormSearchField";

import {
  GatewayEmptyState,
  GatewayStatusChip,
  LogoMark,
} from "../../components/frame";
import GatewayAdminOnly from "../../components/GatewayAdminOnly";
import { saveErrorMessage } from "../../hooks/useConfigPatch";
import { isSavedButNotApplied } from "../../providers/hooks/useGatewayConfig";
import { GatewayIcon } from "../../shell/gateway-icons";
import {
  GUARDRAILS_OFF_BANNER,
  GUARDRAILS_OFF_REASON,
  NOT_ENFORCED_STATUS,
} from "../../utils/guardrailPipeline";
import { OFFERED_CATALOG, scoresOneOnMatch } from "../catalog";
import {
  RUNS_AS_LOG,
  actionChoices,
  actionHelp,
  runsAsLog,
} from "../catalog/actions";
import { incompleteReason } from "../catalog/form-model";
import {
  formIsComplete,
  formValuesFor,
  storedActionOf,
} from "../catalog/rule-model";
import { exampleForCheck } from "../test/examples";
import CheckField from "./CheckFields";
import {
  AGENT_TOOL_CHECKS,
  CATEGORY_GROUPS,
  CHECK_ICONS,
  brandForEntry,
  categoryForEntry,
  matchesCatalogSearch,
  requiresByokCredentials,
  resolveBrandAccent,
  stageMetaFor,
} from "./checkCatalogMeta";
import { thresholdText } from "./rule-columns";

const STAGE_EXPLANATION = {
  request: "Runs on the incoming request before it reaches the model.",
  response:
    "Reads the model's answer. A block refuses it with a 403; streamed answers are held until blocking checks pass.",
};

const STAGE_EXPLANATION_OFF = {
  request: "Runs on the incoming request before it reaches the model.",
  response: "Reads the model's answer.",
};

const ACTION_TONE = {
  block: "error",
  mask: "primary",
  warn: "warning",
  log: "info",
};

function CheckAvatar({ entry, size = 34 }) {
  const theme = useTheme();
  const brand = brandForEntry(entry);

  if (brand) {
    const isDark = theme.palette.mode === "dark";
    const accent = resolveBrandAccent(brand, theme);
    const tint = alpha(accent, isDark ? 0.2 : 0.1);
    const tintBorder = alpha(accent, isDark ? 0.38 : 0.24);
    const tintColor = isDark ? theme.palette.common.white : accent;
    return (
      <LogoMark
        name={brand.partnerName}
        src={brand.src}
        size={size}
        framed
        initials={brand.initials}
        tint={tint}
        tintColor={tintColor}
        tintBorder={tintBorder}
        surface={brand.src ? theme.palette.common.white : undefined}
      />
    );
  }

  const isTool = AGENT_TOOL_CHECKS.has(entry?.name);
  const toneColor = isTool
    ? theme.palette.secondary.main
    : theme.palette.primary.main;
  const iconName = CHECK_ICONS[entry?.name] || "guardrails";

  return (
    <Box
      aria-hidden
      sx={{
        width: size,
        height: size,
        flexShrink: 0,
        borderRadius: size >= 36 ? 1.5 : 1,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        bgcolor: alpha(toneColor, theme.palette.mode === "dark" ? 0.18 : 0.09),
        border: "1px solid",
        borderColor: alpha(
          toneColor,
          theme.palette.mode === "dark" ? 0.34 : 0.2,
        ),
        color: toneColor,
      }}
    >
      <GatewayIcon name={iconName} size={Math.round(size * 0.5)} />
    </Box>
  );
}

CheckAvatar.propTypes = {
  entry: PropTypes.object.isRequired,
  size: PropTypes.number,
};

const STAGE_STATUS_ROLE = {
  secondary: "discovery",
  warning: "warning",
  info: "info",
  error: "danger",
  success: "success",
};

function StagePill({ entry }) {
  const theme = useTheme();
  const meta = stageMetaFor(entry);
  const isDark = theme.palette.mode === "dark";
  const statusRole = STAGE_STATUS_ROLE[meta.tone] || "info";
  const statusTokens = theme.palette.status?.[statusRole];
  const paletteColor =
    theme.palette[meta.tone]?.main || theme.palette.info.main;

  return (
    <Box
      component="span"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        px: 0.9,
        py: 0.2,
        borderRadius: 99,
        fontSize: 11,
        fontWeight: 600,
        lineHeight: 1.4,
        letterSpacing: "0.01em",
        color: statusTokens?.fg || (isDark ? "text.primary" : paletteColor),
        bgcolor: statusTokens?.bg || alpha(paletteColor, isDark ? 0.16 : 0.09),
        border: "1px solid",
        borderColor:
          statusTokens?.border || alpha(paletteColor, isDark ? 0.3 : 0.18),
      }}
    >
      {meta.pill}
    </Box>
  );
}

StagePill.propTypes = {
  entry: PropTypes.object.isRequired,
};

function CheckCatalogCard({ entry, onSelect }) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const brand = brandForEntry(entry);
  const stage = stageMetaFor(entry);
  const isFirstParty = entry.kind === "futureagi";
  const isByok = requiresByokCredentials(entry);

  return (
    <ButtonBase
      onClick={() => onSelect(entry)}
      data-testid={`check-card-${entry.name}`}
      sx={{
        width: "100%",
        height: "100%",
        textAlign: "left",
        display: "flex",
        flexDirection: "column",
        alignItems: "stretch",
        justifyContent: "space-between",
        gap: 1.25,
        p: 1.75,
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: isFirstParty
          ? alpha(theme.palette.primary.main, isDark ? 0.45 : 0.32)
          : "divider",
        bgcolor: isFirstParty
          ? alpha(theme.palette.primary.main, isDark ? 0.08 : 0.03)
          : "background.paper",
        transition:
          "border-color 150ms ease, background-color 150ms ease, box-shadow 150ms ease, transform 150ms ease",
        "&:hover": {
          borderColor: "primary.main",
          bgcolor: alpha(theme.palette.primary.main, isDark ? 0.1 : 0.035),
          boxShadow: isDark
            ? `0 0 0 1px ${alpha(theme.palette.primary.main, 0.35)}`
            : `0 4px 14px ${alpha(theme.palette.primary.main, 0.1)}`,
          "& .check-card-arrow": {
            opacity: 1,
            transform: "translateX(2px)",
          },
        },
        "&:focus-visible": {
          outline: `2px solid ${theme.palette.primary.main}`,
          outlineOffset: 1,
        },
      }}
    >
      <Box
        sx={{ display: "flex", flexDirection: "column", gap: 1, width: "100%" }}
      >
        <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1.25 }}>
          <CheckAvatar entry={entry} size={34} />
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 0.75,
                minWidth: 0,
              }}
            >
              <Typography
                variant="subtitle2"
                color="text.primary"
                sx={{
                  fontWeight: 600,
                  fontSize: 13.5,
                  lineHeight: 1.3,
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                {entry.label}
              </Typography>
            </Box>
            {brand && (
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{
                  display: "block",
                  fontSize: 11.5,
                  lineHeight: 1.3,
                  mt: 0.15,
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                {brand.partnerName}
              </Typography>
            )}
          </Box>
          <Box
            className="check-card-arrow"
            aria-hidden
            sx={{
              color: "primary.main",
              opacity: 0.35,
              transition: "opacity 150ms ease, transform 150ms ease",
              mt: 0.25,
            }}
          >
            <GatewayIcon name="arrowRight" size={14} />
          </Box>
        </Box>

        <Typography
          variant="body2"
          color="text.secondary"
          sx={{
            fontSize: 12.5,
            lineHeight: 1.45,
            display: "-webkit-box",
            WebkitLineClamp: 2,
            WebkitBoxOrient: "vertical",
            overflow: "hidden",
          }}
        >
          {entry.description}
        </Typography>
      </Box>

      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          flexWrap: "wrap",
          gap: 0.75,
          pt: 0.25,
          width: "100%",
        }}
      >
        <StagePill entry={entry} />
        {isFirstParty && (
          <Box
            component="span"
            data-testid="first-party-badge"
            sx={{
              display: "inline-flex",
              alignItems: "center",
              px: 0.9,
              py: 0.2,
              borderRadius: 99,
              fontSize: 11,
              fontWeight: 600,
              lineHeight: 1.4,
              color:
                theme.palette.status?.discovery?.fg ||
                (isDark ? "text.primary" : "primary.dark"),
              border: "1px solid",
              borderColor: theme.palette.status?.discovery?.border || "divider",
              bgcolor: theme.palette.status?.discovery?.bg || "action.selected",
            }}
          >
            First-party
          </Box>
        )}
        {isByok && !isFirstParty && (
          <Box
            component="span"
            sx={{
              display: "inline-flex",
              alignItems: "center",
              px: 0.85,
              py: 0.2,
              borderRadius: 99,
              fontSize: 11,
              fontWeight: 500,
              lineHeight: 1.4,
              color: "text.secondary",
              bgcolor: isDark
                ? alpha(theme.palette.common.white, 0.06)
                : alpha(theme.palette.grey[500], 0.1),
            }}
          >
            BYOK
          </Box>
        )}
        {stage.note && (
          <Typography
            component="span"
            variant="caption"
            color="text.secondary"
            sx={{ fontSize: 11, ml: "auto" }}
          >
            {stage.note}
          </Typography>
        )}
      </Box>
    </ButtonBase>
  );
}

CheckCatalogCard.propTypes = {
  entry: PropTypes.object.isRequired,
  onSelect: PropTypes.func.isRequired,
};

function RailItem({ active, icon, label, count, highlight = false, onClick }) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const activeAccent =
    theme.palette.status?.discovery?.fg ||
    (isDark ? "text.primary" : "primary.dark");
  const activeCountBg = isDark
    ? theme.palette.status?.discovery?.bg ||
      alpha(theme.palette.primary.main, 0.22)
    : alpha(theme.palette.primary.main, 0.14);

  return (
    <ButtonBase
      onClick={onClick}
      aria-pressed={active}
      sx={{
        width: "100%",
        display: "flex",
        alignItems: "center",
        gap: 1,
        px: 1.1,
        py: 0.75,
        borderRadius: 1,
        textAlign: "left",
        transition: "background-color 120ms ease, color 120ms ease",
        bgcolor: active
          ? alpha(theme.palette.primary.main, isDark ? 0.18 : 0.1)
          : "transparent",
        color: active ? activeAccent : "text.primary",
        "&:hover": {
          bgcolor: active
            ? alpha(theme.palette.primary.main, isDark ? 0.22 : 0.13)
            : isDark
              ? alpha(theme.palette.common.white, 0.05)
              : alpha(theme.palette.grey[500], 0.08),
        },
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          flexShrink: 0,
          color: active || highlight ? activeAccent : "text.secondary",
        }}
      >
        {icon}
      </Box>
      <Typography
        variant="body2"
        sx={{
          flex: 1,
          minWidth: 0,
          fontSize: 12.5,
          fontWeight: active ? 600 : highlight ? 600 : 500,
          color: active ? activeAccent : "text.primary",
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        {label}
      </Typography>
      <Box
        component="span"
        data-testid={active ? "rail-count-active" : "rail-count"}
        sx={{
          px: 0.75,
          py: 0.1,
          minWidth: 22,
          textAlign: "center",
          borderRadius: 99,
          fontSize: 11,
          fontWeight: 600,
          lineHeight: 1.45,
          color: active ? activeAccent : "text.secondary",
          bgcolor: active
            ? activeCountBg
            : isDark
              ? alpha(theme.palette.common.white, 0.07)
              : alpha(theme.palette.grey[500], 0.12),
        }}
      >
        {count}
      </Box>
    </ButtonBase>
  );
}

RailItem.propTypes = {
  active: PropTypes.bool.isRequired,
  icon: PropTypes.node.isRequired,
  label: PropTypes.string.isRequired,
  count: PropTypes.number.isRequired,
  highlight: PropTypes.bool,
  onClick: PropTypes.func.isRequired,
};

function ActionSelectorCards({
  checkName,
  value,
  onChange,
  disabled,
  enforced,
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const choices = actionChoices(checkName, value);
  const storedOnly = runsAsLog(checkName, value);

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      <Typography
        id="add-check-action-label"
        variant="subtitle2"
        color="text.primary"
        sx={{ fontWeight: 600, fontSize: 13 }}
      >
        Action on match
      </Typography>
      <Box
        role="radiogroup"
        aria-labelledby="add-check-action-label"
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "1fr",
            sm:
              choices.length === 3
                ? "repeat(3, minmax(0, 1fr))"
                : "repeat(2, minmax(0, 1fr))",
          },
          gap: 1.25,
        }}
      >
        {choices.map((choice, index) => {
          const selected = value === choice.value;
          const toneKey = ACTION_TONE[choice.value] || "primary";
          const accent =
            theme.palette[toneKey]?.main || theme.palette.primary.main;
          const enabledChoices = choices.filter(
            (c) => !disabled && !c.disabled,
          );
          const firstEnabledValue = enabledChoices[0]?.value;
          const tabIndex =
            selected ||
            (!choices.some((c) => c.value === value) &&
              choice.value === firstEnabledValue)
              ? 0
              : -1;

          const handleRadioKeyDown = (event) => {
            if (disabled || enabledChoices.length === 0) return;
            const currentPos = enabledChoices.findIndex(
              (c) => c.value === choice.value,
            );
            if (currentPos < 0) return;
            let nextPos = null;
            if (event.key === "ArrowRight" || event.key === "ArrowDown") {
              nextPos = (currentPos + 1) % enabledChoices.length;
            } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
              nextPos =
                (currentPos - 1 + enabledChoices.length) %
                enabledChoices.length;
            } else if (event.key === "Home") {
              nextPos = 0;
            } else if (event.key === "End") {
              nextPos = enabledChoices.length - 1;
            }
            if (nextPos === null) return;
            event.preventDefault();
            const targetChoice = enabledChoices[nextPos];
            onChange(targetChoice.value);
            const group = event.currentTarget.parentElement;
            const targetBtn = group?.querySelector(
              `[data-action-radio="${targetChoice.value}"]`,
            );
            targetBtn?.focus();
          };

          return (
            <ButtonBase
              key={choice.value}
              data-action-radio={choice.value}
              role="radio"
              aria-checked={selected}
              aria-label={choice.label}
              tabIndex={choice.disabled || disabled ? -1 : tabIndex}
              disabled={disabled || choice.disabled}
              onClick={() => onChange(choice.value)}
              onKeyDown={handleRadioKeyDown}
              sx={{
                p: 1.5,
                borderRadius: 1.25,
                border: "1px solid",
                borderColor: selected ? accent : "divider",
                bgcolor: selected
                  ? alpha(accent, isDark ? 0.15 : 0.06)
                  : "background.paper",
                boxShadow: selected
                  ? `0 0 0 1px ${alpha(accent, isDark ? 0.45 : 0.3)}`
                  : "none",
                textAlign: "left",
                display: "flex",
                flexDirection: "column",
                alignItems: "flex-start",
                justifyContent: "flex-start",
                gap: 0.5,
                opacity: disabled || choice.disabled ? 0.55 : 1,
                transition:
                  "border-color 140ms ease, background-color 140ms ease, box-shadow 140ms ease",
                "&:hover": {
                  borderColor: selected ? accent : theme.palette.text.secondary,
                },
              }}
            >
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 1,
                  width: "100%",
                }}
              >
                <Box
                  aria-hidden
                  sx={{
                    width: 14,
                    height: 14,
                    borderRadius: "50%",
                    border: "2px solid",
                    borderColor: selected ? accent : "text.disabled",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    flexShrink: 0,
                  }}
                >
                  {selected && (
                    <Box
                      sx={{
                        width: 6,
                        height: 6,
                        borderRadius: "50%",
                        bgcolor: accent,
                      }}
                    />
                  )}
                </Box>
                <Typography
                  variant="subtitle2"
                  color="text.primary"
                  sx={{ fontWeight: 600, fontSize: 13 }}
                >
                  {choice.label}
                </Typography>
              </Box>
              {!choice.disabled && (
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ fontSize: 11.5, lineHeight: 1.4, pl: 2.75 }}
                >
                  {actionHelp(choice.value, { enforced })}
                </Typography>
              )}
            </ButtonBase>
          );
        })}
      </Box>
      {storedOnly && (
        <Typography variant="caption" color="warning.main">
          {RUNS_AS_LOG}
        </Typography>
      )}
    </Box>
  );
}

ActionSelectorCards.propTypes = {
  checkName: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
  enforced: PropTypes.bool,
};

/**
 * Two-step guardrail catalog & configuration modal:
 * Step 1: 2-column master-detail picker with instant search, category &
 *         15-partner rail, and airy 2-column check cards.
 * Step 2: Focused configuration view with Back breadcrumb, Action radio cards,
 *         threshold slider, and check/BYOK settings when `onSave` is provided.
 *         Standalone callers that pass only `onPick` receive the picked entry.
 */
export default function AddCheckDialog({
  open,
  onClose,
  onPick,
  onSave,
  configured,
  asMap = false,
  canEdit = true,
  enforced = true,
  allowTry = false,
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const isMobile = useMediaQuery(theme.breakpoints.down("sm"));

  const [query, setQuery] = useState("");
  const [activeFilter, setActiveFilter] = useState("all");
  const [selectedEntry, setSelectedEntry] = useState(null);
  const [values, setValues] = useState(null);
  const [busy, setBusy] = useState(false);
  const [errorMsg, setErrorMsg] = useState(null);
  const saving = useRef(false);

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setActiveFilter("all");
    setSelectedEntry(null);
    setValues(null);
    setBusy(false);
    setErrorMsg(null);
    saving.current = false;
  }, [open]);

  const unconfigured = useMemo(
    () => OFFERED_CATALOG.filter((entry) => !configured.has(entry.name)),
    [configured],
  );

  const searchFiltered = useMemo(
    () => unconfigured.filter((entry) => matchesCatalogSearch(entry, query)),
    [unconfigured, query],
  );

  // All 15 third-party partners in catalog order for the left rail.
  const partnerEntries = useMemo(
    () =>
      OFFERED_CATALOG.filter(
        (entry) =>
          entry.kind === "partner" && !AGENT_TOOL_CHECKS.has(entry.name),
      ),
    [],
  );

  const categoryCounts = useMemo(() => {
    const counts = { all: searchFiltered.length };
    CATEGORY_GROUPS.forEach((group) => {
      counts[group.id] = searchFiltered.filter(group.match).length;
    });
    return counts;
  }, [searchFiltered]);

  const visibleGroups = useMemo(() => {
    if (activeFilter.startsWith("partner:")) {
      const targetName = activeFilter.slice("partner:".length);
      const matched = searchFiltered.filter((e) => e.name === targetName);
      if (matched.length === 0) return [];
      const brand = brandForEntry(matched[0]);
      return [
        {
          id: activeFilter,
          sectionTitle: brand?.partnerName || matched[0].label,
          entries: matched,
        },
      ];
    }

    const groupsToShow =
      activeFilter === "all"
        ? CATEGORY_GROUPS
        : CATEGORY_GROUPS.filter((g) => g.id === activeFilter);

    return groupsToShow
      .map((group) => ({
        ...group,
        entries: searchFiltered.filter(group.match),
      }))
      .filter((group) => group.entries.length > 0);
  }, [activeFilter, searchFiltered]);

  const close = () => {
    if (busy) return;
    setQuery("");
    setActiveFilter("all");
    setSelectedEntry(null);
    setValues(null);
    setErrorMsg(null);
    onClose();
  };

  const handleSearchChange = (event) => {
    const next = event.target.value;
    setQuery(next);
    if (next.trim() && activeFilter !== "all") {
      setActiveFilter("all");
    }
  };

  const handleSelectEntry = (entry) => {
    if (!onSave) {
      setQuery("");
      onPick(entry);
      return;
    }
    setSelectedEntry(entry);
    setValues(
      formValuesFor(
        entry,
        null,
        (check) => storedActionOf(check, { asMap }),
        asMap ? 0 : 0.8,
      ),
    );
    setErrorMsg(null);
    setBusy(false);
    saving.current = false;
  };

  const handleBackToCatalog = () => {
    if (busy) return;
    setSelectedEntry(null);
    setValues(null);
    setErrorMsg(null);
  };

  const submit = (intent) => {
    if (!selectedEntry || !values || saving.current || !canEdit || !onSave) {
      return;
    }
    saving.current = true;
    setBusy(true);
    setErrorMsg(null);
    Promise.resolve()
      .then(() => onSave(selectedEntry, values, intent))
      .then(() => {
        saving.current = false;
        setBusy(false);
        onClose();
      })
      .catch((err) => {
        setErrorMsg(
          isSavedButNotApplied(err)
            ? err.message
            : saveErrorMessage(err, "Could not add this check."),
        );
        saving.current = false;
        setBusy(false);
      });
  };

  const inConfigureStep = Boolean(selectedEntry && values);
  const complete = inConfigureStep
    ? formIsComplete(selectedEntry, values)
    : false;
  const missingReason =
    inConfigureStep && !complete
      ? incompleteReason(selectedEntry, values)
      : null;
  const hasSample = inConfigureStep
    ? Boolean(exampleForCheck(selectedEntry.name))
    : false;
  const selectedStage = selectedEntry?.stage || "request";
  const selectedCategory = selectedEntry
    ? categoryForEntry(selectedEntry)
    : null;
  const selectedStageMeta = selectedEntry ? stageMetaFor(selectedEntry) : null;
  const selectedByok = selectedEntry
    ? requiresByokCredentials(selectedEntry)
    : false;
  const showThreshold =
    inConfigureStep &&
    !selectedEntry.hideConfidence &&
    !scoresOneOnMatch(selectedEntry.name, null);
  const selectedFields = selectedEntry?.fields || [];

  const updateValues = (patch) => setValues((prev) => ({ ...prev, ...patch }));
  const updateField = (key, val) =>
    setValues((prev) => ({
      ...prev,
      fields: { ...prev.fields, [key]: val },
    }));

  const railBg = isDark
    ? alpha(theme.palette.common.white, 0.02)
    : alpha(theme.palette.grey[500], 0.035);

  return (
    <ClosableDialog
      open={open}
      onClose={close}
      fullWidth
      maxWidth="md"
      fullScreen={isMobile}
      aria-labelledby="guardrail-add-check-title"
      PaperProps={{
        sx: {
          height: { xs: "100dvh", sm: "min(680px, 85vh)" },
          maxHeight: { xs: "100dvh", sm: "min(680px, 85vh)" },
          borderRadius: { xs: 0, sm: 2 },
          border: { xs: "none", sm: "1px solid" },
          borderColor: "divider",
          display: "flex",
          flexDirection: "column",
          overflow: "hidden",
          backgroundImage: "none",
        },
      }}
    >
      {/* STICKY HEADER */}
      {!inConfigureStep ? (
        <Box
          sx={{
            px: { xs: 2, sm: 2.5 },
            pt: { xs: 1.75, sm: 2 },
            pb: 1.5,
            borderBottom: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            flexShrink: 0,
            display: "flex",
            flexDirection: "column",
            gap: 1.5,
          }}
        >
          <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1.25 }}>
            <Box
              aria-hidden
              sx={{
                width: 34,
                height: 34,
                borderRadius: 1.25,
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                bgcolor: alpha(theme.palette.primary.main, isDark ? 0.2 : 0.1),
                color: "primary.main",
                flexShrink: 0,
                mt: 0.15,
              }}
            >
              <GatewayIcon name="guardrails" size={18} />
            </Box>
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <DialogTitle
                id="guardrail-add-check-title"
                sx={{
                  p: 0,
                  fontSize: 16,
                  fontWeight: 600,
                  lineHeight: 1.3,
                  color: "text.primary",
                }}
              >
                Add a check
              </DialogTitle>
              <Typography
                variant="body2"
                color="text.secondary"
                sx={{ fontSize: 12.5, mt: 0.25 }}
              >
                Choose from Future AGI Protect, built-in gateway checks, agent
                security, or 15 third-party guardrail providers.
              </Typography>
            </Box>
          </Box>

          <FormSearchField
            size="small"
            fullWidth
            placeholder="Search 16 providers & guardrail checks…"
            searchQuery={query}
            onChange={handleSearchChange}
            inputProps={{ "aria-label": "Search checks" }}
            autoFocus={!isMobile}
            InputProps={{
              endAdornment: query ? (
                <InputAdornment position="end">
                  <IconButton
                    size="small"
                    aria-label="Clear search"
                    onClick={() => setQuery("")}
                    edge="end"
                  >
                    <GatewayIcon name="close" size={14} />
                  </IconButton>
                </InputAdornment>
              ) : (
                <InputAdornment position="end">
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ fontSize: 11.5, fontWeight: 500 }}
                  >
                    {unconfigured.length} available
                  </Typography>
                </InputAdornment>
              ),
            }}
          />

          {/* Mobile horizontal scrollable filter pills (0px overflow) */}
          {isMobile && (
            <Box
              role="tablist"
              aria-label="Check categories"
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 0.75,
                overflowX: "auto",
                maxWidth: "100%",
                pb: 0.25,
                scrollbarWidth: "none",
                "&::-webkit-scrollbar": { display: "none" },
              }}
            >
              {[
                { id: "all", label: `All (${categoryCounts.all})` },
                ...CATEGORY_GROUPS.map((group) => ({
                  id: group.id,
                  label: `${group.shortLabel || group.label} (${categoryCounts[group.id] || 0})`,
                })),
              ].map((tabItem, idx, allTabs) => {
                const isSelected = activeFilter === tabItem.id;
                const handleTabKeyDown = (event) => {
                  let nextIdx = null;
                  if (event.key === "ArrowRight") {
                    nextIdx = (idx + 1) % allTabs.length;
                  } else if (event.key === "ArrowLeft") {
                    nextIdx = (idx - 1 + allTabs.length) % allTabs.length;
                  } else if (event.key === "Home") {
                    nextIdx = 0;
                  } else if (event.key === "End") {
                    nextIdx = allTabs.length - 1;
                  }
                  if (nextIdx === null) return;
                  event.preventDefault();
                  const target = allTabs[nextIdx];
                  setActiveFilter(target.id);
                  const tablist = event.currentTarget.parentElement;
                  const targetEl = tablist?.querySelector(
                    `[data-category-tab="${target.id}"]`,
                  );
                  targetEl?.focus();
                };
                return (
                  <Chip
                    key={tabItem.id}
                    data-category-tab={tabItem.id}
                    role="tab"
                    aria-selected={isSelected}
                    tabIndex={isSelected ? 0 : -1}
                    size="small"
                    clickable
                    label={tabItem.label}
                    color={isSelected ? "primary" : "default"}
                    variant={isSelected ? "filled" : "outlined"}
                    onClick={() => setActiveFilter(tabItem.id)}
                    onKeyDown={handleTabKeyDown}
                    sx={{ flexShrink: 0 }}
                  />
                );
              })}
            </Box>
          )}
        </Box>
      ) : (
        <Box
          sx={{
            px: { xs: 2, sm: 2.5 },
            pt: 1.5,
            pb: 1.75,
            borderBottom: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            flexShrink: 0,
            display: "flex",
            flexDirection: "column",
            gap: 1.25,
          }}
        >
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            <Button
              size="small"
              color="inherit"
              onClick={handleBackToCatalog}
              disabled={busy}
              startIcon={<GatewayIcon name="back" size={14} />}
              sx={{
                px: 1,
                py: 0.35,
                color: "text.secondary",
                "&:hover": { color: "text.primary" },
              }}
            >
              Back to catalog
            </Button>
          </Box>

          <Box sx={{ display: "flex", alignItems: "center", gap: 1.5 }}>
            <CheckAvatar entry={selectedEntry} size={40} />
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <DialogTitle
                id="guardrail-add-check-title"
                sx={{
                  p: 0,
                  fontSize: 16,
                  fontWeight: 600,
                  lineHeight: 1.3,
                  color: "text.primary",
                }}
              >
                {selectedEntry.label}
              </DialogTitle>
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  flexWrap: "wrap",
                  gap: 0.75,
                  mt: 0.4,
                }}
              >
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ fontSize: 12, fontWeight: 500 }}
                >
                  {brandForEntry(selectedEntry)?.partnerName ||
                    selectedCategory?.label}
                </Typography>
                <Typography variant="caption" color="text.disabled">
                  ·
                </Typography>
                <StagePill entry={selectedEntry} />
                {selectedByok && (
                  <Box
                    component="span"
                    sx={{
                      px: 0.85,
                      py: 0.15,
                      borderRadius: 99,
                      fontSize: 11,
                      fontWeight: 500,
                      color: "text.secondary",
                      bgcolor: isDark
                        ? alpha(theme.palette.common.white, 0.07)
                        : alpha(theme.palette.grey[500], 0.1),
                    }}
                  >
                    BYOK credentials
                  </Box>
                )}
              </Box>
            </Box>
          </Box>
        </Box>
      )}

      {/* INDEPENDENTLY SCROLLABLE INTERIOR */}
      {!inConfigureStep ? (
        <Box
          sx={{
            flex: 1,
            minHeight: 0,
            display: "flex",
            overflow: "hidden",
          }}
        >
          {/* Left Category & Provider Rail (Desktop) */}
          {!isMobile && (
            <Box
              component="nav"
              aria-label="Check categories and providers"
              sx={{
                width: 224,
                flexShrink: 0,
                borderRight: "1px solid",
                borderColor: "divider",
                bgcolor: railBg,
                overflowY: "auto",
                p: 1.25,
                display: "flex",
                flexDirection: "column",
                gap: 0.5,
              }}
            >
              <Typography
                variant="overline"
                color="text.secondary"
                sx={{
                  px: 1,
                  pt: 0.25,
                  pb: 0.5,
                  fontSize: 10.5,
                  fontWeight: 600,
                  letterSpacing: "0.08em",
                  lineHeight: 1.2,
                }}
              >
                Categories
              </Typography>

              <RailItem
                active={activeFilter === "all"}
                icon={<GatewayIcon name="overview" size={15} />}
                label="All checks"
                count={categoryCounts.all}
                onClick={() => setActiveFilter("all")}
              />

              {CATEGORY_GROUPS.map((group) => (
                <RailItem
                  key={group.id}
                  active={activeFilter === group.id}
                  highlight={group.id === "futureagi"}
                  icon={
                    group.id === "futureagi" ? (
                      <LogoMark
                        name="Future AGI"
                        src="/logo/logo_single.svg"
                        size={16}
                        initials="FA"
                      />
                    ) : (
                      <GatewayIcon name={group.icon} size={15} />
                    )
                  }
                  label={group.label}
                  count={categoryCounts[group.id] || 0}
                  onClick={() => setActiveFilter(group.id)}
                />
              ))}

              <Divider sx={{ my: 1 }} />

              <Typography
                variant="overline"
                color="text.secondary"
                sx={{
                  px: 1,
                  pt: 0.25,
                  pb: 0.5,
                  fontSize: 10.5,
                  fontWeight: 600,
                  letterSpacing: "0.08em",
                  lineHeight: 1.2,
                }}
              >
                Third-Party Partners ({partnerEntries.length})
              </Typography>

              <Box sx={{ display: "flex", flexDirection: "column", gap: 0.25 }}>
                {partnerEntries.map((entry) => {
                  const brand = brandForEntry(entry);
                  const brandAccent = brand
                    ? resolveBrandAccent(brand, theme)
                    : undefined;
                  const isConfigured = configured.has(entry.name);
                  const availableCount = isConfigured ? 0 : 1;
                  const filterKey = `partner:${entry.name}`;
                  return (
                    <RailItem
                      key={entry.name}
                      active={activeFilter === filterKey}
                      icon={
                        <LogoMark
                          name={brand?.partnerName || entry.label}
                          src={brand?.src}
                          size={18}
                          framed={Boolean(brand?.src)}
                          surface={
                            brand?.src ? theme.palette.common.white : undefined
                          }
                          initials={brand?.initials}
                          tint={
                            brandAccent
                              ? alpha(brandAccent, isDark ? 0.22 : 0.12)
                              : undefined
                          }
                          tintColor={
                            brandAccent
                              ? isDark
                                ? theme.palette.common.white
                                : brandAccent
                              : undefined
                          }
                        />
                      }
                      label={brand?.partnerName || entry.label}
                      count={availableCount}
                      onClick={() => setActiveFilter(filterKey)}
                    />
                  );
                })}
              </Box>
            </Box>
          )}

          {/* Right Card Grid Pane */}
          <Box
            sx={{
              flex: 1,
              minWidth: 0,
              overflowY: "auto",
              px: { xs: 2, sm: 2.5 },
              py: 2,
              display: "flex",
              flexDirection: "column",
              gap: 2.5,
            }}
          >
            {visibleGroups.length === 0 ? (
              <Box
                sx={{
                  flex: 1,
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  py: 4,
                }}
              >
                <GatewayEmptyState
                  variant="no-results"
                  title={
                    query
                      ? "No check matches"
                      : activeFilter !== "all"
                        ? "No available checks in this category"
                        : "Every check is already added"
                  }
                  description={
                    query
                      ? "Try a different provider, check name, or clear your search."
                      : activeFilter !== "all"
                        ? "All checks in this group are already configured on your gateway."
                        : "Open an existing rule from the table to edit its settings."
                  }
                  onAction={
                    query
                      ? () => setQuery("")
                      : activeFilter !== "all"
                        ? () => setActiveFilter("all")
                        : undefined
                  }
                  actionLabel={query ? "Clear search" : "Show all checks"}
                />
              </Box>
            ) : (
              visibleGroups.map((group) => (
                <Box
                  key={group.id}
                  component="section"
                  aria-label={group.sectionTitle}
                  sx={{ display: "flex", flexDirection: "column", gap: 1.25 }}
                >
                  <Box
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      gap: 1,
                    }}
                  >
                    <Typography
                      variant="subtitle2"
                      color="text.secondary"
                      sx={{
                        fontSize: 12,
                        fontWeight: 600,
                        letterSpacing: "0.02em",
                      }}
                    >
                      {group.sectionTitle}
                    </Typography>
                    <Box
                      component="span"
                      data-testid={`group-count-${group.id}`}
                      sx={{
                        px: 0.75,
                        py: 0.1,
                        borderRadius: 99,
                        fontSize: 11,
                        fontWeight: 600,
                        color: "text.secondary",
                        bgcolor: isDark
                          ? alpha(theme.palette.common.white, 0.07)
                          : alpha(theme.palette.grey[500], 0.12),
                      }}
                    >
                      {group.entries.length}
                    </Box>
                    {group.badge && (
                      <Box
                        component="span"
                        data-testid={`group-badge-${group.id}`}
                        sx={{
                          px: 0.9,
                          py: 0.15,
                          borderRadius: 99,
                          fontSize: 11,
                          fontWeight: 600,
                          color:
                            theme.palette.status?.discovery?.fg ||
                            (isDark ? "text.primary" : "primary.dark"),
                          border: "1px solid",
                          borderColor:
                            theme.palette.status?.discovery?.border ||
                            "divider",
                          bgcolor:
                            theme.palette.status?.discovery?.bg ||
                            "action.selected",
                        }}
                      >
                        {group.badge}
                      </Box>
                    )}
                  </Box>

                  <Box
                    sx={{
                      display: "grid",
                      gridTemplateColumns: {
                        xs: "1fr",
                        sm: "repeat(2, minmax(0, 1fr))",
                      },
                      gap: 1.5,
                    }}
                  >
                    {group.entries.map((entry) => (
                      <CheckCatalogCard
                        key={entry.name}
                        entry={entry}
                        onSelect={handleSelectEntry}
                      />
                    ))}
                  </Box>
                </Box>
              ))
            )}
          </Box>
        </Box>
      ) : (
        /* STEP 2 / CONFIGURE VIEW INTERIOR */
        <Box
          sx={{
            flex: 1,
            minHeight: 0,
            overflowY: "auto",
            px: { xs: 2, sm: 3 },
            py: 2.5,
          }}
        >
          <Box
            sx={{
              maxWidth: 680,
              mx: "auto",
              display: "flex",
              flexDirection: "column",
              gap: 2.5,
            }}
          >
            {/* Description + stage summary banner */}
            <Box
              sx={{
                p: 1.75,
                borderRadius: 1.5,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: railBg,
                display: "flex",
                flexDirection: "column",
                gap: 0.5,
              }}
            >
              <Typography
                variant="body2"
                color="text.primary"
                sx={{ fontWeight: 500, fontSize: 13.5 }}
              >
                {selectedEntry.description}
              </Typography>
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ fontSize: 12 }}
              >
                {
                  (enforced ? STAGE_EXPLANATION : STAGE_EXPLANATION_OFF)[
                    selectedStage
                  ]
                }
              </Typography>
            </Box>

            {!enforced && (
              <Alert severity="warning">{GUARDRAILS_OFF_BANNER}</Alert>
            )}

            {/* Rule enabled toggle + Stage info row */}
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                flexWrap: "wrap",
                gap: 1.5,
                px: 1.75,
                py: 1.25,
                borderRadius: 1.25,
                border: "1px solid",
                borderColor: "divider",
              }}
            >
              <Box sx={{ display: "flex", alignItems: "center", gap: 1.25 }}>
                <FormControlLabel
                  sx={{ m: 0, gap: 1 }}
                  control={
                    <Switch
                      size="small"
                      checked={values.enabled}
                      disabled={busy || !canEdit}
                      onChange={(event) =>
                        updateValues({ enabled: event.target.checked })
                      }
                    />
                  }
                  label={
                    <Typography
                      variant="body2"
                      color="text.primary"
                      sx={{ fontWeight: 600, fontSize: 13 }}
                    >
                      {enforced
                        ? values.enabled
                          ? "Enabled immediately"
                          : "Disabled"
                        : values.enabled
                          ? "On in draft"
                          : "Off in draft"}
                    </Typography>
                  }
                />
                {!enforced && (
                  <Box component="span" title={GUARDRAILS_OFF_REASON}>
                    <GatewayStatusChip
                      tone="neutral"
                      label={NOT_ENFORCED_STATUS}
                      showIcon={false}
                    />
                  </Box>
                )}
              </Box>
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ fontSize: 12, fontWeight: 500 }}
              >
                Stage: {selectedStageMeta?.longLabel}
              </Typography>
            </Box>

            {/* Action segmented / radio cards */}
            <ActionSelectorCards
              checkName={selectedEntry.name}
              value={values.action}
              onChange={(action) => updateValues({ action })}
              disabled={busy || !canEdit}
              enforced={enforced}
            />

            {/* Match threshold slider */}
            {showThreshold && (
              <Box
                sx={{
                  p: 1.75,
                  borderRadius: 1.25,
                  border: "1px solid",
                  borderColor: "divider",
                  display: "flex",
                  flexDirection: "column",
                  gap: 0.75,
                }}
              >
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                  }}
                >
                  <Typography
                    id="guardrail-threshold-label"
                    variant="subtitle2"
                    color="text.primary"
                    sx={{ fontWeight: 600, fontSize: 13 }}
                  >
                    Match threshold
                  </Typography>
                  <Box
                    component="span"
                    sx={{
                      px: 1,
                      py: 0.2,
                      borderRadius: 99,
                      fontSize: 12,
                      fontWeight: 600,
                      color:
                        theme.palette.status?.discovery?.fg ||
                        (isDark ? "text.primary" : "primary.dark"),
                      bgcolor: alpha(
                        theme.palette.primary.main,
                        isDark ? 0.18 : 0.1,
                      ),
                    }}
                  >
                    {thresholdText(Number(values.threshold))}
                  </Box>
                </Box>
                <Slider
                  size="small"
                  aria-labelledby="guardrail-threshold-label"
                  value={Number(values.threshold)}
                  min={0}
                  max={1}
                  step={0.05}
                  disabled={busy || !canEdit}
                  onChange={(_, threshold) => updateValues({ threshold })}
                  valueLabelDisplay="auto"
                />
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ fontSize: 11.5 }}
                >
                  A match scoring at or below this threshold is ignored.
                </Typography>
              </Box>
            )}

            {/* Provider / Check fields */}
            {selectedFields.length > 0 && (
              <Box
                sx={{
                  p: 2,
                  borderRadius: 1.5,
                  border: "1px solid",
                  borderColor: "divider",
                  display: "flex",
                  flexDirection: "column",
                  gap: 2,
                }}
              >
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 1,
                  }}
                >
                  <Typography
                    variant="subtitle2"
                    color="text.primary"
                    sx={{ fontWeight: 600, fontSize: 13 }}
                  >
                    {selectedByok
                      ? "Provider credentials & settings"
                      : "Check settings"}
                  </Typography>
                  {selectedByok && (
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      sx={{ fontSize: 11.5 }}
                    >
                      Encrypted at rest (BYOK)
                    </Typography>
                  )}
                </Box>
                {selectedFields.map((field) => (
                  <CheckField
                    key={field.key}
                    checkName={selectedEntry?.name}
                    field={field}
                    value={values.fields?.[field.key]}
                    stored={Boolean(values.storedSecrets?.[field.key])}
                    disabled={busy || !canEdit}
                    onChange={(val) => updateField(field.key, val)}
                  />
                ))}
              </Box>
            )}

            {errorMsg && <Alert severity="warning">{errorMsg}</Alert>}
          </Box>
        </Box>
      )}

      {/* STICKY FOOTER */}
      <Box
        sx={{
          px: { xs: 2, sm: 2.5 },
          py: 1.5,
          borderTop: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
          flexShrink: 0,
          display: "flex",
          alignItems: "center",
          gap: 1.25,
          flexWrap: "wrap",
        }}
      >
        {!inConfigureStep ? (
          <>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ flex: 1, minWidth: 160, fontSize: 12 }}
            >
              {unconfigured.length > 0
                ? `${unconfigured.length} check${unconfigured.length === 1 ? "" : "s"} ready to add · ${configured.size} configured`
                : `${configured.size} checks configured`}
            </Typography>
            <Button onClick={close} color="inherit" size="small">
              Cancel
            </Button>
          </>
        ) : (
          <>
            <Box sx={{ flex: 1, minWidth: 0 }}>
              {missingReason && (
                <Typography
                  variant="caption"
                  color="text.secondary"
                  role="status"
                  sx={{ fontSize: 12 }}
                >
                  {missingReason}
                </Typography>
              )}
            </Box>
            <Button onClick={close} disabled={busy} color="inherit">
              Cancel
            </Button>
            {allowTry && hasSample && (
              <GatewayAdminOnly allowed={canEdit}>
                <Button
                  variant="outlined"
                  disabled={busy || !complete || !canEdit || !enforced}
                  onClick={() => submit({ tryAfterSave: true })}
                >
                  Save &amp; try
                </Button>
              </GatewayAdminOnly>
            )}
            <GatewayAdminOnly allowed={canEdit}>
              <Button
                variant="contained"
                color="primary"
                disabled={busy || !complete || !canEdit}
                onClick={() => submit()}
              >
                Add check
              </Button>
            </GatewayAdminOnly>
          </>
        )}
      </Box>
    </ClosableDialog>
  );
}

AddCheckDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onPick: PropTypes.func.isRequired,
  onSave: PropTypes.func,
  configured: PropTypes.instanceOf(Set).isRequired,
  asMap: PropTypes.bool,
  canEdit: PropTypes.bool,
  enforced: PropTypes.bool,
  allowTry: PropTypes.bool,
};
