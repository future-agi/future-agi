import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  Checkbox,
  CircularProgress,
  IconButton,
  InputBase,
  MenuItem,
  Popover,
  Skeleton,
  Typography,
} from "@mui/material";
import { useVirtualizer } from "@tanstack/react-virtual";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import ProviderLogo from "src/components/provider-logo";
import { getModelEligibility } from "src/sections/develop-detail/Common/modelAccess";
import { providerDisplayName } from "src/utils/providerDisplayName";
import ThinkingLevelPill from "./ThinkingLevelPill";
import { resolveModelReasoningCapabilities } from "./reasoningCapabilities";
import {
  ALL_PROVIDER_CHIP,
  buildProviderChips,
  filterCatalogModels,
  filterModelsByQueryAndProvider,
  getOptionModelName,
  getOptionProviderRaw,
  getOptionProviderSlug,
  getProviderChipLabel,
  handleUnifiedMenuKeyDown,
  resolveOptionBadge,
} from "./modelPickerUtils";

const VIRTUALIZE_THRESHOLD = 60;
const ROW_HEIGHT = 32;
const HEADER_HEIGHT = 28;

/**
 * Sticky borderless search bar shared by every Unified Model Picker popover.
 */
export function PickerSearchBar({
  value,
  onChange,
  placeholder = "Search models or providers...",
  inputRef,
  autoFocus = true,
  onEnterFirst,
}) {
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 1,
        px: 1.5,
        height: 36,
        flexShrink: 0,
        borderBottom: "1px solid",
        borderColor: "divider",
      }}
    >
      <Iconify
        icon="solar:magnifer-linear"
        width={14}
        sx={{ color: "text.disabled", flexShrink: 0 }}
      />
      <InputBase
        fullWidth
        autoFocus={autoFocus}
        inputRef={inputRef}
        placeholder={placeholder}
        inputProps={{
          "aria-label": "Search models",
          "data-testid": "unified-model-picker-search",
        }}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && onEnterFirst) {
            e.preventDefault();
            onEnterFirst();
          }
        }}
        sx={{ fontSize: 12, "& input": { p: 0 } }}
      />
      {value && (
        <IconButton
          size="small"
          aria-label="Clear search"
          onClick={() => onChange("")}
        >
          <Iconify
            icon="solar:close-circle-linear"
            width={14}
            sx={{ color: "text.disabled" }}
          />
        </IconButton>
      )}
    </Box>
  );
}

PickerSearchBar.propTypes = {
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  placeholder: PropTypes.string,
  inputRef: PropTypes.any,
  autoFocus: PropTypes.bool,
  onEnterFirst: PropTypes.func,
};

/**
 * Option A: Single-row horizontally scrollable Inline Provider Chips bar.
 * Built with neutral DS ButtonBase tokens (zero purple active fills, zero
 * lint:ds Chip sx violations).
 */
export function ProviderChipsBar({
  chips,
  activeId,
  onChange,
  testId = "provider-chips-bar",
}) {
  if (!Array.isArray(chips) || chips.length <= 1) return null;

  return (
    <Box
      role="tablist"
      aria-label="Filter models by provider"
      data-testid={testId}
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 0.5,
        px: 1.25,
        py: 0.75,
        flexShrink: 0,
        overflowX: "auto",
        borderBottom: "1px solid",
        borderColor: "divider",
        scrollbarWidth: "none",
        "&::-webkit-scrollbar": { display: "none" },
      }}
    >
      {chips.map((chip) => {
        const active = chip.id === activeId;
        return (
          <ButtonBase
            key={chip.id}
            role="tab"
            aria-selected={active}
            data-testid={`provider-chip-${chip.id}`}
            onClick={(e) => {
              e.stopPropagation();
              onChange(chip.id);
            }}
            sx={{
              display: "inline-flex",
              alignItems: "center",
              gap: 0.5,
              px: 0.85,
              py: 0.35,
              flexShrink: 0,
              borderRadius: "6px",
              border: "1px solid",
              borderColor: active ? "text.secondary" : "divider",
              bgcolor: active ? "action.selected" : "transparent",
              color: active ? "text.primary" : "text.secondary",
              "&:hover": {
                bgcolor: active ? "action.selected" : "action.hover",
                color: "text.primary",
              },
              "&:focus-visible": {
                outline: "2px solid",
                outlineColor: "primary.main",
                outlineOffset: 1,
              },
              transition: "background-color 0.12s, border-color 0.12s",
            }}
          >
            {chip.icon ? (
              <Iconify
                icon={chip.icon}
                width={12}
                sx={{
                  color: active ? "text.primary" : "text.secondary",
                  flexShrink: 0,
                }}
              />
            ) : chip.provider ? (
              <ProviderLogo provider={chip.provider} size={13} />
            ) : null}
            <Typography
              component="span"
              noWrap
              sx={{
                fontSize: 11,
                lineHeight: "14px",
                fontWeight: active ? 500 : 400,
                color: "inherit",
              }}
            >
              {chip.label}
            </Typography>
          </ButtonBase>
        );
      })}
    </Box>
  );
}

