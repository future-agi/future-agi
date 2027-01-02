import {
  Box,
  Button,
  ButtonBase,
  CircularProgress,
  Divider,
  Grid,
  Popover,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React, {
  forwardRef,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { getRandomId } from "src/utils/utils";
import Iconify from "../iconify";
import { ShowComponent } from "../show";
import EachCustomVoiceModel from "./EachCustomVoiceModel";
import { MODEL_TYPES } from "src/sections/develop-detail/RunPrompt/common";
import ChipSelector from "../chip-selector";
import {
  MODEL_DROPDOWN_STEPS,
  MODEL_DROPDOWN_MESSAGES,
  MODEL_DROPDOWN_MODES,
} from "./constants";
import { pickerEligibility } from "./common";
import {
  ALL_PROVIDER_CHIP,
  PickerGroupHeader,
  PickerSearchBar,
  ProviderChipsBar,
  UnifiedModelRow,
  buildProviderChips,
  filterModelsByQueryAndProvider,
  getOptionModelName,
  getOptionProviderRaw,
  getOptionProviderSlug,
  getProviderChipLabel,
  handleUnifiedMenuKeyDown,
  resolveOptionBadge,
} from "src/components/model-picker";
import { providerDisplayName } from "src/utils/providerDisplayName";

const MODEL_TYPE_OPTIONS = [
  { label: "All", value: "all" },
  { label: "Text", value: "llm" },
  { label: "Voice", value: "tts" },
  { label: "Image", value: "image" },
];

const ShowModelDropdown = forwardRef(
  (
    {
      open,
      onClose,
      id,
      searchDropdown,
      setIsFocus,
      searchQuery = "",
      searchedValue,
      debouncedSearch,
      setSearchQuery,
      onChange,
      options = [],
      value,
      isLoadingModelList,
      isFetchingModelList = false,
      hasNextPage = false,
      fetchNextPage,
      isFetchingNextPage,
      onConfigOpen,
      onCustomModelClick,
      multiple,
      disableClickOutside,
      openKeyConfig,
      inputRef,
      showButtons = false,
      requireUserApiKey = true,
      allowSelectingVoices = false,
      onModelTypeChange,
      modelType,
      ...rest
    },
    ref,
  ) => {
    const popperRef = useRef(null);
    const [mode, setMode] = useState(MODEL_DROPDOWN_MODES.BOTTOM);
    const [localValue, setLocalValue] = useState(value);
    const [currentStep, setCurrentStep] = useState(MODEL_DROPDOWN_STEPS.MODELS);
    const [customAudioDialogOpen, setCustomAudioDialogOpen] = useState(false);
    const [validationError, setValidationError] = useState("");
    const [activeProvider, setActiveProvider] = useState(ALL_PROVIDER_CHIP);
    const voicesRef = useRef([]);
    const listScrollRef = useRef(null);
    const autoFillCountRef = useRef(0);
    const validationTimerRef = useRef(null);

    const effectiveSearch = searchedValue ?? searchQuery ?? "";
    const isSearchPending =
      Boolean(isFetchingModelList) ||
      (debouncedSearch !== undefined &&
        String(effectiveSearch).trim() !== String(debouncedSearch).trim());

    useEffect(
      () => () => {
        if (validationTimerRef.current) {
          clearTimeout(validationTimerRef.current);
        }
      },
      [],
    );

    useEffect(() => {
      if (showButtons && open) {
        setLocalValue(value);
      }
      if (!open) {
        setActiveProvider(ALL_PROVIDER_CHIP);
        setValidationError("");
      }
    }, [open, value, showButtons]);

    useEffect(() => {
      if (!ref?.current) return;
      const { bottom } = ref.current.getBoundingClientRect();
      const spaceBelow = window.innerHeight - bottom;
      setMode(
        spaceBelow < 380
          ? MODEL_DROPDOWN_MODES.TOP
          : MODEL_DROPDOWN_MODES.BOTTOM,
      );
    }, [open, ref, options.length]);

    const triggerWidth = open ? ref?.current?.offsetWidth || 360 : 360;
    const popoverWidth = useMemo(() => {
      if (currentStep === MODEL_DROPDOWN_STEPS.VOICES) {
        return Math.max(480, triggerWidth);
      }
      return Math.min(420, Math.max(320, triggerWidth));
    }, [triggerWidth, currentStep]);

    useEffect(() => {
      function handleClickOutside(event) {
        if (popperRef?.current && !popperRef?.current?.contains(event.target)) {
          onClose();
        }
      }
      if (!disableClickOutside && !customAudioDialogOpen && open) {
        document.addEventListener("mousedown", handleClickOutside);
      }
      return () => {
        document.removeEventListener("mousedown", handleClickOutside);
      };
    }, [popperRef, open, disableClickOutside, onClose, customAudioDialogOpen]);

    const realOptions = useMemo(
      () => (Array.isArray(options) ? options.filter((o) => o && o.value !== "no") : []),
      [options],
    );

    const providerChips = useMemo(
      () => buildProviderChips(realOptions),
      [realOptions],
    );

    const effectiveProvider = useMemo(() => {
      if (activeProvider === ALL_PROVIDER_CHIP) return ALL_PROVIDER_CHIP;
      return providerChips.some((c) => c.id === activeProvider)
        ? activeProvider
        : ALL_PROVIDER_CHIP;
    }, [activeProvider, providerChips]);

    const visibleOptions = useMemo(
      () =>
        filterModelsByQueryAndProvider(realOptions, {
          search: isSearchPending ? effectiveSearch : "",
          activeProvider: effectiveProvider,
        }),
      [realOptions, isSearchPending, effectiveSearch, effectiveProvider],
    );

    const groupedRows = useMemo(() => {
      if (!requireUserApiKey) {
        return visibleOptions.map((option) => ({
          kind: "row",
          key: `all-${getOptionModelName(option)}-${getOptionProviderRaw(option)}`,
          option,
          needsKey: false,
          disabled: false,
        }));
      }

      const ready = [];
      const refused = [];
      const needsByProvider = new Map();

      visibleOptions.forEach((option) => {
        const { selectable, needsProviderSetup } = pickerEligibility(option);
        if (selectable) {
          ready.push(option);
        } else if (needsProviderSetup) {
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

      const items = [];
      const hasMissing = needsByProvider.size > 0;
      if (ready.length > 0) {
        if (hasMissing && effectiveProvider === ALL_PROVIDER_CHIP) {
          items.push({
            kind: "header",
            key: "hdr-ready",
            label: "Ready to run",
            count: ready.length,
          });
        }
        ready.forEach((option) =>
          items.push({
            kind: "row",
            key: `r-${getOptionModelName(option)}-${getOptionProviderRaw(option)}`,
            option,
            needsKey: false,
            disabled: false,
          }),
        );
      }

      needsByProvider.forEach(({ raw, items: provItems }, slug) => {
        const name = providerDisplayName(raw) || getProviderChipLabel(slug, raw);
        items.push({
          kind: "header",
          key: `hdr-needs-${slug}`,
          label:
            slug === "custom"
              ? "Custom model setup required"
              : `Needs ${name} key`,
          count: provItems.length,
          actionLabel: onConfigOpen ? "Add key →" : undefined,
          onAction: onConfigOpen ? () => onConfigOpen(provItems[0]) : undefined,
        });
        provItems.forEach((option) =>
          items.push({
            kind: "row",
            key: `u-${getOptionModelName(option)}-${getOptionProviderRaw(option)}`,
            option,
            needsKey: true,
            disabled: false,
          }),
        );
      });

      if (refused.length > 0) {
        items.push({
          kind: "header",
          key: "hdr-unavailable",
          label: "Unavailable",
          count: refused.length,
        });
        refused.forEach((option) =>
          items.push({
            kind: "row",
            key: `x-${getOptionModelName(option)}-${getOptionProviderRaw(option)}`,
            option,
            needsKey: false,
            disabled: true,
          }),
        );
      }

      return items;
    }, [visibleOptions, requireUserApiKey, effectiveProvider, onConfigOpen]);

    const handleOnClick = useCallback(
      (e, option, { needsKey, disabled: rowDisabled } = {}) => {
        if (rowDisabled) return;
        const { selectable, needsProviderSetup } = pickerEligibility(option);
        if (requireUserApiKey && !selectable) {
          if (needsKey || needsProviderSetup) {
            onConfigOpen?.(option);
            if (multiple) onClose();
          }
          return;
        }

        if (multiple && requireUserApiKey) {
          inputRef?.current?.focus();
          const currentValue = showButtons ? localValue : value;
          const newValue = new Set(
            (Array.isArray(currentValue) ? currentValue : []).map(
              (v) => v?.value,
            ),
          );
          const optName = option.model_name || option.modelName;

          if (newValue.has(optName)) {
            newValue.delete(optName);
          } else {
            newValue.add(optName);
          }

          const finalValues = Array.from(newValue).map((modelName) => {
            const matched = realOptions.find(
              (o) => (o.model_name || o.modelName) === modelName,
            );
            const existing = (
              Array.isArray(currentValue) ? currentValue : []
            ).find((v) => v?.value === modelName);
            return {
              id: existing?.id ?? getRandomId(),
              value: modelName,
              logoUrl: existing?.logoUrl ?? matched?.logoUrl ?? "",
              providers: existing?.providers ?? matched?.providers ?? "",
              ...(allowSelectingVoices && {
                voices: existing?.voices ?? matched?.voices ?? [],
              }),
            };
          });

          setValidationError("");
          if (showButtons) {
            setLocalValue(finalValues);
          } else {
            if (
              allowSelectingVoices &&
              currentStep === MODEL_DROPDOWN_STEPS.MODELS
            ) {
              setLocalValue(finalValues);
              setCurrentStep(MODEL_DROPDOWN_STEPS.VOICES);
              return;
            }
            onChange({ ...e, target: { ...e?.target, value: finalValues } });
          }
          return;
        }

        const singleOption = {
          ...option,
          modelName: option.modelName || option.model_name,
          model_name: option.model_name || option.modelName,
        };
        const event = { target: { option: singleOption } };

        if (showButtons) {
          setLocalValue(singleOption);
        } else {
          onChange(event);
          onClose();
          setIsFocus?.(false);
          setSearchQuery?.("");
          inputRef?.current?.blur();
        }
      },
      [
        requireUserApiKey,
        multiple,
        showButtons,
        localValue,
        value,
        realOptions,
        allowSelectingVoices,
        currentStep,
        onConfigOpen,
        onChange,
        onClose,
        setIsFocus,
        setSearchQuery,
        inputRef,
      ],
    );

    const handleAdd = () => {
      if (allowSelectingVoices) {
        if (!Array.isArray(localValue) || localValue.length === 0) {
          setValidationError(MODEL_DROPDOWN_MESSAGES.MIN_MODEL_SELECTION_ERROR);
          if (validationTimerRef.current) {
            clearTimeout(validationTimerRef.current);
          }
          validationTimerRef.current = setTimeout(() => {
            validationTimerRef.current = null;
            setValidationError("");
          }, 4000);
          return;
        }
        setValidationError("");
        setCurrentStep(MODEL_DROPDOWN_STEPS.VOICES);
        return;
      }
      if (multiple) {
        onChange?.({ target: { value: localValue } });
      } else if (localValue && typeof localValue === "object") {
        const hasModel = Boolean(localValue.modelName || localValue.model_name);
        if (hasModel) {
          onChange?.({ target: { option: localValue } });
        } else {
          onChange?.({ target: { value: localValue } }, true);
        }
      }
      onClose();
      setIsFocus?.(false);
      setSearchQuery?.("");
      inputRef?.current?.blur();
    };

    const handleClear = () => {
      if (showButtons) {
        if (multiple) {
          setLocalValue([]);
        } else {
          setLocalValue({
            modelName: "",
            providers: "",
            isAvailable: false,
            logoUrl: "",
          });
        }
      } else if (multiple) {
        onChange?.({ target: { value: [] } }, true);
      } else {
        onChange?.(
          {
            target: {
              value: {
                modelName: "",
                providers: "",
                isAvailable: false,
                logoUrl: "",
              },
            },
          },
          true,
        );
      }
      setCurrentStep(MODEL_DROPDOWN_STEPS.MODELS);
    };

    const handleAddClick = () => {
      if (currentStep === MODEL_DROPDOWN_STEPS.VOICES) {
        const updated = Array.isArray(localValue)
          ? localValue.map((model, idx) => {
              const voiceRef = voicesRef.current[idx];
              const voices =
                voiceRef && voiceRef.getSelectedVoices
                  ? voiceRef.getSelectedVoices()
                  : model.voices || [];
              return { ...model, voices };
            })
          : localValue;
        setLocalValue(updated);
        onChange?.({ target: { value: updated } });
        onClose();
        setCurrentStep(MODEL_DROPDOWN_STEPS.MODELS);
        setIsFocus?.(false);
        setSearchQuery?.("");
        inputRef?.current?.blur();
      } else {
        handleAdd();
      }
    };

    const handleClearClick = () => {
      if (currentStep === MODEL_DROPDOWN_STEPS.VOICES) {
        setCurrentStep(MODEL_DROPDOWN_STEPS.MODELS);
      } else {
        handleClear();
      }
    };

    const displayValue = showButtons && multiple ? localValue : value;
    const selectedValues = useMemo(
      () =>
        Array.isArray(displayValue)
          ? displayValue.map((v) => (typeof v === "string" ? v : v?.value))
          : [],
      [displayValue],
    );

    useEffect(() => {
      autoFillCountRef.current = 0;
    }, [open, debouncedSearch, effectiveProvider]);

    useEffect(() => {
      if (
        !open ||
        currentStep !== MODEL_DROPDOWN_STEPS.MODELS ||
        isSearchPending ||
        !hasNextPage ||
        !fetchNextPage ||
        isFetchingNextPage ||
        isLoadingModelList ||
        autoFillCountRef.current >= 5
      ) {
        return undefined;
      }
      const rafId = window.requestAnimationFrame(() => {
        const el = listScrollRef.current;
        if (
          el &&
          el.clientHeight > 0 &&
          el.scrollHeight <= el.clientHeight + 16 &&
          autoFillCountRef.current < 5
        ) {
          autoFillCountRef.current += 1;
          fetchNextPage();
        }
      });
      return () => window.cancelAnimationFrame(rafId);
    }, [
      open,
      currentStep,
      isSearchPending,
      hasNextPage,
      fetchNextPage,
      isFetchingNextPage,
      isLoadingModelList,
      groupedRows.length,
      debouncedSearch,
      effectiveProvider,
    ]);

    const handleEnterFirst = useCallback(() => {
      if (isSearchPending) return;
      const firstRow = groupedRows.find(
        (item) => item.kind === "row" && !item.disabled,
      );
      if (firstRow) {
        handleOnClick(null, firstRow.option, firstRow);
      }
    }, [isSearchPending, groupedRows, handleOnClick]);

    const handleScroll = (e) => {
      if (!hasNextPage || !fetchNextPage || isFetchingNextPage) return;
      const { scrollTop, scrollHeight, clientHeight } = e.currentTarget;
      if (scrollHeight - scrollTop - clientHeight < 60) {
        fetchNextPage();
      }
    };

    const emptyMessage = useMemo(() => {
      const fallback = options?.find((o) => o?.value === "no");
      return fallback?.label || "No models found";
    }, [options]);

    return (
      <Popover
        id={id}
        anchorEl={ref?.current}
        open={Boolean(open)}
        ref={popperRef}
        onClose={() => {
          if (!(disableClickOutside || customAudioDialogOpen)) onClose();
          setCurrentStep(MODEL_DROPDOWN_STEPS.MODELS);
          setIsFocus?.(false);
        }}
        onClick={(e) => e.stopPropagation()}
        anchorOrigin={{
          vertical: searchDropdown && rest?.error ? 40 : "bottom",
          horizontal: "left",
        }}
        transformOrigin={{
          vertical: mode === "bottom" ? "top" : "bottom",
          horizontal: "left",
        }}
        disableRestoreFocus
        disableEnforceFocus
        disableAutoFocus
        sx={{
          ...(openKeyConfig && { zIndex: 1000 }),
          mt: mode === "top" ? "-40px" : 0,
        }}
        slotProps={{
          paper: {
            "data-testid": "show-model-dropdown-popover",
            onKeyDown: (e) =>
              handleUnifiedMenuKeyDown(e, () => {
                if (!(disableClickOutside || customAudioDialogOpen)) onClose();
              }),
            sx: {
              width: popoverWidth,
              maxWidth: "calc(100vw - 24px)",
              maxHeight: "min(460px, calc(100vh - 32px))",
              display: "flex",
              flexDirection: "column",
              overflow: "hidden",
              p: 0,
            },
          },
        }}
      >
        <ShowComponent condition={currentStep === MODEL_DROPDOWN_STEPS.MODELS}>
          {!searchDropdown && (
            <PickerSearchBar
              value={effectiveSearch}
              onChange={(val) => setSearchQuery?.(val)}
              placeholder={MODEL_DROPDOWN_MESSAGES.SEARCH_PLACEHOLDER}
              onEnterFirst={handleEnterFirst}
            />
          )}

          <ShowComponent condition={Boolean(onModelTypeChange)}>
            <Box
              sx={{
                px: 1.25,
                py: 0.75,
                flexShrink: 0,
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              <ChipSelector
                options={MODEL_TYPE_OPTIONS}
                value={modelType}
                onChange={onModelTypeChange}
              />
            </Box>
          </ShowComponent>

          <ProviderChipsBar
            chips={providerChips}
            activeId={effectiveProvider}
            onChange={setActiveProvider}
          />

          {/* Single scroll container — compact 32px rows */}
          <Box
            ref={listScrollRef}
            role="menu"
            aria-label="Models"
            data-testid="show-model-dropdown-list"
            onScroll={handleScroll}
            sx={{
              flex: 1,
              minHeight: 160,
              overflowY: "auto",
              py: 0.5,
              scrollbarGutter: "stable",
            }}
          >
            {isLoadingModelList && groupedRows.length === 0 ? (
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
            ) : groupedRows.length === 0 ? (
              <Typography
                sx={{
                  py: 3,
                  px: 2,
                  textAlign: "center",
                  fontSize: 12,
                  color: "text.tertiary",
                }}
              >
                {emptyMessage}
              </Typography>
            ) : (
              groupedRows.map((item) => {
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
                const modelName = getOptionModelName(item.option);
                const isSelected = multiple
                  ? selectedValues.includes(modelName)
                  : modelName ===
                    (showButtons && localValue?.modelName
                      ? localValue.modelName
                      : value);
                const badge = resolveOptionBadge(item.option);
                const showProviderSub =
                  effectiveProvider === ALL_PROVIDER_CHIP &&
                  !badge &&
                  getOptionProviderRaw(item.option);

                return (
                  <UnifiedModelRow
                    key={item.key}
                    option={item.option}
                    label={modelName}
                    subtitle={
                      showProviderSub
                        ? getProviderChipLabel(
                            getOptionProviderSlug(item.option),
                            getOptionProviderRaw(item.option),
                          )
                        : undefined
                    }
                    selected={isSelected}
                    multiple={Boolean(multiple)}
                    disabled={item.disabled}
                    needsKey={item.needsKey}
                    badge={badge}
                    onClick={(e) => handleOnClick(e, item.option, item)}
                  />
                );
              })
            )}

            {isFetchingNextPage ? (
              <Box sx={{ display: "flex", justifyContent: "center", py: 1 }}>
                <CircularProgress size={16} />
              </Box>
            ) : hasNextPage && fetchNextPage ? (
              <Box sx={{ display: "flex", justifyContent: "center", py: 0.75 }}>
                <ButtonBase
                  data-testid="show-model-dropdown-load-more"
                  onClick={() => fetchNextPage()}
                  sx={{
                    px: 1.5,
                    py: 0.5,
                    borderRadius: "6px",
                    fontSize: 12,
                    fontWeight: 500,
                    color: "primary.main",
                    "&:hover": { bgcolor: "action.hover" },
                  }}
                >
                  Load more models
                </ButtonBase>
              </Box>
            ) : null}
          </Box>
        </ShowComponent>

        <ShowComponent
          condition={
            currentStep === MODEL_DROPDOWN_STEPS.VOICES &&
            Array.isArray(localValue) &&
            localValue?.length > 0
          }
        >
          <Box
            sx={{
              width: "100%",
              maxHeight: 350,
              overflowY: "auto",
              flex: 1,
              p: 1.5,
            }}
          >
            <Grid container spacing={2} columns={3} sx={{ width: "100%" }}>
              {Array.isArray(localValue) &&
                localValue.map((model, index) => (
                  <Grid item xs={1} key={model.value}>
                    <EachCustomVoiceModel
                      ref={(el) => {
                        voicesRef.current[index] = el;
                      }}
                      selectedModel={model}
                      modelType={MODEL_TYPES.TTS}
                      onCustomAudioDialogOpen={(isOpen) =>
                        setCustomAudioDialogOpen(isOpen)
                      }
                    />
                  </Grid>
                ))}
            </Grid>
          </Box>
        </ShowComponent>

        {validationError && (
          <Typography
            sx={{ color: "error.main", px: 1.5, py: 0.5, fontSize: 11 }}
          >
            {validationError}
          </Typography>
        )}

        {(!rest?.hideCreateLabel && onCustomModelClick) || showButtons ? (
          <Box sx={{ flexShrink: 0 }}>
            <Divider />
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              spacing={1}
              sx={{ px: 1.25, py: 0.75, bgcolor: "background.paper" }}
            >
              {!rest?.hideCreateLabel && onCustomModelClick ? (
                <ButtonBase
                  data-testid="show-model-dropdown-manage-keys"
                  onClick={() => onCustomModelClick()}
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
                    Manage keys / custom models
                  </Typography>
                </ButtonBase>
              ) : (
                <Box />
              )}

              {showButtons && (
                <Stack direction="row" spacing={1}>
                  <Button
                    variant="outlined"
                    size="small"
                    color="inherit"
                    onClick={handleClearClick}
                  >
                    {currentStep === MODEL_DROPDOWN_STEPS.VOICES
                      ? "Back"
                      : "Clear"}
                  </Button>
                  <Button
                    variant="contained"
                    size="small"
                    color="primary"
                    onClick={handleAddClick}
                  >
                    {allowSelectingVoices &&
                    currentStep === MODEL_DROPDOWN_STEPS.MODELS
                      ? "Next"
                      : "Add"}
                  </Button>
                </Stack>
              )}
            </Stack>
          </Box>
        ) : null}
      </Popover>
    );
  },
);

export default ShowModelDropdown;

ShowModelDropdown.displayName = "ShowModelDropdown";

ShowModelDropdown.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  id: PropTypes.string,
  searchDropdown: PropTypes.bool,
  setIsFocus: PropTypes.func,
  searchQuery: PropTypes.string,
  searchedValue: PropTypes.string,
  setSearchQuery: PropTypes.func,
  onChange: PropTypes.func,
  options: PropTypes.array,
  value: PropTypes.oneOfType([PropTypes.string, PropTypes.array]),
  debouncedSearch: PropTypes.string,
  isLoadingModelList: PropTypes.bool,
  isFetchingModelList: PropTypes.bool,
  hasNextPage: PropTypes.bool,
  fetchNextPage: PropTypes.func,
  isFetchingNextPage: PropTypes.bool,
  onConfigOpen: PropTypes.func,
  setSelectedModels: PropTypes.func,
  onCustomModelClick: PropTypes.func,
  multiple: PropTypes.bool,
  inputRef: PropTypes.object,
  disableClickOutside: PropTypes.bool,
  showIcon: PropTypes.bool,
  openKeyConfig: PropTypes.object,
  showButtons: PropTypes.bool,
  requireUserApiKey: PropTypes.bool,
  allowSelectingVoices: PropTypes.bool,
  onModelTypeChange: PropTypes.func,
  modelType: PropTypes.string,
};
