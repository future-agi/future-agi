import { Box } from "@mui/material";
import { useInfiniteQuery } from "@tanstack/react-query";
import React, { useEffect, useMemo, useRef, useState } from "react";
import { useDebounce } from "src/hooks/use-debounce";
import axios, { endpoints } from "src/utils/axios";
import PropTypes from "prop-types";
import ShowModelDropdown from "./ShowModelDropdown";
import SearchField from "./SearchField";
import KeysDrawer from "./KeysDrawer";
import { ShowComponent } from "../show";
import ModelButtonField from "./ModelButtonField";
import AddCustomModal from "src/pages/dashboard/settings/AddCustomModal";
import { normalizeModelOption } from "./common";
import {
  ThinkingLevelPill,
  filterCatalogModels,
  resolveModelReasoningCapabilities,
} from "src/components/model-picker";

const CustomModelDropdown = ({
  isModalContainer = false,
  buttonTitle = "Select Model",
  buttonIcon,
  searchDropdown,
  disabledClick = false,
  disabledHover = false,
  onChange,
  value,
  hoverPlacement = "bottom",
  modelDetail,
  openSelectModel = false,
  setOpenSelectModel,
  onModelConfigOpen,
  inputSx,
  showButtons = false,
  excludeCustomProviders = false,
  allowTuringModels = false,
  onClick = () => {},
  extraParams = {},
  customTrigger,
  onModelTypeChange,
  modelType,
  // Optional inline Thinking Level pill beside the model selector
  showThinkingLevel = false,
  thinkingLevel = null,
  onThinkingLevelChange,
  thinkingLevels,
  thinkingCompact = false,
  showThinkingWhenUnsupported = false,
  // Filter ``shrink`` out of ``rest`` — see rhf-text-field.jsx note.
  // eslint-disable-next-line no-unused-vars
  shrink: _shrink,
  ...rest
}) => {
  const btnRef = useRef(null);
  const inputRef = useRef(null);
  const [isFocus, setIsFocus] = useState(false);
  const [openDropdown, setOpenDropdown] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const search = useDebounce(searchQuery.trim(), 400);

  const [modalState, setModalState] = useState({
    type: null, // 'keys' | 'custom'
    data: null,
    isOpen: false,
  });

  const onConfigOpen = (model) => {
    if (onModelConfigOpen) {
      onModelConfigOpen(model);
      return;
    }
    setModalState((existing) => ({
      ...existing,
      type: "keys",
      data: model,
      isOpen: true,
    }));
  };

  const handleCustomModelClick = () => {
    setModalState((existing) => ({
      ...existing,
      type: "keys",
      isOpen: true,
    }));
    setOpenDropdown(false);
  };

  const {
    data: modelList,
    isLoading: isLoadingModelList,
    isFetching: isFetchingModelList,
    hasNextPage,
    fetchNextPage,
    isFetchingNextPage,
  } = useInfiniteQuery({
    queryKey: [
      "model-list",
      search,
      excludeCustomProviders,
      JSON.stringify(extraParams || {}),
    ],
    queryFn: ({ pageParam }) =>
      axios.get(endpoints.develop.modelList, {
        params: {
          page: pageParam,
          search,
          ...extraParams,
          ...(excludeCustomProviders && {
            exclude_providers: "custom",
          }),
        },
      }),
    getNextPageParam: (o) => (o.data.next ? o.data.current_page + 1 : null),
    initialPageParam: 1,
  });

  const options = useMemo(() => {
    const raw =
      modelList?.pages.reduce(
        (acc, curr) => [
          ...acc,
          ...(curr.data.results || []).map(normalizeModelOption),
        ],
        [],
      ) || [];
    const filtered = filterCatalogModels(raw, {
      allowTuringModels: Boolean(allowTuringModels),
    });
    return filtered.length > 0
      ? filtered
      : search
        ? [{ label: "No model found", value: "no", disabled: true }]
        : [{ label: "No model provided", value: "no", disabled: true }];
  }, [modelList?.pages, search, allowTuringModels]);

  const handleOnChange = (e, clear) => {
    if (rest?.multiple) {
      if (clear) {
        onChange({ target: { value: [] } });
      } else {
        onChange(e);
      }
      return;
    }
    let nextValue = {};
    const rawOpt =
      e?.target?.option && typeof e.target.option === "object"
        ? e.target.option
        : e?.target?.value && typeof e.target.value === "object"
          ? e.target.value
          : null;
    const resolvedModelName = rawOpt?.modelName || rawOpt?.model_name || "";
    if (clear || !rawOpt || !resolvedModelName) {
      nextValue = {
        model_name: "",
        providers: "",
        isAvailable: false,
        logoUrl: "",
        id: "",
        type: "",
      };
    } else {
      const {
        providers,
        isAvailable,
        logoUrl,
        id,
        type,
        credential_mode,
        payer,
        supports_reasoning,
        reasoning_levels,
      } = rawOpt;
      nextValue = {
        model_name: resolvedModelName,
        providers: providers ?? "",
        isAvailable: Boolean(isAvailable),
        logoUrl: logoUrl ?? "",
        id: id ?? "",
        type: type ?? "",
        ...(credential_mode !== undefined && { credential_mode }),
        ...(payer !== undefined && { payer }),
        ...(supports_reasoning !== undefined && { supports_reasoning }),
        ...(Array.isArray(reasoning_levels) && { reasoning_levels }),
      };
    }

    onChange({ target: { value: nextValue } });
  };

  useEffect(() => {
    if (!openDropdown) {
      setSearchQuery("");
    }
  }, [openDropdown]);

  useEffect(() => {
    if (openSelectModel) {
      setOpenDropdown(true);
    }
  }, [openSelectModel]);

  const id = useMemo(
    () => (openDropdown || isFocus ? "model-popper" : undefined),
    [isFocus, openDropdown],
  );

  const selectedOption = useMemo(() => {
    if (rest?.multiple || !value) return null;
    const match = options.find(
      (o) => o?.value !== "no" && (o.model_name === value || o.modelName === value),
    );
    if (match) return match;
    if (modelDetail && typeof modelDetail === "object" && !Array.isArray(modelDetail)) {
      return { ...modelDetail, model_name: modelDetail.model_name || value };
    }
    return { model_name: value };
  }, [rest?.multiple, value, options, modelDetail]);

  const reasoningCaps = useMemo(
    () =>
      resolveModelReasoningCapabilities(selectedOption || value, {
        explicitLevels: thinkingLevels,
      }),
    [selectedOption, value, thinkingLevels],
  );

  return (
    <>
      <Box
        sx={{
          ...(isModalContainer ? { flexGrow: 1, minWidth: 0 } : {}),
          ...(showThinkingLevel && !rest?.multiple
            ? { display: "flex", alignItems: "center", gap: 0.75, minWidth: 0 }
            : {}),
        }}
      >
        <Box sx={{ flex: showThinkingLevel ? 1 : undefined, minWidth: 0 }}>
          <ShowComponent condition={Boolean(searchDropdown)}>
            <Box ref={btnRef} aria-describedby={id} sx={{ display: "block" }}>
              <SearchField
                id={id}
                ref={inputRef}
                label="Search Model"
                getValue={
                  rest?.multiple
                    ? Array.isArray(value)
                      ? value.map((v) => v?.value).join(", ")
                      : ""
                    : value
                }
                onChange={handleOnChange}
                searchedValue={searchQuery}
                setSearchedValue={setSearchQuery}
                isFocus={isFocus}
                setIsFocus={setIsFocus}
                setOpenDropdown={setOpenDropdown}
                openDropdown={openDropdown}
                size="small"
                logoUrl={modelDetail?.logoUrl}
                provider={modelDetail?.providers}
                onClick={onClick}
                sx={inputSx}
                InputLabelProps={{
                  shrink: true,
                  style: {
                    paddingLeft: 2,
                    paddingRight: 2,
                    flexDirection: "row",
                    background: "var(--bg-paper)",
                  },
                }}
                {...rest}
              />
            </Box>
          </ShowComponent>
          <ShowComponent condition={!searchDropdown && !customTrigger}>
            <ModelButtonField
              isModalContainer={isModalContainer}
              disabledHover={disabledHover}
              openDropdown={openDropdown}
              value={value}
              modelDetail={modelDetail}
              hoverPlacement={hoverPlacement}
              disabledClick={disabledClick}
              setOpenDropdown={setOpenDropdown}
              buttonIcon={buttonIcon}
              buttonTitle={buttonTitle}
              onClick={onClick}
            />
            <Box
              ref={btnRef}
              aria-describedby={id}
              sx={{ display: "block", height: "0px" }}
            />
          </ShowComponent>
          <ShowComponent condition={Boolean(customTrigger)}>
            <Box ref={btnRef} aria-describedby={id}>
              {typeof customTrigger === "function"
                ? customTrigger({
                    openDropdown,
                    setOpenDropdown,
                    value,
                    modelDetail,
                  })
                : customTrigger}
            </Box>
          </ShowComponent>
        </Box>

        {showThinkingLevel && !rest?.multiple && (
          <ThinkingLevelPill
            value={thinkingLevel}
            onChange={onThinkingLevelChange}
            levels={reasoningCaps.levels}
            supportsReasoning={reasoningCaps.supportsReasoning}
            modelName={typeof value === "string" ? value : ""}
            disabled={disabledClick}
            compact={thinkingCompact}
            showWhenUnsupported={showThinkingWhenUnsupported}
          />
        )}

        <ShowModelDropdown
          open={openDropdown}
          onClose={() => {
            setOpenDropdown(false);
            setOpenSelectModel?.(false);
          }}
          id={id}
          searchDropdown={searchDropdown}
          setIsFocus={setIsFocus}
          searchedValue={searchQuery}
          debouncedSearch={search}
          setSearchQuery={setSearchQuery}
          onChange={handleOnChange}
          options={options}
          value={rest?.multiple ? value : value || ""}
          isLoadingModelList={isLoadingModelList}
          isFetchingModelList={Boolean(isFetchingModelList && !isFetchingNextPage)}
          hasNextPage={hasNextPage}
          fetchNextPage={fetchNextPage}
          isFetchingNextPage={isFetchingNextPage}
          ref={rest?.modelContainerRef ?? btnRef}
          inputRef={inputRef}
          disableClickOutside={modalState.type === "keys"}
          openKeyConfig={modalState.data}
          onConfigOpen={onConfigOpen}
          onCustomModelClick={handleCustomModelClick}
          showIcon={rest?.showIcon}
          iconUrl={modelDetail?.logoUrl}
          showButtons={showButtons}
          onModelTypeChange={onModelTypeChange}
          modelType={modelType}
          {...rest}
        />
      </Box>
      <KeysDrawer
        open={modalState.type === "keys" && modalState.isOpen}
        selectedModel={modalState.type === "keys" ? modalState.data : null}
        onClose={() => {
          setOpenDropdown(true);
          setModalState(() => ({
            type: null,
            data: null,
            isOpen: false,
          }));
        }}
        onAddCustomModel={() => {
          setModalState((existing) => ({
            ...existing,
            type: "custom",
            isOpen: true,
          }));
        }}
      />
      <AddCustomModal
        open={modalState.type === "custom" && modalState.isOpen}
        onClose={() => {
          setModalState((existing) => ({
            ...existing,
            type: "keys",
            isOpen: true,
          }));
        }}
        data={null}
        edit={false}
      />
    </>
  );
};