ProviderChipsBar.propTypes = {
  chips: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      provider: PropTypes.string,
      icon: PropTypes.string,
      count: PropTypes.number,
    }),
  ),
  activeId: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  testId: PropTypes.string,
};

/**
 * Quiet section header row inside the single scroll container.
 */
export function PickerGroupHeader({ label, count, actionLabel, onAction }) {
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 1,
        px: 1.5,
        pt: 1,
        pb: 0.5,
      }}
    >
      <Box
        sx={{ display: "flex", alignItems: "center", gap: 0.75, minWidth: 0 }}
      >
        <Typography
          component="div"
          noWrap
          sx={{
            fontSize: 10,
            lineHeight: "14px",
            fontWeight: 500,
            color: "text.tertiary",
          }}
        >
          {label}
        </Typography>
        {typeof count === "number" && count > 0 && (
          <Typography
            component="span"
            sx={{ fontSize: 10, lineHeight: "14px", color: "text.disabled" }}
          >
            {count}
          </Typography>
        )}
      </Box>
      {actionLabel && onAction && (
        <ButtonBase
          onClick={(e) => {
            e.stopPropagation();
            onAction();
          }}
          sx={{
            px: 0.75,
            py: 0.25,
            borderRadius: "4px",
            color: "text.secondary",
            "&:hover": { bgcolor: "action.hover", color: "text.primary" },
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "primary.main",
            },
          }}
        >
          <Typography
            component="span"
            sx={{
              fontSize: 10,
              lineHeight: "14px",
              fontWeight: 500,
              color: "inherit",
            }}
          >
            {actionLabel}
          </Typography>
        </ButtonBase>
      )}
    </Box>
  );
}

PickerGroupHeader.propTypes = {
  label: PropTypes.node.isRequired,
  count: PropTypes.number,
  actionLabel: PropTypes.string,
  onAction: PropTypes.func,
};

/**
 * Compact 32px DS model row:
 * [Checkbox?] [16px ProviderLogo] [Model name (12px, noWrap)] [right badge / key / check]
 */
