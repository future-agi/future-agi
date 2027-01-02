import {
  Alert,
  Box,
  Button,
  IconButton,
  TextField,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import React, { useId, useState } from "react";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import axios, { endpoints } from "src/utils/axios";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import { ShowComponent } from "../show";
import SvgColor from "../svg-color";
import APIKeyReadOnlyView from "./APIKeyReadOnlyView";
import { Icon } from "@iconify/react";
import CustomModalAvatar from "./CustomModalAvatar";
import CustomModelPriceHistory from "./CustomModelPriceHistory";
import CustomModelPatternFields, {
  validMatchPattern,
  validMatchPriority,
} from "./CustomModelPatternFields";

// This form receives prices, matching and identity only, never a provider
// configuration.
const EditPricesForm = ({
  id,
  modelName,
  inputPrice,
  outputPrice,
  initialPattern,
  initialPriority,
  onClose,
}) => {
  const formId = useId();
  const queryClient = useQueryClient();
  const [prices, setPrices] = useState({
    input_token_cost: String(inputPrice ?? ""),
    output_token_cost: String(outputPrice ?? ""),
  });
  // Number inputs expose invalid typed text as an empty value. Keep it distinct
  // from an intentionally blank optional price using the browser validity flag.
  const [priceInputErrors, setPriceInputErrors] = useState({});
  const syncPriceInput = ({
    target: {
      name,
      value,
      validity: { badInput },
    },
  }) => {
    setPriceInputErrors((current) =>
      !!current[name] === badInput ? current : { ...current, [name]: badInput },
    );
    setPrices((current) =>
      current[name] === value ? current : { ...current, [name]: value },
    );
  };
  const [matchPattern, setMatchPattern] = useState(initialPattern ?? "");
  const [matchPriority, setMatchPriority] = useState(initialPriority ?? 0);
  const isValid =
    validMatchPattern(matchPattern) &&
    validMatchPriority(matchPriority) &&
    !Object.values(priceInputErrors).some(Boolean) &&
    Object.values(prices).every(
      (value) =>
        value.trim() === "" ||
        (Number.isFinite(Number(value)) && Number(value) >= 0),
    );
  const { mutate, isPending, isError, error } = useMutation({
    mutationFn: () =>
      // The edit contract takes the row's UUID `id`, not its user_model_id name.
      axios.patch(endpoints.settings.customModal.editCustomModel, {
        id,
        // Omitted prices keep their saved value, including legacy nulls.
        ...Object.fromEntries(
          Object.entries(prices)
            .filter(([, value]) => value.trim() !== "")
            .map(([field, value]) => [field, Number(value)]),
        ),
        match_pattern: matchPattern,
        match_priority: Number(matchPriority),
      }),
    onSuccess: () => {
      [
        "model-list",
        "custom-models",
        "customModals",
        "custom-model-prices",
      ].forEach((key) => queryClient.invalidateQueries({ queryKey: [key] }));
      enqueueSnackbar("Model prices updated successfully", {
        variant: "success",
      });
      onClose();
    },
  });
  const serverMessage = error?.response?.data?.message ?? error?.message;

  return (
    <ModalWrapper
      open
      title="Edit prices"
      subTitle={modelName}
      onClose={onClose}
      isValid={isValid}
      isLoading={isPending}
      actionBtnTitle="Save prices"
      actionBtnProps={{ form: formId }}
    >
      <Box
        component="form"
        id={formId}
        sx={{ display: "flex", flexDirection: "column", gap: 2 }}
        onSubmit={(event) => {
          event.preventDefault();
          event.stopPropagation();
          if (isValid && !isPending) mutate();
        }}
      >
        {isError && (
          <Alert severity="error">
            {typeof serverMessage === "string"
              ? serverMessage
              : "Could not update prices. Please try again."}
          </Alert>
        )}
        <CustomModelPatternFields
          pattern={matchPattern}
          priority={matchPriority}
          onPatternChange={setMatchPattern}
          onPriorityChange={setMatchPriority}
          disabled={isPending}
        />
        {[
          ["input_token_cost", "Input token cost per million tokens"],
          ["output_token_cost", "Output token cost per million tokens"],
        ].map(([field, label]) => (
          <TextField
            key={field}
            label={label}
            type="number"
            size="small"
            fullWidth
            disabled={isPending}
            inputProps={{ min: 0, step: "any" }}
            value={prices[field]}
            name={field}
            // React onChange skips input events when both edits expose value="".
            onInput={syncPriceInput}
            onChange={syncPriceInput}
          />
        ))}
      </Box>
      {/* Kept outside the prices form: it has its own submit. */}
      <CustomModelPriceHistory modelId={id} />
    </ModalWrapper>
  );
};

EditPricesForm.propTypes = {
  id: PropTypes.string.isRequired,
  modelName: PropTypes.string,
  initialPattern: PropTypes.string,
  initialPriority: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  inputPrice: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  outputPrice: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  onClose: PropTypes.func.isRequired,
};

const CustomModalKeyCard = ({ data, onDeleteClick }) => {
  const queryClient = useQueryClient();
  const { role } = useAuthContext();
  const canEditPrices = !!RolePermission.API_KEYS[PERMISSIONS.CREATE][role];
  // An organization-level model (one saved without a workspace) is read-only
  // in a workspace: the server refuses every change and leaves out its key.
  const readOnly = !!data?.read_only;
  const [openPrices, setOpenPrices] = useState(false);
  const [openModal, setOpenModal] = useState(false);
  const theme = useTheme();
  const modelName =
    data?.userModelId ??
    data?.user_model_id ??
    data?.modelName ??
    data?.model_name ??
    "";
  const configJson = data?.configJson ?? data?.config_json ?? null;
  const inputTokenCost = data?.inputTokenCost ?? data?.input_token_cost;
  const outputTokenCost = data?.outputTokenCost ?? data?.output_token_cost;
  const hasConfigJson =
    !!configJson &&
    (typeof configJson !== "object" || Object.keys(configJson).length > 0);

  const { mutate: updateCustomModel } = useMutation({
    /**
     *
     * @param {Object} d
     * @returns
     */
    mutationFn: ({ configJson, payload }) => {
      return axios.patch(endpoints.settings.customModal.editCustomModel, {
        ...payload,
        id: data.id,
        config_json: configJson,
      });
    },
    onSuccess: () => {
      enqueueSnackbar("Custom model updated successfully", {
        variant: "success",
      });
      queryClient.invalidateQueries({ queryKey: ["model-list"] });
      queryClient.invalidateQueries({ queryKey: ["custom-models"] });
      queryClient.invalidateQueries({ queryKey: ["customModals"] });
      setOpenModal(false);
    },
  });

  const onSubmit = ({ configJson: submittedConfigJson, payload }) => {
    const newConfigJson = { ...submittedConfigJson };
    /// if this was custom provider we need to always send customProvider true
    if (
      configJson?.customProvider ||
      configJson?.custom_provider ||
      submittedConfigJson?.customProvider ||
      submittedConfigJson?.custom_provider
    ) {
      newConfigJson.custom_provider = true;
    }
    updateCustomModel({
      configJson: newConfigJson,
      payload,
    });
  };

  const handleFormSubmit = (formData) => {
    let configJson;
    try {
      configJson = JSON.parse(formData?.key);
    } catch (error) {
      enqueueSnackbar("Invalid JSON", {
        variant: "error",
      });
      return;
    }
    const payload = {
      model_name: modelName,
      input_token_cost: inputTokenCost,
      output_token_cost: outputTokenCost,
    };
    onSubmit({ ...formData, configJson, payload });
  };

  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: (theme) => theme.spacing(1),
        backgroundColor: "background.paper",
        padding: (theme) => theme.spacing(2),
        display: "flex",
        flexDirection: "column",
        gap: (theme) => theme.spacing(2),
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          width: "100%",
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: (theme) => theme.spacing(1.5),
          }}
        >
          {/* Avatar Circle */}
          <CustomModalAvatar text={modelName} />

          {/* Title + Subtitle Column */}
          <Box sx={{ display: "flex", flexDirection: "column" }}>
            <Typography
              typography="s1"
              fontWeight="fontWeightMedium"
              color="text.primary"
            >
              {modelName}
            </Typography>
          </Box>
        </Box>

        {hasConfigJson ? (
          <Icon
            icon="gg-check-o"
            width={14}
            height={14}
            style={{
              color: theme.palette.green[400],
              marginRight: "2px",
              marginLeft: "0px",
            }}
          />
        ) : readOnly ? null : (
          <Box sx={{ display: "flex", alignItems: "center", flexShrink: 0 }}>
            <Button
              variant="contained"
              size="small"
              color="primary"
              sx={{
                minWidth: "90px",
              }}
              onClick={() => setOpenModal(true)}
            >
              {"Add"}
            </Button>
            {/* The bin of a stored configuration sits in its box below. */}
            <Tooltip title="Delete">
              <IconButton size="small" onClick={onDeleteClick}>
                <SvgColor
                  src="/assets/icons/ic_delete.svg"
                  sx={{ color: "text.disabled", width: 20, height: 20 }}
                />
              </IconButton>
            </Tooltip>
          </Box>
        )}
      </Box>
      {readOnly ? (
        <Typography typography="s2" color="text.secondary">
          Shared by the whole organization. It can&apos;t be changed in a
          workspace.
        </Typography>
      ) : (
        <Button
          variant="outlined"
          size="small"
          sx={{ alignSelf: "flex-start" }}
          disabled={!canEditPrices}
          onClick={() => setOpenPrices(true)}
        >
          Edit prices
        </Button>
      )}
      {openPrices && canEditPrices && (
        <EditPricesForm
          id={data.id}
          modelName={modelName}
          inputPrice={inputTokenCost}
          outputPrice={outputTokenCost}
          initialPattern={data?.matchPattern ?? data?.match_pattern}
          initialPriority={data?.matchPriority ?? data?.match_priority}
          onClose={() => setOpenPrices(false)}
        />
      )}
      {/* Without a stored configuration only the editor "Add" opens. */}
      <ShowComponent condition={hasConfigJson || openModal}>
        <APIKeyReadOnlyView
          isJsonKey={true}
          showJsonField={hasConfigJson}
          openModal={openModal}
          setOpenModal={setOpenModal}
          keyValue={configJson}
          provider={{
            ...data,
            maskedKey: configJson,
            logoUrl: "",
            displayName: modelName,
            display_name: modelName,
            type: "json",
            hasKey: true,
          }}
          onSubmit={handleFormSubmit}
          onDeleteClick={onDeleteClick}
        />
      </ShowComponent>
    </Box>
  );
};

CustomModalKeyCard.propTypes = {
  key: PropTypes.any,
  data: PropTypes.object,
  onDeleteClick: PropTypes.func,
};

export default CustomModalKeyCard;
