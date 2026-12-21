import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonBase from "@mui/material/ButtonBase";
import DialogTitle from "@mui/material/DialogTitle";
import Divider from "@mui/material/Divider";
import FormControlLabel from "@mui/material/FormControlLabel";
import IconButton from "@mui/material/IconButton";
import InputAdornment from "@mui/material/InputAdornment";
import Slider from "@mui/material/Slider";
import Switch from "@mui/material/Switch";
import Typography from "@mui/material/Typography";
import useMediaQuery from "@mui/material/useMediaQuery";
import { useTheme } from "@mui/material/styles";

import { ClosableDialog } from "src/components/custom-dialog";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import StatusBadge from "src/components/status-badge";
import { CustomTabs } from "src/components/tabs/tabs";
import Tab from "@mui/material/Tab";

import { GatewayEmptyState, LogoMark } from "../../components/frame";
import GatewayAdminOnly from "../../components/GatewayAdminOnly";
import { saveErrorMessage } from "../../hooks/useConfigPatch";
import { isSavedButNotApplied } from "../../providers/hooks/useGatewayConfig";
import { GatewayIcon } from "../../shell/gateway-icons";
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

function CheckAvatar({ entry, size = 34 }) {
  const theme = useTheme();
  const brand = brandForEntry(entry);

  if (brand) {
    return (
      <LogoMark
        name={brand.partnerName}
        src={brand.src}
        size={size}
        framed
        initials={brand.initials}
        surface={brand.src ? theme.palette.common.white : undefined}
      />
    );
  }

  const iconName = CHECK_ICONS[entry?.name] || "guardrails";

  return (
    <Box
      aria-hidden
      sx={{
        width: size,
        height: size,
        flexShrink: 0,
        borderRadius: 1,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        bgcolor: "background.neutral",
        border: "1px solid",
        borderColor: "divider",
        color: "text.secondary",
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
  const meta = stageMetaFor(entry);
  return (
    <StatusBadge
      role={STAGE_STATUS_ROLE[meta.tone] || "info"}
      label={meta.pill}
      size="sm"
      dot={false}
    />
  );
}

StagePill.propTypes = {
  entry: PropTypes.object.isRequired,
};

function CheckCatalogCard({ entry, onSelect }) {
  const theme = useTheme();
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
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        transition: "border-color 150ms ease, background-color 150ms ease",
        "&:hover": {
          borderColor: "text.secondary",
          bgcolor: "action.hover",
          "& .check-card-arrow": {
            opacity: 1,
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
                typography="s1"
                fontWeight="fontWeightMedium"
                color="text.primary"
                noWrap
              >
                {entry.label}
              </Typography>
            </Box>
            {brand && (
              <Typography
                typography="s3"
                color="text.secondary"
                noWrap
                sx={{ display: "block" }}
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
          typography="s3"
          color="text.secondary"
          sx={{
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
          <StatusBadge
            data-testid="first-party-badge"
            role="discovery"
            label="First-party"
            size="sm"
            dot={false}
          />
        )}
        {isByok && !isFirstParty && (
          <StatusBadge role="neutral" label="BYOK" size="sm" dot={false} />
        )}
        {stage.note && (
          <Typography
            component="span"
            typography="s3"
            color="text.secondary"
            sx={{ ml: "auto" }}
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

function RailItem({ active, icon, label, count, onClick }) {
  return (
    <ButtonBase
      onClick={onClick}
      aria-current={active ? "true" : undefined}
      sx={{
        width: "100%",
        display: "flex",
        alignItems: "center",
        gap: 1,
        px: 1,
        py: 0.75,
        borderRadius: 1,
        textAlign: "left",
        bgcolor: active ? "action.selected" : "transparent",
        color: "text.primary",
        "&:hover": { bgcolor: active ? "action.selected" : "action.hover" },
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          flexShrink: 0,
          color: "text.secondary",
        }}
      >
        {icon}
      </Box>
      <Typography
        typography="s1"
        fontWeight={active ? "fontWeightMedium" : "fontWeightRegular"}
        color="text.primary"
        noWrap
        sx={{ flex: 1, minWidth: 0 }}
      >
        {label}
      </Typography>
      <Typography
        component="span"
        typography="s3"
        color="text.secondary"
        data-testid={active ? "rail-count-active" : "rail-count"}
      >
        {count}
      </Typography>
    </ButtonBase>
  );
}

RailItem.propTypes = {
  active: PropTypes.bool.isRequired,
  icon: PropTypes.node.isRequired,
  label: PropTypes.string.isRequired,
  count: PropTypes.number.isRequired,
  onClick: PropTypes.func.isRequired,
};

function ActionSelectorCards({
  checkName,
  value,
  onChange,
  disabled,
  enforced,
}) {
  const choices = actionChoices(checkName, value);
  const storedOnly = runsAsLog(checkName, value);

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      <Typography
        id="add-check-action-label"
        component="h3"
        typography="m3"
        color="text.primary"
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
        {choices.map((choice) => {
          const selected = value === choice.value;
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
                borderRadius: 1,
                border: "1px solid",
                borderColor: selected ? "primary.main" : "divider",
                bgcolor: selected ? "action.selected" : "background.paper",
                textAlign: "left",
                display: "flex",
                flexDirection: "column",
                alignItems: "flex-start",
                justifyContent: "flex-start",
                gap: 0.5,
                opacity: disabled || choice.disabled ? 0.55 : 1,
                transition:
                  "border-color 140ms ease, background-color 140ms ease",
                "&:hover": {
                  borderColor: selected ? "primary.main" : "text.secondary",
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
                    borderColor: selected ? "primary.main" : "text.disabled",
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
                        bgcolor: "primary.main",
                      }}
                    />
                  )}
                </Box>
                <Typography
                  typography="s1"
                  fontWeight="fontWeightMedium"
                  color="text.primary"
                >
                  {choice.label}
                </Typography>
              </Box>
              {!choice.disabled && (
                <Typography
                  typography="s3"
                  color="text.secondary"
                  sx={{ pl: 2.75 }}
                >
                  {actionHelp(choice.value, { enforced })}
                </Typography>
              )}
            </ButtonBase>
          );
        })}
      </Box>
      {storedOnly && <Alert severity="warning">{RUNS_AS_LOG}</Alert>}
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

  // The third-party partners in catalog order for the left rail.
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

  const railBg = "background.neutral";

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
          <Box>
            <DialogTitle
              id="guardrail-add-check-title"
              sx={{ p: 0, typography: "m1", color: "text.primary" }}
            >
              Add a check
            </DialogTitle>
            <Typography
              typography="s3"
              color="text.secondary"
              sx={{ mt: 0.25 }}
            >
              Choose from Future AGI Protect, built-in gateway checks, agent
              security, or {partnerEntries.length} third-party guardrail
              providers.
            </Typography>
          </Box>

          <FormSearchField
            size="small"
            fullWidth
            placeholder="Search providers and checks"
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
              ) : undefined,
            }}
          />

          {/* Mobile horizontal scrollable filter pills (0px overflow) */}
          {isMobile && (
            <CustomTabs
              value={
                activeFilter === "all" ||
                CATEGORY_GROUPS.some((group) => group.id === activeFilter)
                  ? activeFilter
                  : false
              }
              onChange={(_, next) => setActiveFilter(next)}
              variant="scrollable"
              scrollButtons={false}
              aria-label="Check categories"
            >
              <Tab value="all" label="All" />
              {CATEGORY_GROUPS.map((group) => (
                <Tab
                  key={group.id}
                  value={group.id}
                  label={group.shortLabel || group.label}
                />
              ))}
            </CustomTabs>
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
                sx={{ p: 0, typography: "m1", color: "text.primary" }}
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
                <Typography typography="s3" color="text.secondary">
                  {brandForEntry(selectedEntry)?.partnerName ||
                    selectedCategory?.label}
                </Typography>
                <Typography typography="s3" color="text.disabled">
                  ·
                </Typography>
                <StagePill entry={selectedEntry} />
                {selectedByok && (
                  <StatusBadge
                    role="neutral"
                    label="BYOK credentials"
                    size="sm"
                    dot={false}
                  />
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
                component="h3"
                typography="s3"
                fontWeight="fontWeightMedium"
                color="text.secondary"
                sx={{ px: 1, pt: 0.25, pb: 0.5 }}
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
                component="h3"
                typography="s3"
                fontWeight="fontWeightMedium"
                color="text.secondary"
                sx={{ px: 1, pt: 0.25, pb: 0.5 }}
              >
                Third-party partners
              </Typography>

              <Box sx={{ display: "flex", flexDirection: "column", gap: 0.25 }}>
                {partnerEntries.map((entry) => {
                  const brand = brandForEntry(entry);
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
                      component="h3"
                      typography="m3"
                      color="text.primary"
                    >
                      {group.sectionTitle}
                    </Typography>
                    {group.badge && (
                      <StatusBadge
                        data-testid={`group-badge-${group.id}`}
                        role="discovery"
                        label={group.badge}
                        size="sm"
                        dot={false}
                      />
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
            <Box sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
              <Typography typography="s1" color="text.primary">
                {selectedEntry.description}
              </Typography>
              <Typography typography="s3" color="text.secondary">
                {
                  (enforced ? STAGE_EXPLANATION : STAGE_EXPLANATION_OFF)[
                    selectedStage
                  ]
                }
              </Typography>
            </Box>

            <Divider />

            {/* Rule enabled toggle + Stage info row */}
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                flexWrap: "wrap",
                gap: 1.5,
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
                      typography="s1"
                      fontWeight="fontWeightMedium"
                      color="text.primary"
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
              </Box>
              <Typography typography="s3" color="text.secondary">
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
              <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                  }}
                >
                  <Typography
                    id="guardrail-threshold-label"
                    component="h3"
                    typography="m3"
                    color="text.primary"
                  >
                    Match threshold
                  </Typography>
                  <Typography
                    component="span"
                    typography="s1"
                    fontWeight="fontWeightMedium"
                  >
                    {thresholdText(Number(values.threshold))}
                  </Typography>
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
                <Typography typography="s3" color="text.secondary">
                  A match scoring at or below this threshold is ignored.
                </Typography>
              </Box>
            )}

            {/* Provider / Check fields */}
            {selectedFields.length > 0 && (
              <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 1,
                  }}
                >
                  <Typography
                    component="h3"
                    typography="m3"
                    color="text.primary"
                  >
                    {selectedByok
                      ? "Provider credentials and settings"
                      : "Check settings"}
                  </Typography>
                  {selectedByok && (
                    <Typography typography="s3" color="text.secondary">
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
            <Box sx={{ flex: 1 }} />
            <Button onClick={close} color="inherit" size="small">
              Cancel
            </Button>
          </>
        ) : (
          <>
            <Box sx={{ flex: 1, minWidth: 0 }}>
              {missingReason && (
                <Typography
                  typography="s3"
                  color="text.secondary"
                  role="status"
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
