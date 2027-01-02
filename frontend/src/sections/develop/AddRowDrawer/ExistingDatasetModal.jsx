import {
  Box,
  Button,
  ClickAwayListener,
  Collapse,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormHelperText,
  Grid,
  IconButton,
  Skeleton,
  Typography,
  useTheme,
} from "@mui/material";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import PropTypes from "prop-types";
import { v1LineText } from "../AddDatasetDrawer/v1Line";
import React, { useEffect, useId, useMemo, useRef, useState } from "react";
import Iconify from "src/components/iconify";
import { dsSize } from "src/theme/ds-tokens";
import { existingDatasetValidationSchema, SKIP_FIELD } from "./validation";
import { zodResolver } from "@hookform/resolvers/zod";
import { useForm } from "react-hook-form";
import { useMutation, useQuery } from "@tanstack/react-query";
import { IMPORTS_PATH } from "src/sections/common/AddData/mappingModel";
import axios, { endpoints } from "src/utils/axios";
import { useChangeSetStore } from "src/sections/develop-detail/DataTab/Versions/changeSetStore";
import { revealNewRows } from "src/sections/develop-detail/DataTab/DataGrid/newRowsReveal";
import { toPendingOps } from "./fileImport";
import {
  useGetDatasetColumns,
  useDevelopDatasetList,
} from "src/api/develop/develop-detail";
import { useNavigate, useParams } from "react-router";
import { ShowComponent } from "src/components/show";
import FieldSelection from "src/sections/develop-detail/Common/FieldSelection";
import { LoadingButton } from "@mui/lab";
import { enqueueSnackbar } from "notistack";
import RadioField from "src/components/RadioField/RadioField";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import HelperText from "src/sections/develop-detail/Common/HelperText";
import { ConfirmDialog } from "src/components/custom-dialog";
import { FormSearchSelectFieldControl } from "src/components/FromSearchSelectField";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import {
  getExistingDatasetConfigValues,
  mergeTargetDatasetColumns,
} from "./existingDatasetMapping";
import { getAddRowsFromExistingPayload } from "./existingDatasetPayload";
import { getCreatedDatasetCopyId } from "./existingDatasetResponse";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { prototypeImportOperationOffered } from "src/sections/common/Collab/routeOffer";

// FR-DATASETS-002: a first dataset has no other dataset to copy from.
const NO_SOURCE_DATASETS =
  "No other datasets to copy from. Upload a file or start a blank grid first.";

function replaceKeys(obj, arr) {
  const output = {};
  arr.forEach((item) => {
    const keyInObj = item.name;
    if (
      obj[keyInObj] !== undefined &&
      obj[keyInObj] !== "" &&
      obj[keyInObj] !== SKIP_FIELD
    ) {
      output[item.id] = obj[keyInObj];
    }
  });
  return output;
}

const FieldSelectionSkeleton = (check) => {
  const theme = useTheme();
  return (
    <>
      {Array.from({ length: 8 }).map((_, index) => (
        <Grid
          container
          alignItems="center"
          spacing={theme.spacing(1)}
          key={index}
          sx={{ mb: theme.spacing(1) }}
        >
          {check && (
            <Grid item xs={12} sm={1}>
              <Skeleton variant="circular" width={24} height={24} />
            </Grid>
          )}

          <Grid item xs={12} sm={check ? 4 : 5}>
            <Skeleton variant="rectangular" height={40} />
          </Grid>

          <Grid item xs={12} sm={2} sx={{ textAlign: "center" }}>
            <Box
              display="flex"
              alignItems="center"
              sx={{ px: theme.spacing(1) }}
            >
              <Box
                sx={{
                  width: 8,
                  height: 8,
                  bgcolor: theme.palette.divider,
                  borderRadius: "50%",
                }}
              />
              <Box
                sx={{
                  flexGrow: 1,
                  height: "1px",
                  bgcolor: theme.palette.divider,
                  position: "relative",
                }}
              >
                <Box
                  sx={{
                    position: "absolute",
                    right: 0,
                    top: "50%",
                    transform: "translateY(-50%)",
                    width: 0,
                    height: 0,
                    borderTop: "4px solid transparent",
                    borderBottom: "4px solid transparent",
                    borderLeft: `6px solid ${theme.palette.divider}`,
                  }}
                />
              </Box>
            </Box>
          </Grid>

          <Grid item xs={12} sm={5}>
            <Skeleton variant="rectangular" height={40} />
          </Grid>
        </Grid>
      ))}
    </>
  );
};