export default CustomModelDropdown;

CustomModelDropdown.propTypes = {
  isModalContainer: PropTypes.bool,
  buttonTitle: PropTypes.string,
  buttonIcon: PropTypes.any,
  searchDropdown: PropTypes.bool,
  disabledClick: PropTypes.bool,
  disabledHover: PropTypes.bool,
  onChange: PropTypes.func,
  value: PropTypes.oneOfType([PropTypes.string, PropTypes.array]),
  modelDetail: PropTypes.oneOfType([PropTypes.object, PropTypes.array]),
  hoverPlacement: PropTypes.string,
  openSelectModel: PropTypes.bool,
  setOpenSelectModel: PropTypes.func,
  onModelConfigOpen: PropTypes.func,
  inputSx: PropTypes.object,
  showButtons: PropTypes.bool,
  excludeCustomProviders: PropTypes.bool,
  allowTuringModels: PropTypes.bool,
  onClick: PropTypes.func,
  extraParams: PropTypes.object,
  customTrigger: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  onModelTypeChange: PropTypes.func,
  modelType: PropTypes.string,
  showThinkingLevel: PropTypes.bool,
  thinkingLevel: PropTypes.string,
  onThinkingLevelChange: PropTypes.func,
  thinkingLevels: PropTypes.arrayOf(PropTypes.string),
  thinkingCompact: PropTypes.bool,
  showThinkingWhenUnsupported: PropTypes.bool,
  shrink: PropTypes.bool,
};