export function UnifiedModelRow({
  option,
  label,
  subtitle,
  selected = false,
  multiple = false,
  disabled = false,
  needsKey = false,
  badge,
  onClick,
  style,
}) {
  const displayName = label || getOptionModelName(option);

  return (
    <MenuItem
      role="menuitem"
      selected={selected}
      disabled={disabled}
      onClick={onClick}
      style={style}
      data-testid={`model-picker-row-${getOptionModelName(option)}`}
      sx={{
        mx: 0.5,
        px: 1,
        py: 0.5,
        borderRadius: "6px",
        display: "flex",
        alignItems: "center",
        gap: 1,
        opacity: needsKey && !disabled ? 0.72 : 1,
        "&.Mui-selected": {
          bgcolor: "action.selected",
        },
        "&.Mui-selected:hover": {
          bgcolor: "action.selected",
        },
      }}
    >
      {multiple && (
        <Checkbox
          size="small"
          tabIndex={-1}
          checked={selected}
          disableRipple
          sx={{ p: 0 }}
        />
      )}
      <ProviderLogo model={option} size={16} />
      <Box
        sx={{
          flex: 1,
          minWidth: 0,
          display: "flex",
          alignItems: "center",
          gap: 0.75,
        }}
      >
        <Typography
          component="span"
          noWrap
          sx={{
            fontSize: 12,
            lineHeight: "16px",
            fontWeight: selected ? 500 : 400,
            color: disabled ? "text.disabled" : "text.primary",
          }}
        >
          {displayName}
        </Typography>
        {subtitle && (
          <Typography
            component="span"
            noWrap
            sx={{
              fontSize: 11,
              lineHeight: "14px",
              color: "text.tertiary",
              flexShrink: 1,
            }}
          >
            {subtitle}
          </Typography>
        )}
      </Box>
      <Box
        sx={{ display: "flex", alignItems: "center", gap: 0.75, flexShrink: 0 }}
      >
        {badge && (
          <StatusBadge
            size="sm"
            role={badge.role || "info"}
            dot={false}
            label={badge.label}
          />
        )}
        {needsKey ? (
          <Iconify
            icon="solar:key-linear"
            width={13}
            sx={{ color: "text.disabled", flexShrink: 0 }}
          />
        ) : selected && !multiple ? (
          <Iconify
            icon="solar:check-linear"
            width={14}
            sx={{ color: "text.primary", flexShrink: 0 }}
          />
        ) : null}
      </Box>
    </MenuItem>
  );
}

UnifiedModelRow.propTypes = {
  option: PropTypes.object.isRequired,
  label: PropTypes.string,
  subtitle: PropTypes.string,
  selected: PropTypes.bool,
  multiple: PropTypes.bool,
  disabled: PropTypes.bool,
  needsKey: PropTypes.bool,
  badge: PropTypes.shape({
    label: PropTypes.string.isRequired,
    role: PropTypes.string,
  }),
  onClick: PropTypes.func,
  style: PropTypes.object,
};

function observePickerRect(instance, cb) {
  const el = instance.scrollElement;
  if (!el) return undefined;
  const notify = () => {
    const rect = el.getBoundingClientRect();
    cb({
      width: rect.width > 0 ? rect.width : 320,
      height: rect.height > 0 ? rect.height : 320,
    });
  };
  notify();
  if (typeof ResizeObserver === "function") {
    const ro = new ResizeObserver(notify);
    ro.observe(el);
    return () => ro.disconnect();
  }
  return undefined;
}

function VirtualizedPickerRows({ items, scrollEl, renderItem }) {
  const virtualizer = useVirtualizer({
    count: items.length,
    getScrollElement: () => scrollEl,
    observeElementRect: observePickerRect,
    estimateSize: (idx) =>
      items[idx]?.kind === "header" ? HEADER_HEIGHT : ROW_HEIGHT,
    overscan: 8,
    initialRect: { width: 320, height: 320 },
  });

  useEffect(() => {
    if (scrollEl) {
      virtualizer.measure();
    }
  }, [scrollEl, items.length, virtualizer]);

  const virtualItems = virtualizer.getVirtualItems();
  if (virtualItems.length === 0 && items.length > 0) {
    return <Box sx={{ width: "100%" }}>{items.slice(0, 20).map(renderItem)}</Box>;
  }

  return (
    <Box
      sx={{
        position: "relative",
        height: virtualizer.getTotalSize(),
        width: "100%",
      }}
    >
      {virtualItems.map((vRow) => {
        const item = items[vRow.index];
        if (!item) return null;
        return (
          <Box
            key={item.key || vRow.key}
            sx={{
              position: "absolute",
              top: 0,
              left: 0,
              right: 0,
              transform: `translateY(${vRow.start}px)`,
            }}
          >
            {renderItem(item)}
          </Box>
        );
      })}
    </Box>
  );
}

VirtualizedPickerRows.propTypes = {
  items: PropTypes.array.isRequired,
  scrollEl: PropTypes.any,
  renderItem: PropTypes.func.isRequired,
};

