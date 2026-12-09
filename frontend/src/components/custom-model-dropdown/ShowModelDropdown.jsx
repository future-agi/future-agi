import {
  GENERIC_PROVIDER_LOGO,
  localProviderLogo,
} from "src/utils/localProviderLogo";
import { providerDisplayName } from "src/utils/providerDisplayName";
import {
  Box,
  Button,
  Checkbox,
  Divider,
  Grid,
  IconButton,
  MenuItem,
  Popover,
  Skeleton,
  Stack,
  Typography,
  useMediaQuery,
  useTheme,
} from "@mui/material";
import _ from "lodash";
import { visuallyHidden } from "@mui/utils";
import PropTypes from "prop-types";
import React, {
  forwardRef,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import Image from "src/components/image";
import ScrollingWrapper from "./ScrollingWrapper";
import FormSearchField from "../FormSearchField/FormSearchField";
import { getRandomId } from "src/utils/utils";
import Iconify from "../iconify";
import { ShowComponent } from "../show";
import CustomModalAvatar from "./CustomModalAvatar";
import EachCustomVoiceModel from "./EachCustomVoiceModel";
import { MODEL_TYPES } from "src/sections/develop-detail/RunPrompt/common";
import ChipSelector from "../chip-selector";
import { pickerEligibility, providerMarkSx } from "./common";
import {
  PAYER_LABELS,
  PAYER,
  omitContractFields,
} from "src/sections/develop-detail/Common/modelAccess";
import {
  MODEL_DROPDOWN_STEPS,
  MODEL_DROPDOWN_MESSAGES,
  MODEL_DROPDOWN_MODES,
  SUPPORTED_PROVIDERS_LINE,
} from "./constants";
import NoUsableModelNotice from "./NoUsableModelNotice";
import { CREDITS_ROUTE, noModelUsable } from "./noUsableModel";
import {
  closeOnScrim,
  drawerOf,
  panelPopoverProps,
} from "src/sections/develop-detail/Experiment/drawerPanel";
import { READY_HEADING, modelSections } from "./modelSections";
import ConnectedModelsPickerSection from "src/sections/gateway/providers/ConnectedModelsPickerSection";

const OWN_KEY_LABEL = PAYER_LABELS[PAYER.OWN_PROVIDER_KEY];

// With no key, the list shows this many models until Show all is pressed.
const COLLAPSED_ROWS = 3;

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
      searchQuery,
      setSearchQuery,
      onChange,
      options,
      value,
      isLoadingModelList,
      fetchNextPage,
      isFetchingNextPage,
      onConfigOpen,
      setSelectedModels,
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
      creditsRoute = CREDITS_ROUTE.NONE,
      onAddKey,
      onTestConnectedModel,
      ...rest
    },
    ref,
  ) => {
    const popperRef = useRef(null);
    const theme = useTheme();
    // On a phone the list is a bottom sheet, like the prompt picker.
    const phone = useMediaQuery("(max-width:599.95px)");
    // Inside the New experiment drawer (not on a phone) the list is a sheet
    // over the dimmed drawer body, with Back. Kept while it closes, so it
    // leaves where it opened.
    const drawerRef = useRef(null);
    if (open) drawerRef.current = phone ? null : drawerOf(ref?.current);
    const drawer = drawerRef.current;
    const panel = panelPopoverProps(drawer);
    const [showAll, setShowAll] = useState(false);
    useEffect(() => {
      if (!open) setShowAll(false);
    }, [open]);
    const [mode, setMode] = useState(MODEL_DROPDOWN_MODES.BOTTOM);
    // Local state for temporary selections when showButtons is true
    const [localValue, setLocalValue] = useState(value);
    const [currentStep, setCurrentStep] = useState(MODEL_DROPDOWN_STEPS.MODELS);
    // Connected Accounts rows open a real test run (onTestConnectedModel),
    // only for text models and only while the list is open.
    const showConnectedModels =
      Boolean(onTestConnectedModel) &&
      open &&
      currentStep === MODEL_DROPDOWN_STEPS.MODELS &&
      (!modelType || modelType === "llm" || modelType === "all");
    const [customAudioDialogOpen, setCustomAudioDialogOpen] = useState(false);
    const [validationError, setValidationError] = useState("");
    const voicesRef = useRef([]);
    // Sync localValue with value when dropdown opens or value changes externally
    useEffect(() => {
      if (showButtons && open) {
        setLocalValue(value);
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

    const position = {
      width: 400,
      height: 250,
    };

    const fieldWidth = useMemo(() => {
      return ref?.current?.offsetWidth
        ? ref?.current?.offsetWidth
        : position?.width;
      // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [open, ref, position]);

    useEffect(() => {
      function handleClickOutside(event) {
        if (popperRef?.current && !popperRef?.current?.contains(event.target)) {
          onClose();
        }
      }
      // Disable click-outside detection when custom audio dialog is open or when disableClickOutside is true
      if (!disableClickOutside && !customAudioDialogOpen) {
        document.addEventListener("mousedown", handleClickOutside);
      }
      return () => {
        document.removeEventListener("mousedown", handleClickOutside);
      };
    }, [popperRef, open, disableClickOutside, onClose, customAudioDialogOpen]);

    const handleOnClick = useCallback(
      (e, option) => {
        // Rows funded by Future AGI credits never need a provider key; BYOK
        // and pre-contract rows keep the original isAvailable gate.
        const eligibility = pickerEligibility(option);
        if (
          requireUserApiKey &&
          !eligibility.selectable &&
          !eligibility.needsProviderSetup
        )
          return;
        if (requireUserApiKey && eligibility.needsProviderSetup) {
          onConfigOpen?.(option);
          if (multiple) {
            onClose();
          }
          return;
        }

        if (multiple && requireUserApiKey) {
          inputRef?.current?.focus();

          // Use localValue if showButtons is true, otherwise use value
          const currentValue = showButtons ? localValue : value;
          const newValue = new Set(currentValue?.map((v) => v?.value));

          if (newValue.has(option.model_name)) {
            newValue.delete(option.model_name);
          } else {
            newValue.add(option.model_name);
          }

          // Build final list with correct logoUrl
          const finalValues = Array.from(newValue).map((modelName) => {
            const matched = options?.find(
              (opt) => opt?.model_name === modelName,
            );
            const existingItem = currentValue?.find(
              (item) => item?.value === modelName,
            );

            return {
              id: existingItem?.id ?? getRandomId(),
              value: modelName,
              logoUrl: existingItem?.logoUrl ?? matched?.logoUrl ?? "",
              providers: existingItem?.providers ?? matched?.providers ?? "",
              ...(allowSelectingVoices && {
                voices: existingItem?.voices ?? matched?.voices ?? [],
              }),
            };
          });

          if (showButtons) {
            // Only update local state when showButtons is true
            setLocalValue(finalValues);
          } else {
            // Immediately call onChange when showButtons is false
            const event = {
              ...e,
              target: {
                ...e.target,
                value: finalValues,
              },
            };
            if (
              allowSelectingVoices &&
              currentStep === MODEL_DROPDOWN_STEPS.MODELS
            ) {
              setCurrentStep(MODEL_DROPDOWN_STEPS.VOICES);
              return;
            }
            onChange?.(event);
          }
          return;
        } else {
          const event = {
            ...e,
            target: { ...e.target, value: option.model_name, option },
          };
          onChange?.(event);
          setIsFocus?.(false);
          setSearchQuery?.("");
          onClose();
        }
      },
      [
        onChange,
        showButtons,
        localValue,
        value,
        options,
        multiple,
        inputRef,
        onConfigOpen,
        onClose,
        setIsFocus,
        setSearchQuery,
        allowSelectingVoices,
        currentStep,
        requireUserApiKey,
      ],
    );

    const handleAdd = () => {
      if (multiple && showButtons) {
        const event = {
          target: {
            value: localValue,
          },
        };
        if (allowSelectingVoices) {
          if (localValue?.length === 0) {
            setValidationError(
              MODEL_DROPDOWN_MESSAGES.MIN_MODEL_SELECTION_ERROR,
            );
            setTimeout(() => setValidationError(""), 4000);
            return;
          }
          setValidationError("");
          setCurrentStep(MODEL_DROPDOWN_STEPS.VOICES);
          return;
        }
        onChange?.(event);
      }
      onClose();
      setIsFocus?.(false);
      setSearchQuery?.("");
      inputRef?.current?.blur();
    };

    const handleClear = () => {
      if (showButtons) {
        // Clear local selection only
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
      } else {
        // Immediately clear via onChange when showButtons is false
        if (multiple) {
          onChange({ target: { value: [] } });
        } else {
          onChange({
            target: {
              value: {
                modelName: "",
                providers: "",
                isAvailable: false,
                logoUrl: "",
              },
            },
          });
        }
      }
      setCurrentStep(MODEL_DROPDOWN_STEPS.MODELS);
    };

    // Determine which value to display in checkboxes
    const displayValue = showButtons && multiple ? localValue : value;
    const handleAddClick = () => {
      if (currentStep === MODEL_DROPDOWN_STEPS.VOICES) {
        const updated = Array.isArray(localValue)
          ? localValue.map((model, idx) => {
              const ref = voicesRef.current[idx];
              const voices =
                ref && ref.getSelectedVoices
                  ? ref.getSelectedVoices()
                  : model.voices || [];
              return { ...model, voices };
            })
          : localValue;
        setLocalValue(updated);
        const event = { target: { value: updated } };
        onChange?.(event);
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
        return;
      } else {
        handleClear();
      }
    };
    const selectedValues = useMemo(
      () =>
        Array.isArray(displayValue) ? displayValue.map((v) => v?.value) : [],
      [displayValue],
    );
    // Every loaded model is unusable here (for example Future AGI credits on
    // and no provider key): one line above the list says what works. Rows
    // stay as they are, captions included.
    const showNoUsableModel = useMemo(
      () => !isLoadingModelList && noModelUsable(options),
      [isLoadingModelList, options],
    );

    // Models that can run here first, then one group per provider whose key
    // is missing; each group keeps the server's order.
    const sections = useMemo(
      () => modelSections(options, { requireUserApiKey }),
      [options, requireUserApiKey],
    );

    // No model can run and some need a key: lead with one call to action and
    // keep the locked list short.
    const keyTarget = useMemo(
      () =>
        // Only where the caller offers the key form (the drawer's menus).
        showNoUsableModel && onAddKey
          ? sections.find(
              (x) => x.kind === "needs-key" && x.provider === "openai",
            ) ?? sections.find((x) => x.kind === "needs-key")
          : null,
      [showNoUsableModel, onAddKey, sections],
    );
    const collapsed = Boolean(keyTarget) && !showAll;
    const lockedTotal = sections.reduce(
      (n, x) => (x.kind === "needs-key" ? n + x.items.length : n),
      0,
    );
    const shownSections = useMemo(() => {
      if (!collapsed) return sections;
      let room = COLLAPSED_ROWS;
      return sections
        .map((x) => {
          if (x.kind !== "needs-key") return x;
          const items = x.items.slice(0, Math.max(room, 0));
          room -= items.length;
          return { ...x, items };
        })
        .filter((x) => x.kind !== "needs-key" || x.items.length);
    }, [collapsed, sections]);
    // Rows that run on the user's own key do not repeat it: one caption says
    // so for the list, under the first group that holds them.
    const ownKeyProviders = useMemo(() => {
      const names = new Set();
      (options ?? []).forEach((o) => {
        if (o?.value === "no") return;
        const { payerLabel, selectable } = pickerEligibility(o);
        if (requireUserApiKey && selectable && payerLabel === OWN_KEY_LABEL)
          names.add(providerDisplayName(o.providers));
      });
      return [...names];
    }, [options, requireUserApiKey]);
    const captionKey = sections.find(
      (x) => x.kind === "plain" || x.kind === "ready",
    )?.key;
    const keyCaption =
      ownKeyProviders.length > 0 ? (
        <Typography
          variant="s2"
          color="text.secondary"
          data-testid="own-key-caption"
          sx={{ display: "block", px: "6px", pt: 0.5, pb: 0.5 }}
        >
          {ownKeyProviders.length === 1
            ? `Using your ${ownKeyProviders[0]} key`
            : "Using your provider keys"}
        </Typography>
      ) : null;
    const keyTargetName = keyTarget
      ? providerDisplayName(keyTarget.provider)
      : "";
    const addKey = (e) => {
      // Through the model's own key setup, so a saved key picks that model.
      if (onConfigOpen) return handleOnClick(e, keyTarget.items[0].option);
      return onAddKey(e);
    };

    const renderRow = (option, index, locked = false) => {
      const {
        modelName,
        providers,
        isAvailable,
        logoUrl,
        disabled,
        type,
        ...restOption
      } = option;

      if (option?.value === "no") {
        return (
          <MenuItem
            key={index}
            disabled={disabled}
            {...restOption}
            sx={{ minWidth: "350px" }}
          >
            <Typography
              variant="s1"
              fontWeight={"fontWeightRegular"}
              color={"text.disabled"}
              noWrap
            >
              {option.label}
            </Typography>
          </MenuItem>
        );
      }

      const { selectable, needsProviderSetup, payerLabel } =
        pickerEligibility(option);

      return (
        <MenuItem
          key={modelName + index}
          value={modelName}
          selected={modelName === value}
          disabled={disabled}
          onClick={(e) => {
            if (!disabled) {
              handleOnClick(e, option);
            }
          }}
          {...omitContractFields(restOption)}
          sx={{
            padding: "4px 6px",
            minWidth: "350px",
            width: "100%",
            pointerEvents: "all",
            overflow: "hidden",
            textOverflow: "ellipsis",
            display: "flex",
            alignItems: "center",
            gap: 1.25,
            "&.Mui-disabled": {
              pointerEvents: "auto",
              cursor: "pointer",
              opacity: 1,
              // eslint-disable-next-line no-restricted-syntax -- ds: error state
              color: "status.danger.fg",
            },
          }}
        >
          {multiple && (
            <Checkbox
              size="small"
              checked={selectedValues.includes(modelName)}
              onClick={(e) => e.stopPropagation()}
              onChange={(e) => {
                e.stopPropagation();
                handleOnClick(e, option);
              }}
              sx={{
                p: 0,
                alignSelf: "center",
                color: "text.disabled",
              }}
            />
          )}
          <ShowComponent condition={Boolean(logoUrl)}>
            <Image
              src={localProviderLogo(option)}
              alt=""
              width="16px"
              disabledEffect
              sx={{
                verticalAlign: "middle",
                ...providerMarkSx(theme, localProviderLogo(option)),
              }}
              flexShrink={0}
              visibleByDefault
              onError={(e) => {
                // An icon that does not load becomes the provider fallback.
                if (!e.currentTarget.src.endsWith(GENERIC_PROVIDER_LOGO))
                  e.currentTarget.src = GENERIC_PROVIDER_LOGO;
              }}
            />
          </ShowComponent>
          <ShowComponent condition={!logoUrl}>
            <CustomModalAvatar
              text={modelName}
              width={16}
              height={16}
              fontSize={12}
            />
          </ShowComponent>
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              flexWrap: "wrap",
              gap: 0.5,
            }}
          >
            <Typography
              variant="s1"
              fontWeight={"fontWeightRegular"}
              color="text.primary"
              sx={{
                whiteSpace: "normal",
              }}
            >
              {modelName}
            </Typography>
            {locked && (
              <Box
                component="span"
                data-testid="model-row-lock"
                sx={{
                  display: "inline-flex",
                  color: "text.disabled",
                }}
              >
                <Iconify icon="solar:lock-linear" width={12} />
              </Box>
            )}
            {requireUserApiKey && !selectable && !needsProviderSetup && (
              <Typography fontSize="12px" color="error.main">
                Model access is unavailable. Refresh the list or choose another
                model.
              </Typography>
            )}
            {requireUserApiKey &&
              payerLabel &&
              payerLabel !== OWN_KEY_LABEL && (
                <Typography
                  sx={{
                    lineHeight: "14px",
                    fontSize: "12px",
                    color: "text.secondary",
                    fontWeight: 400,
                  }}
                >
                  {payerLabel}
                </Typography>
              )}
          </Box>
          {/* The picked model is marked, not only tinted. */}
          {!multiple && modelName === value ? (
            <Box
              component="span"
              data-testid="model-row-picked"
              aria-hidden
              sx={{
                display: "inline-flex",
                ml: "auto",
                flexShrink: 0,
                color: "text.primary",
              }}
            >
              <Iconify icon="mdi:check" width={16} />
            </Box>
          ) : null}
        </MenuItem>
      );
    };

    const closeFromOutside = () => {
      !(disableClickOutside || customAudioDialogOpen) && onClose();
      setCurrentStep(MODEL_DROPDOWN_STEPS.MODELS);
      setIsFocus?.(false);
    };
    const scrimClick = closeOnScrim(closeFromOutside);

    return (
      <Popover
        id={id}
        anchorEl={phone || drawer ? undefined : ref?.current}
        anchorReference={
          drawer ? "none" : phone ? "anchorPosition" : "anchorEl"
        }
        {...(drawer
          ? {
              container: panel.container,
              hideBackdrop: panel.hideBackdrop,
              disableScrollLock: panel.disableScrollLock,
            }
          : {})}
        anchorPosition={
          phone
            ? {
                top: typeof window === "undefined" ? 800 : window.innerHeight,
                left: 0,
              }
            : undefined
        }
        marginThreshold={phone ? 0 : 16}
        open={open}
        ref={popperRef}
        data-testid={phone ? "model-sheet" : undefined}
        onClose={closeFromOutside}
        onClick={(e) => {
          e.stopPropagation();
          // In the drawer, a click on the dimmed drawer around the sheet
          // closes it, as a click outside a popover does.
          if (drawer) scrimClick(e);
        }}
        anchorOrigin={{
          vertical: searchDropdown && rest?.error ? 40 : "bottom",
          horizontal: "left",
        }}
        disableRestoreFocus
        disableEnforceFocus
        disableAutoFocus={!drawer}
        slotProps={{
          root: phone
            ? {
                slotProps: {
                  backdrop: {
                    invisible: false,
                    sx: { bgcolor: "rgba(9, 9, 11, 0.4)" },
                  },
                },
              }
            : undefined,
        }}
        sx={{
          ...(openKeyConfig && !drawer && { zIndex: 1000 }),
          ...(phone && { zIndex: (t) => t.zIndex.modal + 1 }),
          ...(drawer && panel.sx),
          mt: !phone && !drawer && mode === "top" ? "-40px" : 0,
          "& .MuiPaper-root": drawer
            ? {
                ...panel.paperSx,
                bgcolor: "background.paper",
                p: "12px",
              }
            : phone
              ? {
                  bgcolor: "background.paper",
                  p: "12px",
                  width: "100%",
                  maxWidth: "100%",
                  maxHeight: "70vh",
                  borderRadius: "12px 12px 0 0 !important",
                }
              : {
                  bgcolor: "background.paper",
                  p: "12px",
                  marginTop: "-2px",
                  borderRadius: "0px 0px 4px 4px !important",
                },
        }}
        transformOrigin={{
          vertical: phone ? "bottom" : mode === "bottom" ? "top" : "bottom",
          horizontal: "left",
        }}
      >
        {phone || drawer ? (
          <Stack
            direction="row"
            alignItems="center"
            gap={0.5}
            sx={{ pb: 1, flexShrink: 0 }}
          >
            {drawer ? (
              // Back to the experiment: the sheet closes and the drawer is
              // as it was.
              <Button
                size="small"
                onClick={onClose}
                data-testid="model-picker-back"
                startIcon={<Iconify icon="mdi:chevron-left" width={18} />}
                sx={{ flexShrink: 0, ml: -0.75, color: "text.secondary" }}
              >
                Back
              </Button>
            ) : null}
            <Typography
              component="h2"
              typography="s1"
              fontWeight="fontWeightSemiBold"
              noWrap
              sx={{ flex: 1, minWidth: 0 }}
            >
              Choose a model
            </Typography>
            <IconButton size="small" aria-label="Close" onClick={onClose}>
              <Iconify icon="mingcute:close-line" width={18} />
            </IconButton>
          </Stack>
        ) : null}
        <ShowComponent condition={onModelTypeChange}>
          <ChipSelector
            options={MODEL_TYPE_OPTIONS}
            value={modelType}
            onChange={onModelTypeChange}
            sx={{ mb: 1.5 }}
          />
        </ShowComponent>
        <Box
          data-testid="model-list-body"
          sx={{
            width: phone || drawer ? "100%" : fieldWidth - 26,
            minHeight: phone || drawer || collapsed ? 0 : 300,
            // As tall as its rows, so Show all follows the last one.
            ...(drawer && { flex: "0 1 auto" }),
            display: "flex",
            flexDirection: "column",
          }}
        >
          <ShowComponent
            condition={currentStep === MODEL_DROPDOWN_STEPS.MODELS}
          >
            {!searchDropdown && (
              <FormSearchField
                {...rest}
                autoComplete="off"
                autoFocus
                placeholder={MODEL_DROPDOWN_MESSAGES.SEARCH_PLACEHOLDER}
                type="text"
                size="small"
                hiddenLabel
                fullWidth
                onChange={(e) => setSearchQuery(e.target.value)}
                searchQuery={searchQuery}
                aria-describedby={id}
                sx={{
                  input: { color: "text.secondary" },
                  position: "sticky",
                  marginBottom: 1,
                  top: 0,
                  zIndex: 10,
                  backgroundColor: "background.paper",
                  "& .MuiOutlinedInput-root:hover .MuiOutlinedInput-notchedOutline":
                    {
                      borderColor: "action.hover",
                    },
                  "& .MuiOutlinedInput-root.Mui-focused .MuiOutlinedInput-notchedOutline":
                    {
                      borderColor: "action.hover",
                      borderWidth: "2px",
                    },
                }}
              />
            )}
            {!rest?.hideCreateLabel && (
              <MenuItem
                onClick={() => {
                  onClose();
                  onCustomModelClick?.();
                }}
                sx={{
                  px: "6px",
                  py: "6px",
                  borderRadius: "6px",
                  display: "flex",
                  alignItems: "center",
                  gap: 1,
                  minWidth: "350px",
                }}
              >
                <Iconify icon="solar:add-linear" width={16} />
                {/* One colour in both themes: a neutral action row. */}
                <Typography
                  variant="s1"
                  fontWeight="fontWeightMedium"
                  color="text.primary"
                >
                  Add custom model
                </Typography>
              </MenuItem>
            )}
            {keyTarget ? (
              <Stack
                data-testid="no-key-cta"
                direction="row"
                alignItems="center"
                gap={1}
                sx={{ px: "6px", pt: 0.5, pb: 1 }}
              >
                <Typography
                  typography="s1"
                  fontWeight="fontWeightMedium"
                  sx={{ flex: 1, minWidth: 0 }}
                >
                  {`Add ${/^[AEIOU]/i.test(keyTargetName) ? "an" : "a"} ${keyTargetName} key to run models`}
                </Typography>
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  onClick={addKey}
                  sx={{ flexShrink: 0 }}
                >
                  {`Add ${keyTargetName} key`}
                </Button>
              </Stack>
            ) : null}
            {showNoUsableModel &&
              (!keyTarget || creditsRoute !== CREDITS_ROUTE.NONE) && (
                <NoUsableModelNotice
                  creditsRoute={creditsRoute}
                  onLinkClick={onClose}
                  onAddKey={onAddKey}
                  hideAddKeyButton={sections.some(
                    (x) => x.kind === "needs-key",
                  )}
                  sx={{ px: "6px", pt: 0.5, pb: 1 }}
                />
              )}
            <ScrollingWrapper
              position={drawer ? undefined : position}
              width={phone || drawer ? undefined : fieldWidth - 26}
              scrollFunction={() => {
                if (isFetchingNextPage || isLoadingModelList) return;
                fetchNextPage();
              }}
              dependancies={[isFetchingNextPage, isLoadingModelList]}
              sx={{ flex: 1 }}
            >
              <>
                <ConnectedModelsPickerSection
                  enabled={showConnectedModels}
                  search={searchQuery ?? rest?.searchedValue ?? ""}
                  onManage={onClose}
                  onTest={(model, models) => {
                    onClose?.();
                    onTestConnectedModel?.(model, models);
                  }}
                />
                {isLoadingModelList && (
                  <Box>
                    <Skeleton variant="text" height={34} width={360} />
                    <Skeleton variant="text" height={34} width={360} />
                    <Skeleton variant="text" height={34} width={360} />
                  </Box>
                )}
                {!isLoadingModelList &&
                  shownSections.map((section) => {
                    const rows = section.items.map(({ option, index }) =>
                      renderRow(option, index, section.kind === "needs-key"),
                    );
                    if (section.kind === "plain")
                      return (
                        <React.Fragment key={section.key}>
                          {section.key === captionKey ? keyCaption : null}
                          {rows}
                        </React.Fragment>
                      );
                    const label =
                      section.kind === "ready" ? READY_HEADING : section.line;
                    // With the call to action above, the group says nothing
                    // more: the rows carry their lock icons.
                    if (keyTarget && section.kind === "needs-key")
                      return (
                        <Box key={section.key} role="group" aria-label={label}>
                          <Typography variant="s2" sx={visuallyHidden}>
                            {label}
                          </Typography>
                          {rows}
                        </Box>
                      );
                    return (
                      <Box key={section.key} role="group" aria-label={label}>
                        <Stack
                          direction="row"
                          alignItems="center"
                          gap={0.5}
                          sx={{ px: "6px", pt: 1, pb: 0.5 }}
                        >
                          <Typography
                            variant="s2"
                            color="text.secondary"
                            fontWeight="fontWeightMedium"
                          >
                            {label}
                          </Typography>
                          {section.kind === "needs-key" && (
                            <>
                              <Typography variant="s2" color="text.disabled">
                                ·
                              </Typography>
                              <Button
                                size="small"
                                variant="text"
                                aria-label={`${MODEL_DROPDOWN_MESSAGES.ADD_KEY} for ${providerDisplayName(section.provider)}`}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  handleOnClick(e, section.items[0].option);
                                }}
                                sx={{ minWidth: 0, px: 0.5, typography: "s2" }}
                              >
                                {MODEL_DROPDOWN_MESSAGES.ADD_KEY}
                              </Button>
                            </>
                          )}
                        </Stack>
                        {section.key === captionKey ? keyCaption : null}
                        {rows}
                      </Box>
                    );
                  })}
                {isFetchingNextPage && (
                  <Box>
                    <Skeleton variant="text" height={34} width={360} />
                    <Skeleton variant="text" height={34} width={360} />
                    <Skeleton variant="text" height={34} width={360} />
                  </Box>
                )}
              </>
            </ScrollingWrapper>
            {collapsed && lockedTotal > COLLAPSED_ROWS ? (
              <Button
                size="small"
                variant="text"
                onClick={() => setShowAll(true)}
                sx={{ alignSelf: "flex-start", typography: "s2" }}
              >
                {`Show all ${lockedTotal} models`}
              </Button>
            ) : null}
            {sections.some((x) => x.kind === "needs-key") ? (
              <Typography
                variant="s2"
                color="text.secondary"
                data-testid="supported-providers"
                sx={{ px: "6px", pt: 1, flexShrink: 0 }}
              >
                {SUPPORTED_PROVIDERS_LINE}
              </Typography>
            ) : null}
          </ShowComponent>

          <ShowComponent
            condition={
              currentStep === MODEL_DROPDOWN_STEPS.VOICES &&
              Array.isArray(localValue) &&
              localValue?.length > 0
            }
          >
            <Box
              sx={{ width: "100%", maxHeight: 350, overflowY: "auto", flex: 1 }}
            >
              <Grid
                container
                spacing={2}
                columns={3}
                sx={{ width: "100%", flex: 1 }}
              >
                {Array.isArray(localValue) &&
                  localValue.map((model, index) => (
                    <Grid item xs={1} key={model.value}>
                      <EachCustomVoiceModel
                        ref={(el) => (voicesRef.current[index] = el)}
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
            <Typography sx={{ color: "error.main", mt: 1 }} variant="s2">
              {validationError}
            </Typography>
          )}
          {showButtons && (
            <Stack marginY={"auto"}>
              <Divider sx={{ my: 0 }} />
              <Stack
                direction="row"
                spacing={1}
                sx={{
                  paddingX: 1.5,
                  paddingTop: 1.5,
                  bgcolor: "background.paper",
                  position: "sticky",
                  bottom: 0,
                  zIndex: 10,
                  justifyContent: "flex-end",
                }}
              >
                <Button
                  variant="outlined"
                  size="small"
                  onClick={handleClearClick}
                >
                  <Typography
                    variant="s2"
                    fontWeight="fontWeightMedium"
                    color="text.primary"
                  >
                    {currentStep === MODEL_DROPDOWN_STEPS.VOICES
                      ? "Back"
                      : "Clear"}
                  </Typography>
                </Button>
                <Button
                  variant="contained"
                  size="small"
                  color="primary"
                  onClick={handleAddClick}
                >
                  <Typography variant="s2" fontWeight="fontWeightMedium">
                    {allowSelectingVoices &&
                    currentStep === MODEL_DROPDOWN_STEPS.MODELS
                      ? "Next"
                      : "Add"}
                  </Typography>
                </Button>
              </Stack>
            </Stack>
          )}
        </Box>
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
  setSearchQuery: PropTypes.func,
  onChange: PropTypes.func,
  options: PropTypes.array,
  // A model name, or the selected models when `multiple` is set.
  value: PropTypes.oneOfType([PropTypes.string, PropTypes.array]),
  isLoadingModelList: PropTypes.bool,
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
  // The credits path the notice names (read by the caller).
  creditsRoute: PropTypes.oneOf(Object.values(CREDITS_ROUTE)),
  // Opens the provider key form from the empty state.
  onAddKey: PropTypes.func,
  onTestConnectedModel: PropTypes.func,
};
