import { Box, Button, Collapse, IconButton, Typography } from "@mui/material";
import SideDrawer from "src/components/side-drawer";
import React, { useState } from "react";
import { useConditionalNodeStore } from "../../states";
import PropTypes from "prop-types";
import { useMutation, useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { useParams } from "react-router";
import DynamicColumnSkeleton from "../DynamicColumnSkeleton";
import { ShowComponent } from "../../../../components/show";
import PreviewAddColumn from "../PreviewAddColumn";
import { useDatasetColumnConfig } from "src/api/develop/develop-detail";
import ConditionalNodeMainForm from "./ConditionalNodeMainForm";
import { FormProvider, useForm } from "react-hook-form";
import {
  _transformDynamicColumnConfig,
  getConditionalNodeDefaultValues,
  getConditionalNodeValidation,
  resolveRunPromptBranchConfig,
} from "./common";
import { RunPromptForm } from "../../RunPrompt/RunPrompt";
import { RetrievalChild } from "../Retrieval/Retrieval";
import { ExtractEntitiesChild } from "../ExtractEntities/ExtractEntities";
import { ExtractJsonKeyChild } from "../ExtractJsonKey/ExtractJsonKey";
import Iconify from "src/components/iconify";
import {
  CODE_COLUMNS_DISABLED_REASON,
  conditionalConfigUsesCode,
} from "../ExecuteCode/codeDisabled";
import { ClassificationChild } from "../Classification/Classification";
import { AddColumnApiCallChild } from "../AddColumnApiCall/AddColumnApiCall";
import { zodResolver } from "@hookform/resolvers/zod";
import _ from "lodash";
import { transformParameterType } from "../../RunPrompt/common";
const FORM_COMPONENTS = {
  run_prompt: RunPromptForm,
  retrieval: RetrievalChild,
  extract_entities: ExtractEntitiesChild,
  extract_json: ExtractJsonKeyChild,
  // the capability contract: no Execute Custom Code branch form (custom code is off).
  classification: ClassificationChild,
  api_call: AddColumnApiCallChild,
};

// New separate component for rendering forms with useQuery
const FormRenderer = ({
  openForm,
  formControls,
  allColumns,
  onFormSubmit,
  onClose,
}) => {
  const config = formControls.getValues(
    `config.${openForm?.index}.branchNodeConfig.config`,
  );

  const transformedInitialData = config
    ? _transformDynamicColumnConfig(openForm.formType, config, allColumns)
    : config;

  const runPromptConfig = resolveRunPromptBranchConfig(transformedInitialData);
  const model = transformedInitialData?.model;
  const provider = runPromptConfig?.providers;
  const modelType = runPromptConfig?.model_type || runPromptConfig?.modelType;

  const { data: modelParams, isLoading: isLoadingModelParams } = useQuery({
    queryKey: ["model-params", model, provider, modelType],
    queryFn: () =>
      axios.get(endpoints.develop.modelParams, {
        params: {
          model: model,
          provider: provider,
          model_type: modelType,
        },
      }),
    enabled: !!(
      model &&
      provider &&
      modelType &&
      openForm?.formType === "run_prompt"
    ),
    select: (d) => d.data?.result,
  });
  if (!openForm) return null;

  const FormComponent = FORM_COMPONENTS[openForm.formType];
  if (!FormComponent) return null;

  const transformedModelParamsSliders = modelParams?.sliders?.map((item) => {
    const camelKey = _.camelCase(item?.label);
    const snakeKey = _.snakeCase(item?.label);
    const savedValue =
      runPromptConfig?.[camelKey] !== undefined
        ? runPromptConfig[camelKey]
        : runPromptConfig?.[snakeKey];
    if (savedValue !== undefined) {
      return {
        ...item,
        id: camelKey,
        value: savedValue,
      };
    }
    return item;
  });

  const finalTransformation = {
    sliders: transformedModelParamsSliders ?? [],
    ...(modelParams?.booleans && {
      booleans: transformParameterType(
        modelParams?.booleans,
        runPromptConfig,
        "booleans",
      ),
    }),
    ...(modelParams?.dropdowns && {
      dropdowns: transformParameterType(
        modelParams?.dropdowns,
        runPromptConfig,
        "dropdowns",
      ),
    }),
  };

  if (
    openForm?.formType === "run_prompt" &&
    isLoadingModelParams &&
    transformedModelParamsSliders === undefined
  )
    return null;

  return (
    <FormComponent
      onClose={onClose}
      open
      onFormSubmit={onFormSubmit}
      initialData={transformedInitialData}
      initialModelParams={finalTransformation}
    />
  );
};

FormRenderer.propTypes = {
  openForm: PropTypes.shape({
    formType: PropTypes.string.isRequired,
    index: PropTypes.number.isRequired,
  }),
  formControls: PropTypes.object.isRequired,
  allColumns: PropTypes.array,
  onFormSubmit: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

const ConditionalNodeV2Child = ({ editId, initialData }) => {
  const { dataset } = useParams();
  const allColumns = useDatasetColumnConfig(dataset);
  const [openForm, setOpenForm] = useState(null);

  const formControls = useForm({
    defaultValues: getConditionalNodeDefaultValues(initialData, allColumns),
    resolver: zodResolver(
      getConditionalNodeValidation(allColumns, Boolean(editId)),
    ),
  });
  const {
    mutate: preview,
    isPending: isPreviewPending,
    data: previewData,
  } = useMutation({
    mutationFn: (data) => {
      return axios.post(
        endpoints.develop.addColumns.preview(dataset, "conditional"),
        data,
      );
    },
    mutationKey: "conditional-node-preview",
  });

  const onFormSubmit = (data) => {
    let finalData = data;
    if (openForm.formType === "run_prompt") {
      finalData = _.mapKeys(data?.config, (v, k) => _.camelCase(k));
    }
    formControls.setValue(
      `config.${openForm.index}.branchNodeConfig.config`,
      finalData,
    );
    setOpenForm(null);
  };

  return (
    <FormProvider {...formControls}>
      <Box sx={{ display: "flex", height: "100vh", minWidth: "550px" }}>
        <Box
          sx={{
            display: "flex",
            wordWrap: "break-word",
            overflowY: "auto",
            height: "90vh",
          }}
        >
          <PreviewAddColumn open={previewData} previewData={previewData} />
        </Box>
        <Collapse orientation="horizontal" in={!openForm}>
          <ConditionalNodeMainForm
            preview={preview}
            isPreviewPending={isPreviewPending}
            editId={editId}
            setOpenForm={setOpenForm}
          />
        </Collapse>
        <Collapse orientation="horizontal" in={Boolean(openForm)}>
          <FormRenderer
            openForm={openForm}
            formControls={formControls}
            allColumns={allColumns}
            onFormSubmit={onFormSubmit}
            onClose={() => setOpenForm(null)}
          />
        </Collapse>
      </Box>
    </FormProvider>
  );
};

ConditionalNodeV2Child.propTypes = {
  editId: PropTypes.string,
  initialData: PropTypes.object,
};

// the capability contract: a conditional column with a code branch cannot be tested,
// edited or re-run (custom code is off); its values stay readable.
const CodeBranchLocked = ({ onClose }) => (
  <Box
    data-testid="conditional-code-disabled"
    sx={{
      padding: "20px",
      display: "flex",
      flexDirection: "column",
      gap: 2,
      width: "550px",
    }}
  >
    <Box
      sx={{
        display: "flex",
        justifyContent: "space-between",
        alignItems: "center",
      }}
    >
      <Typography fontWeight={700} color="text.secondary">
        Edit Conditional Node
      </Typography>
      <IconButton aria-label="Close panel" onClick={onClose} size="small">
        <Iconify icon="solar:close-circle-linear" />
      </IconButton>
    </Box>
    <Typography role="status" typography="s1" color="text.primary">
      {CODE_COLUMNS_DISABLED_REASON}
    </Typography>
    <Box>
      <Button variant="outlined" size="small" onClick={onClose}>
        Close
      </Button>
    </Box>
  </Box>
);

CodeBranchLocked.propTypes = {
  onClose: PropTypes.func,
};

const ConditionalNodeV2 = () => {
  const { openConditionalNode, setOpenConditionalNode } =
    useConditionalNodeStore();

  const onClose = () => {
    setOpenConditionalNode(false);
  };

  const editId = openConditionalNode?.editId;

  const { data: columnConfig, isLoading: isLoadingColumnConfig } = useQuery({
    queryKey: ["dynamic-column-config", editId],
    queryFn: () =>
      axios.get(endpoints.develop.addColumns.getColumnConfig(editId)),
    enabled: Boolean(editId),
    select: (data) => data?.data?.result?.metadata,
    gcTime: 0, // Don't cache at all
    staleTime: 0, // Consider data stale immediately
  });

  return (
    <SideDrawer
      size="md"
      open={openConditionalNode}
      onClose={onClose}
      PaperProps={{
        "aria-label": "Conditional node",
        sx: {
          // Side-by-side panes are wider than the DS size; let them set the width.
          width: "auto",
          maxWidth: "100vw",
          height: "100vh",
          position: "fixed",
          zIndex: 2,
        },
      }}
      ModalProps={{
        BackdropProps: {
          style: { backgroundColor: "transparent" },
        },
      }}
    >
      {isLoadingColumnConfig && (
        <Box sx={{ minWidth: "510px", height: "100%" }}>
          <DynamicColumnSkeleton />
        </Box>
      )}
      <ShowComponent condition={!isLoadingColumnConfig}>
        {editId && conditionalConfigUsesCode(columnConfig?.config) ? (
          <CodeBranchLocked onClose={onClose} />
        ) : (
          <ConditionalNodeV2Child editId={editId} initialData={columnConfig} />
        )}
      </ShowComponent>
    </SideDrawer>
  );
};

export default ConditionalNodeV2;