function buildFlatRows(
  models,
  { requireUserApiKey, activeProvider, onAddKey },
) {
  if (!requireUserApiKey) {
    return models.map((option) => ({
      kind: "row",
      key: `m-${getOptionModelName(option)}-${getOptionProviderRaw(option)}`,
      option,
      needsKey: false,
      disabled: false,
    }));
  }

  const ready = [];
  const refused = [];
  const needsByProvider = new Map();

  models.forEach((option) => {
    const fallbackAvail = option.isAvailable ?? option.is_available ?? true;
    const eligibility = getModelEligibility(option, fallbackAvail);
    if (eligibility.selectable) {
      ready.push(option);
    } else if (eligibility.needsProviderSetup) {
      const slug = getOptionProviderSlug(option);
      const raw = getOptionProviderRaw(option);
      if (!needsByProvider.has(slug)) {
        needsByProvider.set(slug, { raw, items: [] });
      }
      needsByProvider.get(slug).items.push(option);
    } else {
      refused.push(option);
    }
  });

  const flat = [];
  const hasUnavailableGroups = needsByProvider.size > 0;

  if (ready.length > 0) {
    if (hasUnavailableGroups && activeProvider === ALL_PROVIDER_CHIP) {
      flat.push({
        kind: "header",
        key: "hdr-ready",
        label: "Ready to run",
        count: ready.length,
      });
    }
    ready.forEach((option) => {
      flat.push({
        kind: "row",
        key: `r-${getOptionModelName(option)}-${getOptionProviderRaw(option)}`,
        option,
        needsKey: false,
        disabled: false,
      });
    });
  }

  needsByProvider.forEach(({ raw, items }, slug) => {
    const name = providerDisplayName(raw) || getProviderChipLabel(slug, raw);
    const headerLabel =
      slug === "custom" ? "Custom model setup required" : `Needs ${name} key`;
    flat.push({
      kind: "header",
      key: `hdr-needs-${slug}`,
      label: headerLabel,
      count: items.length,
      actionLabel: onAddKey ? "Add key →" : undefined,
      onAction: onAddKey ? () => onAddKey(items[0]) : undefined,
    });
    items.forEach((option) => {
      flat.push({
        kind: "row",
        key: `u-${getOptionModelName(option)}-${getOptionProviderRaw(option)}`,
        option,
        needsKey: true,
        disabled: false,
      });
    });
  });

  if (refused.length > 0) {
    flat.push({
      kind: "header",
      key: "hdr-unavailable",
      label: "Unavailable",
      count: refused.length,
    });
    refused.forEach((option) => {
      flat.push({
        kind: "row",
        key: `x-${getOptionModelName(option)}-${getOptionProviderRaw(option)}`,
        option,
        needsKey: false,
        disabled: true,
      });
    });
  }

  return flat;
}

/**
 * Canonical Unified Model Picker (Option A: Inline Provider Chips, compact 32px
 * rows, single scroll container, keyboard navigation, consolidated ProviderLogo,
 * and optional inline ThinkingLevelPill).
 */
