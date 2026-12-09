import { Box } from "@mui/material";
import { useInfiniteQuery, useQueryClient } from "@tanstack/react-query";
import React, { useEffect, useMemo, useRef, useState } from "react";
import { useDebounce } from "src/hooks/use-debounce";
import axios, { endpoints } from "src/utils/axios";
import PropTypes from "prop-types";
import ShowModelDropdown from "./ShowModelDropdown";
import ConnectedAccountTestDialog from "src/sections/gateway/providers/ConnectedAccountTestDialog";
import SearchField from "./SearchField";
import KeysDrawer from "./KeysDrawer";
import { ShowComponent } from "../show";
import ModelButtonField from "./ModelButtonField";
import AddCustomModal from "src/pages/dashboard/settings/AddCustomModal";
import { normalizeModelOption } from "./common";
import {
  isManagedEligible,
  omitContractFields,
  pickContractFields,
} from "src/sections/develop-detail/Common/modelAccess";
import { getRandomId } from "src/utils/utils";
import { noModelUsable, useFutureAgiCreditsRoute } from "./noUsableModel";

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
  onClick = () => {},
  extraParams = {},
  customTrigger,
  onModelTypeChange,
  modelType,
  // Pick the first model that runs without the user's own key when nothing
  // is chosen yet.
  preselectManaged = false,
  // Told when the model list opens or closes.
  onOpenChange,
  // Filter ``shrink`` out of ``rest`` — see rhf-text-field.jsx note.
  // eslint-disable-next-line no-unused-vars
  shrink: _shrink,
  ...rest
}) => {
  const btnRef = useRef(null);
  const inputRef = useRef(null);
  const queryClient = useQueryClient();
  const [isFocus, setIsFocus] = useState(false);
  const [openDropdown, setOpenDropdown] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  // A Connected Accounts row in the list opens this test; it lives outside
  // the list's popover so closing the list keeps the test open.
  const [connectedTest, setConnectedTest] = useState(null);
  const search = useDebounce(searchQuery.trim(), 400);
  useEffect(() => {
    onOpenChange?.(openDropdown);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openDropdown]);

  const [modalState, setModalState] = useState({
    type: null, // 'keys' | 'custom'
    data: null,
    isOpen: false,
  });

  const onConfigOpen = (model) => {
    // A model funded by Future AGI credits never goes to provider-key setup,
    // whether the caller handles it (onModelConfigOpen) or KeysDrawer does.
    if (isManagedEligible(model)) return;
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

  // The key form with no model behind it (the empty state's Add key).
  const openKeyForm = () => {
    setModalState({ type: "keys", data: null, isOpen: true });
  };

  const {
    data: modelList,
    isLoading: isLoadingModelList,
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
          search: search,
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
    const filtered =
      modelList?.pages.reduce(
        (acc, curr) => [
          ...acc,
          ...(curr.data.results || []).map(normalizeModelOption),
        ],
        [],
      ) || [];
    return filtered.length > 0
      ? filtered
      : search
        ? [{ label: "No model found", value: "no", disabled: true }]
        : [{ label: "No model provided", value: "no", disabled: true }];
  }, [modelList?.pages, search]);

  // Read whether Future AGI credits are on (and which gateway path serves
  // them) only while the open menu shows that no model can run.
  const creditsRoute = useFutureAgiCreditsRoute({
    enabled: openDropdown && !isLoadingModelList && noModelUsable(options),
  });

  const handleOnChange = (e, clear) => {
    if (rest?.multiple) {
      if (clear) {
        onChange({ target: { value: [] } });
      } else {
        onChange(e);
      }
      return;
    }
    let value = {};
    if (clear) {
      value = {
        model_name: "",
        providers: "",
        isAvailable: false,
        logoUrl: "",
        id: "",
        type: "",
      };
    } else {
      const { modelName, providers, isAvailable, logoUrl, id, type } =
        e.target.option;
      value = {
        model_name: modelName,
        providers,
        isAvailable,
        logoUrl,
        id,
        type,
        // Keep the server's access verdict (credential mode and payer) with
        // the picked model; rows without it add nothing.
        ...pickContractFields(e.target.option),
      };
    }

    onChange({ target: { value: value } });
  };

  // Default model: when nothing is chosen, the first loaded model that runs
  // without the user's own key. Once per mount, never over a choice.
  const preselectedRef = useRef(false);
  useEffect(() => {
    if (!preselectManaged || preselectedRef.current) return;
    if (isLoadingModelList || search) return;
    const empty = Array.isArray(value) ? value.length === 0 : !value;
    if (!empty) {
      preselectedRef.current = true;
      return;
    }
    const managed = options.find(
      (option) => option?.value !== "no" && isManagedEligible(option),
    );
    if (!managed) return;
    preselectedRef.current = true;
    if (rest?.multiple) {
      onChange({
        target: {
          value: [
            {
              id: getRandomId(),
              value: managed.model_name,
              logoUrl: managed.logoUrl ?? "",
              providers: managed.providers ?? "",
            },
          ],
        },
      });
      return;
    }
    handleOnChange({ target: { option: managed } });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [preselectManaged, isLoadingModelList, search, options, value]);

  // A provider key was saved in the key form opened from a model's Add key:
  // refresh the list, close the form, and pick the model that asked for it.
  const handleKeySaved = (provider) => {
    const pending = modalState.type === "keys" ? modalState.data : null;
    if (
      !pending ||
      String(provider ?? "").toLowerCase() !==
        String(pending.providers ?? "").toLowerCase()
    ) {
      return;
    }
    queryClient.invalidateQueries({ queryKey: ["model-list"] });
    setModalState({ type: null, data: null, isOpen: false });
    setOpenDropdown(false);
    setOpenSelectModel?.(false);
    // The row was read before the key existed: its stale verdict stays out.
    const model = {
      ...omitContractFields(pending),
      isAvailable: true,
      is_available: true,
    };
    if (rest?.multiple) {
      const current = Array.isArray(value) ? value : [];
      if (current.some((v) => v?.value === model.model_name)) return;
      onChange({
        target: {
          value: [
            ...current,
            {
              id: getRandomId(),
              value: model.model_name,
              logoUrl: model.logoUrl ?? "",
              providers: model.providers ?? "",
            },
          ],
        },
      });
      return;
    }
    handleOnChange({ target: { option: model } });
  };

  useMemo(() => {
    if (!openDropdown) {
      setSearchQuery("");
    }
  }, [openDropdown]);

  useMemo(() => {
    if (openSelectModel) {
      setOpenDropdown(true);
    }
  }, [openSelectModel]);

  const id = useMemo(
    () => (openDropdown || isFocus ? `model-popper` : undefined),
    [isFocus, openDropdown],
  );

  return (
    <>
      <Box sx={{ ...(isModalContainer ? { flexGrow: 1 } : {}) }}>
        <ShowComponent condition={searchDropdown}>
          <Box ref={btnRef} aria-describedby={id} sx={{ display: "block" }}>
            <SearchField
              ref={inputRef}
              label={"Search Model"}
              searchedValue={searchQuery}
              setSearchedValue={setSearchQuery}
              getValue={
                rest?.multiple ? value?.map((v) => v?.value)?.join(", ") : value
              }
              onClick={onClick}
              onChange={handleOnChange}
              isFocus={isFocus}
              setIsFocus={setIsFocus}
              setOpenDropdown={setOpenDropdown}
              openDropdown={openDropdown}
              size="small"
              sx={inputSx}
              logoUrl={modelDetail?.logoUrl}
              provider={modelDetail?.providers ?? modelDetail?.provider}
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
        <ShowComponent condition={!!customTrigger}>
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
          setSearchQuery={setSearchQuery}
          onChange={handleOnChange}
          options={options}
          value={rest?.multiple ? value : value || ""}
          isLoadingModelList={isLoadingModelList}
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
          creditsRoute={creditsRoute}
          onAddKey={openKeyForm}
          onTestConnectedModel={(model, models) =>
            setConnectedTest({ model, models })
          }
          {...rest}
        />
      </Box>
      <ConnectedAccountTestDialog
        open={Boolean(connectedTest)}
        onClose={() => setConnectedTest(null)}
        models={connectedTest?.models}
        initialModelKey={connectedTest?.model?.id}
        showManageLink
      />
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
        onKeySaved={handleKeySaved}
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
        // options-truth L3 G8 P4: a stored custom model shows up in the
        // model list right away (models_list returns it with its prices).
        onRefresh={() =>
          queryClient.invalidateQueries({ queryKey: ["model-list"] })
        }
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
  // A model name, or the selected models when `multiple` is set.
  value: PropTypes.oneOfType([PropTypes.string, PropTypes.array]),
  // Multi-select fields (TTS / STT / image models) pass one detail per model.
  modelDetail: PropTypes.oneOfType([PropTypes.object, PropTypes.array]),
  hoverPlacement: PropTypes.string,
  openSelectModel: PropTypes.bool,
  setOpenSelectModel: PropTypes.func,
  onModelConfigOpen: PropTypes.func,
  inputSx: PropTypes.object,
  showButtons: PropTypes.bool,
  excludeCustomProviders: PropTypes.bool,
  onClick: PropTypes.func,
  extraParams: PropTypes.object,
  customTrigger: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  onModelTypeChange: PropTypes.func,
  modelType: PropTypes.string,
  preselectManaged: PropTypes.bool,
  onOpenChange: PropTypes.func,
  shrink: PropTypes.bool,
};