FieldSelectionSkeleton.propTypes = {
  check: PropTypes.bool,
};

/**
 * !IMPORTANT
 * This component is reused in multiple places like
 * - AddRowDrawer
 * - AddRowDrawer in simulate
 * if you make any change here please make sure you test in both places
 */

const ExistingDatasetModal = ({
  open,
  onClose,
  refreshGrid,
  datasetId,
  // Opt in only when the host also stacks its chooser below lg.
  stackBelowLg = false,
  ...rest
}) => {
  const { dataset: datasetFromParams } = useParams();
  const [newColumnData, setNewColumnsData] = useState([]);
  const [isDialogOpen, setIsDialogOpen] = useState(false);
  const [checkboxHandle, setCheckboxHandle] = useState({});
  const [openCreateColumn, setOpenCreateColumn] = useState("");
  const [isFullyOpen, setIsFullyOpen] = useState(false);
  const [selectedDatasetColumns, setSelectedDatasetColumns] = useState([]);
  const dataset = datasetId || datasetFromParams;

  const validationSchema = useMemo(
    () => existingDatasetValidationSchema(dataset, checkboxHandle),
    [dataset, checkboxHandle],
  );

  const theme = useTheme();
  const navigate = useNavigate();

  const {
    control,
    handleSubmit,
    reset,
    watch,
    getValues,
    setValue,
    trigger,
    formState: { errors, isDirty },
  } = useForm({
    defaultValues: {
      name: "",
      value: "",
      // As production: "Import data and prompt configuration" is the default;
      // it lists the source's Run Prompt columns too (include_prompt).
      dataType: "ImportDataPromptConfiguration",
      num_rows: "",
      config: {
        mapping: {},
      },
    },
    resolver: zodResolver(validationSchema),
    mode: "onChange",
    reValidateMode: "onChange",
  });

  const {
    control: fields,
    handleSubmit: handleFormSubmit,
    reset: resetField,
  } = useForm({
    defaultValues: {
      name: "",
    },
  });

  const handleCheckbox = (e, name) => {
    const value = e.target.checked;
    trigger("config.mapping");

    setCheckboxHandle((prev) => ({
      ...prev,
      [name]: value,
    }));

    const updated = [...selectedDatasetColumns].map((item) =>
      item.name === name ? { ...item, checked: value } : item,
    );

    updated.sort((a, b) => {
      if (a.checked === b.checked) return 0;
      return a.checked ? -1 : 1;
    });

    setSelectedDatasetColumns(updated);
  };

  const selectedValue = watch("value");
  const newName = watch("name");
  const configData = watch("config");
  const dataType = watch("dataType");

  const { data: datasetList } = useDevelopDatasetList(
    "",
    "",
    {},
    // The server can't copy a run of today's experiments into a new dataset.
    dataset ? { include_experiments: true } : {},
  );

  // The dataset being added to is never its own source. Once the list has
  // loaded with nothing else in it, the pane says so and Add stays disabled.
  const sourceOptions = useMemo(
    () =>
      (datasetList ?? [])
        .filter((item) => item.datasetId !== dataset)
        .map((item) => ({ label: item.name, value: item.datasetId })),
    [datasetList, dataset],
  );
  const noSourceDatasets =
    Array.isArray(datasetList) && sourceOptions.length === 0;
  const noSourceReasonId = useId();

  const {
    data: currentDatasetColumns,
    refetch: refetchCurrentDatasetColumns,
  } = useGetDatasetColumns(dataset, {
    enabled: Boolean(open && dataset),
    staleTime: 0,
    refetchOnMount: "always",
  });

  const {
    data: selectedDatasetColumn,
    isLoading: isSelectedDatasetColumn,
    refetch: refetchSelectedDatasetColumns,
  } = useGetDatasetColumns(
    selectedValue,
    {
      enabled: Boolean(open && selectedValue && dataType),
      staleTime: 0,
      refetchOnMount: "always",
    },
    { include_prompt: dataType === "ImportDataPromptConfiguration" },
  );

  useEffect(() => {
    if (!open) return;
    if (dataset) {
      refetchCurrentDatasetColumns();
    }
    if (selectedValue && dataType) {
      refetchSelectedDatasetColumns();
    }
  }, [
    open,
    dataset,
    selectedValue,
    dataType,
    refetchCurrentDatasetColumns,
    refetchSelectedDatasetColumns,
  ]);

  const prevSourceRef = useRef(selectedValue);
  const checkboxHandleRef = useRef(checkboxHandle);
  checkboxHandleRef.current = checkboxHandle;

  useEffect(() => {
    if (!selectedDatasetColumn?.length) {
      setSelectedDatasetColumns([]);
      return;
    }

    const sourceChanged = prevSourceRef.current !== selectedValue;
    prevSourceRef.current = selectedValue;

    const mergedTargets = mergeTargetDatasetColumns(
      currentDatasetColumns || [],
      dataset ? newColumnData : [],
    );
    setValue(
      "config",
      getExistingDatasetConfigValues(selectedDatasetColumn, {
        isAddingToExistingDataset: Boolean(dataset),
        targetColumns: mergedTargets,
        existingMapping: sourceChanged ? null : getValues("config.mapping"),
        skipValue: SKIP_FIELD,
      }),
    );

    const prevCheckboxes = checkboxHandleRef.current || {};
    const nextCheckboxes = {};
    selectedDatasetColumn.forEach((col) => {
      nextCheckboxes[col.name] =
        !sourceChanged && prevCheckboxes[col.name] !== undefined
          ? prevCheckboxes[col.name]
          : true;
    });
    checkboxHandleRef.current = nextCheckboxes;
    setCheckboxHandle(nextCheckboxes);
    setSelectedDatasetColumns(
      selectedDatasetColumn.map((col) => ({
        ...col,
        checked: nextCheckboxes[col.name],
      })),
    );
  }, [
    currentDatasetColumns,
    dataset,
    getValues,
    newColumnData,
    selectedDatasetColumn,
    selectedValue,
    setValue,
  ]);

  // W3-7: the create door says what it will make before it makes it (IM1
  // preview of a `dataset` source with `target.new`; writes nothing).
  // PF-7: the imports endpoint is DSX-only; a build that hides
  // dataset.imports.sources never asks it (dev has no preview,
  // absentPathGuard would refuse it), and Add still posts add-as-new.
  const copyColumnMap = useMemo(() => {
    if (dataset || !selectedDatasetColumns?.length) return null;
    const out = {};
    selectedDatasetColumns.forEach((c) => {
      if (checkboxHandle?.[c.name] === false) return;
      out[c.name] =
        String(configData?.mapping?.[c.name] ?? c.name).trim() || c.name;
    });
    return Object.keys(out).length ? out : null;
  }, [dataset, selectedDatasetColumns, checkboxHandle, configData]);
  const v1Preview = useQuery({
    queryKey: ["copy-v1-preview", selectedValue, copyColumnMap, newName],
    queryFn: () =>
      axios
        .post(IMPORTS_PATH, {
          op: "preview",
          // Add copies all rows separately. This only needs the summary.
          estimate_only: true,
          source: {
            kind: "dataset",
            dataset_id: selectedValue,
            version: "latest",
            column_map: copyColumnMap,
          },
          target: { new: { name: String(newName ?? "").trim() } },
        })
        .then((r) => r?.data?.result?.v1 ?? null),
    enabled: Boolean(
      open &&
        !dataset &&
        selectedValue &&
        copyColumnMap &&
        String(newName ?? "").trim() &&
        isSurfaceShown("dataset.imports.sources") &&
        prototypeImportOperationOffered(),
    ),
    retry: false,
    staleTime: 30000,
  });

  const performClose = () => {
    onClose();
    reset();
    setCheckboxHandle({});
    setNewColumnsData([]);
    setSelectedDatasetColumns([]);
  };

  const closeDrawer = (skipConfirm = false) => {
    if (!skipConfirm && isDirty) {
      setIsDialogOpen(true);
    } else {
      performClose();
    }
  };

  const handleConfirmClose = (confirm) => {
    if (confirm) {
      performClose();
    }
    setIsDialogOpen(false);
  };

  const { mutate: createColumn, isPending: createColumnLoading } = useMutation({
    mutationFn: (data) =>
      axios.post(endpoints.develop.addDatasetColumn(dataset), data),
    onSuccess: (data) => {
      const createdColumn = data?.data?.result?.data[0];
      setValue("config", {
        ...configData,
        mapping: {
          ...configData.mapping,
          [openCreateColumn]: createdColumn?.id,
        },
      });
      setNewColumnsData((pre) => [...pre, createdColumn]);
      refetchCurrentDatasetColumns();
      enqueueSnackbar("Successfully Created New Column", {
        variant: "success",
      });
      setOpenCreateColumn("");
      resetField();
    },
    onError: (error) => {
      enqueueSnackbar(
        getRequestErrorMessage(error, "Failed to create new column", {
          retryAction: "creating this column",
        }),
        { variant: "error" },
      );
    },
  });

  const { mutate: submitDataset, isPending: submitDatasetLoading } =
    useMutation({
      mutationFn: (data) =>
        dataset
          ? axios.post(
              endpoints.develop.addRowFromExistingDataset(dataset),
              data,
            )
          : axios.post(endpoints.develop.createFromExistingDataset, data),
      onSuccess: (data, variables) => {
        trackEvent(Events.addRowsSuccess, {
          [PropertyName.method]:
            "add from existing model dataset or experiment",
        });

        // W3-1: copied rows land as pending changes when the server answers
        // with operations (IM1 `dataset` source); Save version keeps them.
        const operations = data?.data?.result?.operations;
        const pending = Array.isArray(operations)
          ? toPendingOps(operations, {
              stamp: `${Date.now().toString(36)}-`,
              hint: data?.data?.result?.description_hint,
            })
          : null;
        if (dataset && pending) {
          const cs = useChangeSetStore.getState();
          pending.forEach((op) => cs.addOp(dataset, op));
          revealNewRows(
            dataset,
            pending.filter((o) => o.op === "add_row").map((o) => o.temp_id),
          );
        }
        const added = pending
          ? pending.filter((o) => o.op === "add_row").length
          : 0;
        enqueueSnackbar(
          dataset
            ? pending
              ? `${added} ${added === 1 ? "row" : "rows"} added to pending changes`
              : "Rows imported successfully"
            : "New dataset has been created",
          { variant: "success" },
        );

        performClose();
        refreshGrid({ purge: true }, true);
        rest?.closeDrawer();

        const datasetName = datasetList?.find(
          (item) => item.datasetId === dataset,
        )?.name;

        trackEvent(Events.datasetFromExistingDatasetCreated, {
          [PropertyName.method]: dataType,
          [PropertyName.column]: variables?.column_mapping,
          [PropertyName.name]: datasetName,
        });

        const createdDatasetId = getCreatedDatasetCopyId(data);
        if (!dataset && createdDatasetId) {
          navigate(`/dashboard/develop/${createdDatasetId}?tab=data`);
        }
      },
      meta: { errorHandled: true },
      onError: (error) => {
        enqueueSnackbar(
          getRequestErrorMessage(error, "Failed to add dataset", {
            retryAction: "adding this dataset",
          }),
          { variant: "error" },
        );
      },
    });

  const onSubmit = (formData) => {
    let payload = {};
    const output = replaceKeys(
      configData?.mapping || {},
      selectedDatasetColumns,
    );

    if (dataset) {
      payload = getAddRowsFromExistingPayload({
        sourceDatasetId: selectedValue,
        columnMapping: output,
        numRows: formData.num_rows,
      });
    } else {
      const columns = {};
      const outputcheckbox = replaceKeys(
        checkboxHandle || {},
        selectedDatasetColumns,
      );
      Object.entries(outputcheckbox).forEach(([key, value]) => {
        if (value) {
          columns[key] = output[key];
        }
      });
      payload = {
        name: formData.name,
        dataset_id: selectedValue,
        columns,
      };
    }

    if (payload?.columns && !Object.keys(payload?.columns)?.length) {
      return enqueueSnackbar("Please select one column at least", {
        variant: "error",
      });
    }
    submitDataset(payload);
  };

  const onSubmitCreateColumn = (formData) => {
    const payload = {
      new_columns_data: [
        {
          name: formData.name,
          data_type: "text",
        },
      ],
    };
    createColumn(payload);
  };

  useEffect(() => {
    let timer;
    if (open) {
      timer = setTimeout(() => {
        setIsFullyOpen(true);
      }, 300);
    } else {
      setIsFullyOpen(false);
    }

    return () => clearTimeout(timer);
  }, [open]);

  const handleClickAway = () => {
    if (isFullyOpen) {
      if (isDirty) {
        setIsDialogOpen(true);
      } else {
        performClose();
      }
    }
  };

  return (
    <Collapse
      in={open}
      orientation="horizontal"
      sx={
        stackBelowLg
          ? {
              maxWidth: { xs: "100%", lg: "none" },
              flexShrink: 0,
              "&.MuiCollapse-hidden": { height: 0 },
              // Horizontal Collapse measures its wrapper before entering.
              // Preserve MUI's intrinsic width above the stacking breakpoint.
              [theme.breakpoints.down("lg")]: {
                "& .MuiCollapse-wrapper, & .MuiCollapse-wrapperInner": {
                  width: "100%",
                  maxWidth: "100%",
                },
              },
            }
          : undefined
      }
    >
      <ClickAwayListener onClickAway={handleClickAway} mouseEvent="onMouseDown">
        <Box
          sx={{
            width: stackBelowLg ? dsSize.drawer.md : "550px",
            maxWidth: stackBelowLg ? { xs: "100%", lg: "none" } : undefined,
            boxSizing: stackBelowLg ? "border-box" : undefined,
            height: stackBelowLg ? { xs: "auto", lg: "100dvh" } : "100vh",
            borderRight: "1px solid",
            borderColor: "divider",
            overflowY: "auto",
            padding: theme.spacing(2),
          }}
        >
          <Box
            display={"flex"}
            flexDirection={"column"}
            gap={theme.spacing(0.25)}
          >
            <Box
              sx={{
                display: "flex",
                justifyContent: "space-between",
              }}
            >
              <Box marginBottom={theme.spacing(0.5)}>
                <Typography
                  fontWeight={"fontWeightSemiBold"}
                  color="text.primary"
                  variant="m3"
                >
                  Copy rows from another dataset
                </Typography>
              </Box>
              <IconButton
                onClick={() => closeDrawer()}
                aria-label="Close copy rows"
                sx={{ padding: (theme) => theme.spacing(0) }}
              >
                <Iconify icon="solar:close-linear" color="text.primary" />
              </IconButton>
            </Box>
            <HelperText
              text={
                dataset
                  ? "Choose from existing datasets to import rows into this dataset"
                  : "Choose one of your datasets to copy into a new dataset"
              }
            />
          </Box>
          <React.Fragment>
            <Box
              sx={{
                display: "flex",
                flexDirection: "column",
                flex: 1,
              }}
              component="form"
              onSubmit={handleSubmit(onSubmit)}
            >
              <Box
                sx={{
                  display: "flex",
                  flexDirection: "column",
                  gap: theme.spacing(2),
                  marginTop: theme.spacing(3.5),
                }}
              >
                <Box
                  sx={{
                    display: "flex",
                    flexDirection: "column",
                    gap: theme.spacing(2),
                  }}
                >
                  {!dataset && (
                    <FormTextFieldV2
                      defaultValue={""}
                      helperText={""}
                      control={control}
                      fieldName="name"
                      label="Dataset Name"
                      size="small"
                      placeholder="Enter dataset Name"
                    />
                  )}
                  <FormSearchSelectFieldControl
                    isSearchable={true}
                    control={control}
                    options={sourceOptions}
                    fieldName="value"
                    valueSelector={(o) => o.value}
                    fullWidth
                    label="Choose a dataset"
                    size="small"
                    dropDownMaxHeight={300}
                    disabled={noSourceDatasets}
                    // Add with nothing chosen says why, not a silent no-op.
                    error={Boolean(errors?.value)}
                    helperText={
                      errors?.value ? "Choose a dataset to copy from" : ""
                    }
                  />
                  {dataset && (
                    <FormTextFieldV2
                      control={control}
                      fieldName="num_rows"
                      fieldType="number"
                      label="No. of rows"
                      size="small"
                      placeholder="All rows"
                      helperText="Leave blank to import every row"
                      fullWidth
                    />
                  )}
                  <RadioField
                    control={control}
                    fieldName={"dataType"}
                    label={""}
                    optionDirection={"column"}
                    options={[
                      { label: "Import Data", value: "importData" },
                      {
                        label: "Import data and prompt configuration",
                        value: "ImportDataPromptConfiguration",
                      },
                    ]}
                    optionColor="text.primary"
                    groupSx={{
                      padding: (theme) => theme.spacing(0),
                      margin: (theme) => theme.spacing(0),
                      gap: (theme) => theme.spacing(1.5),
                      "& .MuiRadio-root": {
                        padding: (theme) => theme.spacing(0),
                        margin: (theme) => theme.spacing(0),
                        marginRight: (theme) => theme.spacing(1.5),
                      },
                      "& .MuiFormControlLabel-root": {
                        margin: (theme) => theme.spacing(0),
                      },
                    }}
                    optionSx={{
                      "& .Mui-checked + .MuiTypography-root": {
                        fontWeight: "fontWeightMedium",
                      },
                    }}
                  />
                </Box>
                <Box
                  display={"flex"}
                  flexDirection={"column"}
                  gap={theme.spacing(1.5)}
                >
                  <Typography
                    fontWeight={"fontWeightMedium"}
                    color="text.primary"
                    variant="s1"
                  >
                    {dataset ? "Map to existing dataset" : "Map to new dataset"}
                  </Typography>
                  <Box
                    sx={{
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: theme.spacing(1),
                      padding: theme.spacing(1.5),
                      overflow: "auto",
                      // As tall as its rows, up to the space available.
                      maxHeight: `calc(100vh - ${dataset ? "410" : "380"}px)`,
                    }}
                  >
                    <ShowComponent
                      condition={
                        dataType &&
                        configData?.mapping &&
                        Object.keys(configData?.mapping).length > 0 &&
                        selectedDatasetColumns?.length > 0
                      }
                    >
                      <Box
                        sx={{
                          display: "flex",
                          flexDirection: "column",
                          gap: theme.spacing(1),
                        }}
                      >
                        {/* Said once for the whole list, not above every row. */}
                        <Box
                          sx={{
                            display: "flex",
                            alignItems: "center",
                            gap: 1.5,
                            pl: dataset ? 0 : 4.5,
                            typography: "s3",
                            color: "text.subtitle",
                          }}
                        >
                          <Box sx={{ width: theme.spacing(21) }}>
                            Source column
                          </Box>
                          <Box sx={{ width: 16 }} />
                          <Box>
                            {dataset
                              ? "Column in this dataset"
                              : "New column name"}
                          </Box>
                        </Box>
                        {isSelectedDatasetColumn ? (
                          <FieldSelectionSkeleton check={true} />
                        ) : (
                          configData?.mapping &&
                          Object.keys(configData.mapping).length > 0 &&
                          selectedDatasetColumns?.length > 0 &&
                          selectedDatasetColumns.map((field) => {
                            const arr =
                              (dataset
                                ? currentDatasetColumns
                                : selectedDatasetColumns) || [];

                            let allColumns = mergeTargetDatasetColumns(
                              arr,
                              dataset ? newColumnData : [],
                            ).map((item) => ({
                              headerName: item.name,
                              field: item.id,
                            }));
                            // v2.1 g8: adding rows, any field can be skipped.
                            if (dataset && allColumns.length)
                              allColumns = [
                                {
                                  headerName: "Skip (don't copy this field)",
                                  field: SKIP_FIELD,
                                },
                                ...allColumns,
                              ];

                            if (allColumns.length === 0) return null;

                            const textValue = field.name;

                            return (
                              <FieldSelection
                                key={field.id}
                                field={textValue}
                                allColumns={allColumns}
                                control={control}
                                isMultipleColumn={false}
                                isSearchable={true}
                                createLabel={
                                  dataset ? "Create New Column" : null
                                }
                                handleCreateLabel={() =>
                                  setOpenCreateColumn(textValue)
                                }
                                contentWidth={true}
                                dropDownMaxHeight={200}
                                check={!dataset}
                                handleCheckbox={(e) =>
                                  handleCheckbox(e, textValue)
                                }
                                isChecked={checkboxHandle?.[field.name]}
                              />
                            );
                          })
                        )}
                      </Box>
                    </ShowComponent>
                    <ShowComponent condition={!selectedDatasetColumns?.length}>
                      <Box
                        sx={{
                          display: "flex",
                          py: 6,
                          justifyContent: "center",
                          alignItems: "center",
                          textAlign: "center",
                        }}
                      >
                        <Typography
                          id={noSourceDatasets ? noSourceReasonId : undefined}
                          variant="s1"
                          fontWeight="fontWeightRegular"
                          color="text.primary"
                        >
                          {noSourceDatasets
                            ? NO_SOURCE_DATASETS
                            : "Choose a dataset to see its columns"}
                        </Typography>
                      </Box>
                    </ShowComponent>
                    {v1Preview.data && (
                      <Typography
                        typography="s2"
                        color="text.secondary"
                        data-testid="copy-v1-note"
                      >
                        {v1LineText(v1Preview.data)}
                      </Typography>
                    )}
                    {errors?.config?.mapping?.root?.message && (
                      <FormHelperText
                        sx={{
                          marginTop: theme.spacing(0),
                          marginLeft: theme.spacing(0),
                        }}
                        error={true}
                      >
                        {errors?.config?.mapping?.root?.message}
                      </FormHelperText>
                    )}
                  </Box>
                </Box>
              </Box>
              <Box
                sx={{
                  display: "flex",
                  gap: theme.spacing(1.5),
                  justifyContent: "flex-end",
                  marginTop: theme.spacing(2),
                }}
              >
                <LoadingButton
                  onClick={() => closeDrawer()}
                  // size="small"
                  fullWidth
                  variant="outlined"
                  sx={{
                    typography: "s1",
                    paddingY: (theme) => theme.spacing(1),
                    paddingX: (theme) => theme.spacing(3),
                  }}
                >
                  Cancel
                </LoadingButton>
                <LoadingButton
                  type="submit"
                  fullWidth
                  // size="small"
                  variant="contained"
                  color="primary"
                  loading={submitDatasetLoading}
                  disabled={noSourceDatasets}
                  aria-describedby={
                    noSourceDatasets ? noSourceReasonId : undefined
                  }
                  sx={{
                    typography: "s1",
                    paddingY: (theme) => theme.spacing(1),
                    paddingX: (theme) => theme.spacing(3),
                  }}
                >
                  Add
                </LoadingButton>
              </Box>
            </Box>

            <ClosableDialog
              closeLabel="Close new column"
              open={Boolean(openCreateColumn)}
              onClose={() => setOpenCreateColumn("")}
              maxWidth={false}
              PaperProps={{ sx: { maxWidth: 720 } }}
              fullWidth
            >
              <DialogTitle
                sx={{
                  padding: theme.spacing(2),
                  display: "flex",
                  justifyContent: "space-between",
                }}
              >
                <Typography fontWeight="fontWeightBold" variant="m2">
                  Create New Column
                </Typography>
              </DialogTitle>
              <form onSubmit={handleFormSubmit(onSubmitCreateColumn)}>
                <DialogContent
                  sx={{
                    paddingTop: 0.5,
                  }}
                >
                  <FormTextFieldV2
                    autoFocus
                    label="Enter Column Name"
                    size="small"
                    placeholder="Enter column name"
                    control={fields}
                    fieldName="name"
                    fullWidth
                    required
                  />
                </DialogContent>
                <DialogActions sx={{ padding: theme.spacing(2) }}>
                  <Button
                    onClick={() => setOpenCreateColumn("")}
                    variant="outlined"
                  >
                    Cancel
                  </Button>
                  <LoadingButton
                    variant="contained"
                    color="primary"
                    loading={createColumnLoading}
                    type="submit"
                  >
                    Save
                  </LoadingButton>
                </DialogActions>
              </form>
            </ClosableDialog>

            <ConfirmDialog
              open={isDialogOpen}
              title="Confirm Action"
              message="Are you sure you want to close?"
              content="Your unsaved changes will be lost. Do you still want to close?"
              onClose={() => handleConfirmClose(false)}
              action={
                <Button
                  size="small"
                  variant="contained"
                  color="error"
                  onClick={() => handleConfirmClose(true)}
                >
                  Confirm
                </Button>
              }
            />
          </React.Fragment>
        </Box>
      </ClickAwayListener>
    </Collapse>
  );
};

ExistingDatasetModal.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  refreshGrid: PropTypes.func,
  datasetId: PropTypes.string,
  stackBelowLg: PropTypes.bool,
};

export default ExistingDatasetModal;