export default function UnifiedModelPicker({
  models = [],
  value = "",
  selectedModel,
  onChange,
  mode = "chat",
  allowTuringModels = false,
  excludeModels,
  multiple = false,
  showButtons = false,
  requireUserApiKey = true,
  placeholder = "Select model",
  searchPlaceholder = "Search models or providers...",
  loading = false,
  isFetchingNextPage = false,
  onLoadMore,
  searchValue,
  onSearchChange,
  onAddKey,
  onManageKeys,
  manageKeysLabel = "Manage API keys & custom models",
  showFooter = true,
  disabled = false,
  customTrigger,
  headerSlot,
  footerSlot,
  showThinkingLevel = false,
  thinkingLevel = null,
  onThinkingLevelChange,
  thinkingLevels,
  thinkingCompact = false,
  showThinkingWhenUnsupported = false,
  open: openProp,
  onOpenChange,
  anchorEl: anchorElProp,
  popoverWidth,
  testId = "unified-model-picker",
}) {
  const triggerRef = useRef(null);
  const [scrollEl, setScrollEl] = useState(null);
  const [internalOpen, setInternalOpen] = useState(false);
  const [internalSearch, setInternalSearch] = useState("");
  const [activeProvider, setActiveProvider] = useState(ALL_PROVIDER_CHIP);
  const [draftMulti, setDraftMulti] = useState(() =>
    Array.isArray(value) ? value : [],
  );

  const isControlledOpen = openProp !== undefined;
  const open = isControlledOpen ? Boolean(openProp) : internalOpen;
  const anchorEl = anchorElProp || triggerRef.current;

  const search = searchValue !== undefined ? searchValue : internalSearch;
  const setSearch = useCallback(
    (next) => {
      if (onSearchChange) onSearchChange(next);
      else setInternalSearch(next);
    },
    [onSearchChange],
  );

  const setOpen = useCallback(
    (next) => {
      if (!isControlledOpen) setInternalOpen(next);
      onOpenChange?.(next);
      if (!next) {
        setSearch("");
        setActiveProvider(ALL_PROVIDER_CHIP);
      }
    },
    [isControlledOpen, onOpenChange, setSearch],
  );

  useEffect(() => {
    if (open && multiple && showButtons) {
      setDraftMulti(Array.isArray(value) ? value : []);
    }
  }, [open, multiple, showButtons, value]);

  const sanitizedModels = useMemo(
    () =>
      filterCatalogModels(models, {
        allowTuringModels: allowTuringModels || mode === "eval",
        excludeModels,
      }),
    [models, allowTuringModels, mode, excludeModels],
  );

  const providerChips = useMemo(
    () => buildProviderChips(sanitizedModels),
    [sanitizedModels],
  );

  const effectiveProvider = useMemo(() => {
    if (activeProvider === ALL_PROVIDER_CHIP) return ALL_PROVIDER_CHIP;
    return providerChips.some((c) => c.id === activeProvider)
      ? activeProvider
      : ALL_PROVIDER_CHIP;
  }, [activeProvider, providerChips]);

  const filteredModels = useMemo(
    () =>
      filterModelsByQueryAndProvider(sanitizedModels, {
        search,
        activeProvider: effectiveProvider,
      }),
    [sanitizedModels, search, effectiveProvider],
  );

  const flatRows = useMemo(
    () =>
      buildFlatRows(filteredModels, {
        requireUserApiKey,
        activeProvider: effectiveProvider,
        onAddKey: onAddKey
          ? (opt) => {
              setOpen(false);
              onAddKey(opt);
            }
          : undefined,
      }),
    [filteredModels, requireUserApiKey, effectiveProvider, onAddKey, setOpen],
  );

  const selectedSet = useMemo(() => {
    if (!multiple) return new Set(value ? [String(value)] : []);
    const arr = showButtons ? draftMulti : Array.isArray(value) ? value : [];
    return new Set(
      arr.map((v) => (typeof v === "string" ? v : getOptionModelName(v))),
    );
  }, [multiple, value, showButtons, draftMulti]);

  const resolvedSelectedModel = useMemo(() => {
    if (selectedModel && typeof selectedModel === "object") return selectedModel;
    if (multiple || !value) return null;
    return (
      sanitizedModels.find((m) => getOptionModelName(m) === String(value)) || {
        model_name: String(value),
      }
    );
  }, [selectedModel, multiple, value, sanitizedModels]);

  const reasoningCaps = useMemo(
    () =>
      resolveModelReasoningCapabilities(resolvedSelectedModel || value, {
        explicitLevels: thinkingLevels,
      }),
    [resolvedSelectedModel, value, thinkingLevels],
  );

  const handleRowClick = useCallback(
    (option, { needsKey, disabled: rowDisabled }) => {
      if (rowDisabled) return;
      if (needsKey) {
        setOpen(false);
        onAddKey?.(option);
        return;
      }
      if (multiple) {
        const name = getOptionModelName(option);
        const currentList = showButtons
          ? draftMulti
          : Array.isArray(value)
            ? value
            : [];
        const exists = currentList.some(
          (item) =>
            (typeof item === "string" ? item : getOptionModelName(item)) ===
            name,
        );
        const nextList = exists
          ? currentList.filter(
              (item) =>
                (typeof item === "string" ? item : getOptionModelName(item)) !==
                name,
            )
          : [...currentList, option];
        if (showButtons) {
          setDraftMulti(nextList);
        } else {
          onChange?.(nextList, option);
        }
        return;
      }
      onChange?.(getOptionModelName(option), option);
      setOpen(false);
    },
    [multiple, showButtons, draftMulti, value, onChange, onAddKey, setOpen],
  );

  const handleEnterFirst = useCallback(() => {
    const firstRow = flatRows.find(
      (item) => item.kind === "row" && !item.disabled,
    );
    if (firstRow) {
      handleRowClick(firstRow.option, firstRow);
    }
  }, [flatRows, handleRowClick]);

  const triggerLabel = useMemo(() => {
    if (multiple) {
      const count = Array.isArray(value) ? value.length : 0;
      if (count === 0) return placeholder;
      if (count === 1) {
        const first = value[0];
        return typeof first === "string"
          ? first
          : first?.label || getOptionModelName(first);
      }
      return `${count} models selected`;
    }
    if (!value) return placeholder;
    return resolvedSelectedModel?.label || String(value);
  }, [multiple, value, placeholder, resolvedSelectedModel]);

  const computedWidth = useMemo(() => {
    if (popoverWidth) return popoverWidth;
    const triggerW = anchorEl?.offsetWidth || 360;
    return Math.min(420, Math.max(320, triggerW));
  }, [popoverWidth, anchorEl]);

  const renderFlatItem = (item) => {
    if (item.kind === "header") {
      return (
        <PickerGroupHeader
          key={item.key}
          label={item.label}
          count={item.count}
          actionLabel={item.actionLabel}
          onAction={item.onAction}
        />
      );
    }
    const name = getOptionModelName(item.option);
    const isSel = selectedSet.has(name);
    const badge = resolveOptionBadge(item.option);
    const showProviderSubtitle =
      effectiveProvider === ALL_PROVIDER_CHIP &&
      !badge &&
      getOptionProviderRaw(item.option);
    return (
      <UnifiedModelRow
        key={item.key}
        option={item.option}
        label={item.option.label || name}
        subtitle={
          showProviderSubtitle
            ? getProviderChipLabel(
                getOptionProviderSlug(item.option),
                getOptionProviderRaw(item.option),
              )
            : undefined
        }
        selected={isSel}
        multiple={multiple}
        disabled={item.disabled}
        needsKey={item.needsKey}
        badge={badge}
        onClick={() => handleRowClick(item.option, item)}
      />
    );
  };

  const handleScroll = (e) => {
    if (!onLoadMore || isFetchingNextPage) return;
    const { scrollTop, scrollHeight, clientHeight } = e.currentTarget;
    if (scrollHeight - scrollTop - clientHeight < 60) {
      onLoadMore();
    }
  };

  const renderTrigger = () => {
    if (typeof customTrigger === "function") {
      return customTrigger({
        open,
        disabled,
        label: triggerLabel,
        selectedModel: resolvedSelectedModel,
        onToggle: () => !disabled && setOpen(!open),
        ref: triggerRef,
      });
    }
    if (customTrigger) {
      const handleCustomToggle = () => {
        if (!disabled) setOpen(!open);
      };
      if (React.isValidElement(customTrigger)) {
        return (
          <Box ref={triggerRef} sx={{ display: "inline-flex", minWidth: 0 }}>
            {React.cloneElement(customTrigger, {
              onClick: (event) => {
                customTrigger.props?.onClick?.(event);
                handleCustomToggle();
              },
              "aria-haspopup":
                customTrigger.props?.["aria-haspopup"] ?? "menu",
              "aria-expanded": open,
            })}
          </Box>
        );
      }
      return (
        <ButtonBase
          ref={triggerRef}
          disabled={disabled}
          aria-haspopup="menu"
          aria-expanded={open}
          onClick={handleCustomToggle}
          sx={{ display: "inline-flex", minWidth: 0 }}
        >
          {customTrigger}
        </ButtonBase>
      );
    }
    return (
      <ButtonBase
        ref={triggerRef}
        disabled={disabled}
        data-testid={`${testId}-trigger`}
        aria-label={`Model: ${triggerLabel}`}
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => !disabled && setOpen(!open)}
        sx={{
          minWidth: 0,
          display: "inline-flex",
          alignItems: "center",
          gap: 0.75,
          px: 1.25,
          py: 0.5,
          border: "1px solid",
          borderColor: open ? "text.secondary" : "divider",
          borderRadius: "6px",
          bgcolor: "background.paper",
          color: "text.primary",
          cursor: disabled ? "default" : "pointer",
          opacity: disabled ? 0.6 : 1,
          "&:hover": disabled ? {} : { borderColor: "text.secondary" },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: 1,
          },
          transition: "border-color 0.15s",
        }}
      >
        {!multiple && value ? (
          <ProviderLogo model={resolvedSelectedModel || value} size={15} />
        ) : (
          <Iconify
            icon="solar:cpu-bolt-linear"
            width={14}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
        )}
        <Typography
          component="span"
          noWrap
          sx={{
            fontSize: 12,
            lineHeight: "16px",
            fontWeight: value ? 500 : 400,
            color: value ? "text.primary" : "text.secondary",
          }}
        >
          {triggerLabel}
        </Typography>
        <Iconify
          icon="solar:alt-arrow-down-linear"
          width={13}
          sx={{
            color: "text.disabled",
            flexShrink: 0,
            transform: open ? "rotate(180deg)" : "none",
            transition: "transform 0.15s",
          }}
        />
      </ButtonBase>
    );
  };

  return (
    <Box
      data-testid={testId}
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 0.75,
        flexWrap: "wrap",
        minWidth: 0,
      }}
    >
      {!anchorElProp && renderTrigger()}

      {showThinkingLevel && !multiple && (
        <ThinkingLevelPill
          value={thinkingLevel}
          onChange={onThinkingLevelChange}
          levels={reasoningCaps.levels}
          supportsReasoning={reasoningCaps.supportsReasoning}
          modelName={triggerLabel}
          disabled={disabled}
          compact={thinkingCompact}
          showWhenUnsupported={showThinkingWhenUnsupported}
        />
      )}

      <Popover
        open={open && Boolean(anchorEl)}
        anchorEl={anchorEl}
        onClose={() => setOpen(false)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: {
            "data-testid": `${testId}-popover`,
            onKeyDown: (e) =>
              handleUnifiedMenuKeyDown(e, () => setOpen(false)),
            sx: {
              width: computedWidth,
              maxWidth: "calc(100vw - 24px)",
              maxHeight: "min(480px, calc(100vh - 32px))",
              mt: 0.5,
              display: "flex",
              flexDirection: "column",
              overflow: "hidden",
              p: 0,
            },
          },
        }}
      >
        <PickerSearchBar
          value={search}
          onChange={setSearch}
          placeholder={searchPlaceholder}
          onEnterFirst={handleEnterFirst}
        />

        {headerSlot}

        <ProviderChipsBar
          chips={providerChips}
          activeId={effectiveProvider}
          onChange={setActiveProvider}
        />

        {/* Single scroll container — zero nested scroll panes */}
        <Box
          ref={setScrollEl}
          role="menu"
          aria-label="Models"
          data-testid={`${testId}-list`}
          onScroll={handleScroll}
          sx={{
            flex: 1,
            minHeight: 0,
            overflowY: "auto",
            py: 0.5,
            scrollbarGutter: "stable",
          }}
        >
          {loading && flatRows.length === 0 ? (
            <Box
              sx={{
                px: 1.5,
                py: 1,
                display: "flex",
                flexDirection: "column",
                gap: 0.75,
              }}
            >
              {[1, 2, 3, 4, 5].map((i) => (
                <Skeleton key={i} variant="rounded" height={28} />
              ))}
            </Box>
          ) : flatRows.length === 0 ? (
            <Typography
              sx={{
                py: 3,
                px: 2,
                textAlign: "center",
                fontSize: 12,
                color: "text.tertiary",
              }}
            >
              No models found
            </Typography>
          ) : flatRows.length >= VIRTUALIZE_THRESHOLD ? (
            <VirtualizedPickerRows
              items={flatRows}
              scrollEl={scrollEl}
              renderItem={renderFlatItem}
            />
          ) : (
            flatRows.map(renderFlatItem)
          )}

          {isFetchingNextPage && (
            <Box sx={{ display: "flex", justifyContent: "center", py: 1 }}>
              <CircularProgress size={16} />
            </Box>
          )}
        </Box>

        {footerSlot ||
        (showFooter && onManageKeys) ||
        (multiple && showButtons) ? (
          <Box
            sx={{
              flexShrink: 0,
              borderTop: "1px solid",
              borderColor: "divider",
              px: 1.25,
              py: 0.75,
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 1,
            }}
          >
            {footerSlot ||
              (showFooter && onManageKeys ? (
                <ButtonBase
                  data-testid={`${testId}-manage-keys`}
                  onClick={() => {
                    setOpen(false);
                    onManageKeys();
                  }}
                  sx={{
                    display: "inline-flex",
                    alignItems: "center",
                    gap: 0.75,
                    px: 0.75,
                    py: 0.4,
                    borderRadius: "6px",
                    color: "text.secondary",
                    "&:hover": {
                      bgcolor: "action.hover",
                      color: "text.primary",
                    },
                  }}
                >
                  <Iconify icon="solar:key-linear" width={13} />
                  <Typography
                    component="span"
                    sx={{
                      fontSize: 11,
                      lineHeight: "14px",
                      fontWeight: 500,
                      color: "inherit",
                    }}
                  >
                    {manageKeysLabel}
                  </Typography>
                </ButtonBase>
              ) : (
                <Box />
              ))}

            {multiple && showButtons && (
              <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  onClick={() => {
                    setDraftMulti([]);
                    onChange?.([], null);
                    setOpen(false);
                  }}
                >
                  Clear
                </Button>
                <Button
                  size="small"
                  variant="contained"
                  onClick={() => {
                    onChange?.(draftMulti, null);
                    setOpen(false);
                  }}
                >
                  Apply
                </Button>
              </Box>
            )}
          </Box>
        ) : null}
      </Popover>
    </Box>
  );
}

UnifiedModelPicker.propTypes = {
  models: PropTypes.array,
  value: PropTypes.oneOfType([PropTypes.string, PropTypes.array]),
  selectedModel: PropTypes.object,
  onChange: PropTypes.func,
  mode: PropTypes.oneOf(["chat", "eval"]),
  allowTuringModels: PropTypes.bool,
  excludeModels: PropTypes.oneOfType([
    PropTypes.array,
    PropTypes.instanceOf(Set),
  ]),
  multiple: PropTypes.bool,
  showButtons: PropTypes.bool,
  requireUserApiKey: PropTypes.bool,
  placeholder: PropTypes.string,
  searchPlaceholder: PropTypes.string,
  loading: PropTypes.bool,
  isFetchingNextPage: PropTypes.bool,
  onLoadMore: PropTypes.func,
  searchValue: PropTypes.string,
  onSearchChange: PropTypes.func,
  onAddKey: PropTypes.func,
  onManageKeys: PropTypes.func,
  manageKeysLabel: PropTypes.string,
  showFooter: PropTypes.bool,
  disabled: PropTypes.bool,
  customTrigger: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  headerSlot: PropTypes.node,
  footerSlot: PropTypes.node,
  showThinkingLevel: PropTypes.bool,
  thinkingLevel: PropTypes.string,
  onThinkingLevelChange: PropTypes.func,
  thinkingLevels: PropTypes.arrayOf(PropTypes.string),
  thinkingCompact: PropTypes.bool,
  showThinkingWhenUnsupported: PropTypes.bool,
  open: PropTypes.bool,
  onOpenChange: PropTypes.func,
  anchorEl: PropTypes.any,
  popoverWidth: PropTypes.number,
  testId: PropTypes.string,
};
