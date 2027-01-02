import { ClosableDialog } from "src/components/custom-dialog";
import { LoadingButton } from "@mui/lab";
import {
  Box,
  Button,
  ButtonBase,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  MenuItem,
  Switch,
  TextField,
  Typography,
  useTheme,
} from "@mui/material";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import _ from "lodash";
import PropTypes from "prop-types";
import React, { useEffect, useState } from "react";
import { Controller, useForm } from "react-hook-form";
import axios, { endpoints } from "src/utils/axios";
import { useGetProjectDetails } from "src/api/project/project-detail";
import { useErrorFeedSettings } from "src/hooks/useErrorFeedSettings";
import { useNavigate } from "react-router";
import { zodResolver } from "@hookform/resolvers/zod";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";

import { projectSchema } from "./common";
import DeleteProject from "./DeleteProject";
import CustomPiiRulesField from "./CustomPiiRulesField";
import OtlpForwardingSettings from "./OtlpForwardingSettings";
import useObserveProjectPermissions from "../project/useObserveProjectPermissions";
import { RHFSlider } from "src/components/hook-form";
import { ShowComponent } from "src/components/show/ShowComponent";

const samplingRateMarks = [
  {
    value: 0,
    label: "",
  },
  {
    value: 100,
    label: "",
  },
];

// Caches that list Observe projects by name: the Tracing list
// (ObserveListView), the bulk-delete list (ProjectWrapperView) and the header
// project switcher (useProjectSwitcherPage, key ["project-list", "switcher", ...]).
// Invalidating marks inactive entries stale, so they refetch on their next
// mount whatever their staleTime.
const OBSERVE_PROJECT_LIST_KEYS = [
  ["observe-projects"],
  ["project-observe-list"],
  ["project-list"],
];

const ConfigureProject = ({ open, onClose, id, refreshGrid, module }) => {
  const theme = useTheme();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { data: projectDetail } = useGetProjectDetails(id);

  const observePermissions = useObserveProjectPermissions();
  const canEdit = module === "prototype" || observePermissions.canEdit;
  const { isCloud, lockReason } = useErrorFeedSettings(
    open && module === "observe",
  );
  const canEditSampling = canEdit && !lockReason;
  const canDelete = module === "prototype" || observePermissions.canDelete;
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);

  const initialPiiSettings = getProjectPiiSettings(projectDetail);

  const {
    control,
    setValue,
    handleSubmit,
    formState: { errors, isValid },
    reset,
    watch,
  } = useForm({
    defaultValues: {
      projectName: projectDetail?.name || "",
      samplingRate: getSamplingRatePercent(projectDetail, module),
      samplingContactAttribute: projectDetail?.sampling_contact_attribute || "",
      piiRedactionEnabled: initialPiiSettings.piiRedactionEnabled,
      piiRedactionMode: initialPiiSettings.piiRedactionMode,
      piiCustomRules: initialPiiSettings.piiCustomRules,
    },
    resolver: zodResolver(projectSchema),
    mode: "onChange",
  });
  const watchSamplingRate = watch("samplingRate");
  const newProjectName = (watch("projectName") ?? "").trim();
  // Ingestion finds a project by name and creates one when the name is
  // missing, so a rename splits the traces unless the SDK name changes too.
  const renameWarning =
    module === "observe" &&
    projectDetail?.name &&
    newProjectName &&
    newProjectName !== projectDetail.name
      ? `Traces are matched by project name. Change the project name in your register() call to "${newProjectName}" too, or new traces will create a new project named "${projectDetail.name}".`
      : undefined;
  const watchPiiRedactionEnabled = watch("piiRedactionEnabled");
  const watchPiiRedactionMode = watch("piiRedactionMode");

  const handleClose = () => {
    reset();
    onClose();
  };

  const invalidateProjectLists = () => {
    if (module !== "observe") {
      return;
    }
    OBSERVE_PROJECT_LIST_KEYS.forEach((queryKey) =>
      queryClient.invalidateQueries({ queryKey }),
    );
  };

  const { mutate: updateProject, isPending: isUpdating } = useMutation({
    /**
     *
     * @param {Object} data
     * @returns
     */
    mutationFn: (data) => axios.post(endpoints.project.updateProject, data),
    onSuccess: () => {
      enqueueSnackbar(`${projectDetail?.name} has been updated`, {
        variant: "success",
      });
      queryClient.invalidateQueries({
        queryKey: ["project-detail", id],
      });
      invalidateProjectLists();
      handleClose();
      refreshGrid();
    },
  });

  const onSubmit = (data) => {
    if (!data.projectName.trim()) {
      return;
    }
    const payload = {
      project_id: projectDetail.id,
      name: data.projectName,
    };
    if (module === "observe") {
      if (canEditSampling) payload.sampling_rate = data.samplingRate / 100;
      payload.sampling_contact_attribute = data.samplingContactAttribute || "";
      payload.pii_redaction_enabled = data.piiRedactionEnabled;
      payload.pii_redaction_mode = data.piiRedactionMode;
      const customRules = toRulePayload(data.piiCustomRules);
      const existingCustomRules = toRulePayload(
        getProjectPiiSettings(projectDetail).piiCustomRules,
      );
      // Send the rules only when they changed: a server that cannot check
      // rules refuses them, and the other settings must still save.
      if (!_.isEqual(customRules, existingCustomRules)) {
        payload.pii_custom_rules = customRules;
      }
    }
    updateProject(payload);
  };

  useEffect(() => {
    if (projectDetail) {
      const piiSettings = getProjectPiiSettings(projectDetail);
      reset({
        projectName: projectDetail.name || "",
        samplingRate: getSamplingRatePercent(projectDetail, module),
        samplingContactAttribute:
          projectDetail?.sampling_contact_attribute || "",
        piiRedactionEnabled: piiSettings.piiRedactionEnabled,
        piiRedactionMode: piiSettings.piiRedactionMode,
        piiCustomRules: piiSettings.piiCustomRules,
      });
    }
  }, [module, projectDetail, reset]);

  const handleDeleteClick = () => {
    setDeleteDialogOpen(true);
  };

  const handleDeleteSuccess = () => {
    invalidateProjectLists();
    navigate(
      module === "observe" ? "/dashboard/observe" : "/dashboard/prototype",
    );
  };

  return (
    <>
      <ClosableDialog
        open={open && !deleteDialogOpen}
        onClose={handleClose}
        fullWidth
        aria-labelledby="configure-dialog-title"
        PaperProps={{
          sx: {
            width: 560,
            maxWidth: 720,
            maxHeight: "calc(100% - 32px)",
            display: "flex",
            flexDirection: "column",
          },
        }}
      >
        <DialogTitle
          id="configure-dialog-title"
          sx={{
            paddingTop: theme.spacing(1.5),
            paddingBottom: theme.spacing(0.5),
            paddingX: theme.spacing(1.5),
          }}
        >
          <Box display="flex" alignItems="center" gap={theme.spacing(1)}>
            Configure Project
          </Box>
        </DialogTitle>

        <form
          onSubmit={handleSubmit(onSubmit)}
          style={{ display: "flex", flexDirection: "column", minHeight: 0 }}
        >
          <DialogContent
            sx={{
              overflowY: "auto",
              flexGrow: 1,
              paddingX: theme.spacing(1.5),
              mb: theme.spacing(1),
              alignItems: "center",
              display: "flex",
              flexDirection: "column",
            }}
          >
            <FormTextFieldV2
              control={control}
              fieldName="projectName"
              label="Project Name"
              size="small"
              placeholder="Enter project name"
              disabled={!canEdit}
              margin="normal"
              fullWidth
              helperText={errors.projectName?.message || renameWarning}
              FormHelperTextProps={{ sx: { overflowWrap: "anywhere" } }}
              isSpinnerField={false}
              fieldType="text"
            />
            <ShowComponent condition={module === "observe"}>
              <Box
                component="section"
                aria-labelledby="project-privacy-title"
                sx={{
                  width: "100%",
                  display: "flex",
                  flexDirection: "column",
                  gap: 1,
                  mb: 2,
                }}
              >
                <Typography
                  id="project-privacy-title"
                  typography="s1"
                  fontWeight="fontWeightMedium"
                >
                  Privacy
                </Typography>
                <Controller
                  name="piiRedactionEnabled"
                  control={control}
                  render={({ field: { value, onChange, ref, ...field } }) => (
                    <FormControlLabel
                      label="Redact PII in new traces"
                      control={
                        <Switch
                          {...field}
                          inputRef={ref}
                          checked={value}
                          disabled={!canEdit}
                          onChange={(_, checked) => onChange(checked)}
                          size="small"
                        />
                      }
                    />
                  )}
                />
                <Controller
                  name="piiRedactionMode"
                  control={control}
                  render={({ field: { ref, ...field } }) => (
                    <TextField
                      {...field}
                      inputRef={ref}
                      select
                      fullWidth
                      size="small"
                      label="Redaction mode"
                      disabled={!canEdit || !watchPiiRedactionEnabled}
                      error={!!errors.piiRedactionMode}
                      helperText={errors.piiRedactionMode?.message}
                    >
                      <MenuItem value="mask_pii">Mask PII</MenuItem>
                      <MenuItem value="hide_io">
                        Hide inputs and outputs
                      </MenuItem>
                    </TextField>
                  )}
                />
                <Typography typography="s2_1" color="text.secondary">
                  Applies to newly ingested traces only. Existing traces are
                  unchanged. Mask PII replaces detected personal information;
                  hide inputs and outputs replaces their content with [hidden:
                  io].
                </Typography>
                <ShowComponent condition={watchPiiRedactionMode !== "hide_io"}>
                  <CustomPiiRulesField
                    control={control}
                    errors={errors}
                    disabled={!canEdit}
                  />
                </ShowComponent>
              </Box>
              <FormTextFieldV2
                control={control}
                fieldName="samplingContactAttribute"
                label="Contact attribute for eval sampling"
                size="small"
                fullWidth
                disabled={!canEdit}
                helperText="Optional span attribute, such as contact_id. New custom-contact policies use this mapping; saved policies keep their original mapping."
              />
              <Box
                sx={{
                  width: "100%",
                  display: "flex",
                  flexDirection: "column",
                  gap: 1,
                  padding: 1.5,
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "4px",
                }}
              >
                <Box
                  sx={{
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "center",
                    gap: 1,
                  }}
                >
                  <Box>
                    <Typography
                      typography={"s1"}
                      fontWeight={"fontWeightMedium"}
                    >
                      Sampling rate
                    </Typography>
                    <Box
                      sx={{
                        display: "flex",
                        flexDirection: "row",
                        alignItems: "center",
                        gap: 0.5,
                      }}
                    >
                      <Typography
                        fontSize={"11px"}
                        typography={"s2_1"}
                        fontWeight={"fontWeightRegular"}
                        color={"text.secondary"}
                      >
                        {lockReason ?? (
                          <>
                            Controls Error Feed only. Eval tasks have their own
                            sampling rate and are not affected by this.
                            {isCloud && " Error Feed uses very few credits."}
                          </>
                        )}
                      </Typography>
                      <a
                        href="https://docs.futureagi.com/docs/error-feed/features/sampling"
                        target="_blank"
                        rel="noopener noreferrer"
                        style={{ textDecoration: "none" }}
                      >
                        <Typography
                          typography={"s3"}
                          fontWeight={"fontWeightMedium"}
                          sx={{
                            textDecoration: "underline",
                            textDecorationColor: "status.info.fg",
                          }}
                          color={"status.info.fg"}
                        >
                          Docs
                        </Typography>
                      </a>
                    </Box>
                  </Box>
                  <Box
                    sx={{
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: "4px",
                      display: "flex",
                      flexDirection: "row",
                      gap: 0.5,
                      padding: "2px 15px",
                      alignItems: "center",
                      height: "26px",
                    }}
                  >
                    <Typography
                      typography={"s1"}
                      fontWeight={"fontWeightMedium"}
                    >
                      {lockReason ? "—" : `${watchSamplingRate}%`}
                    </Typography>
                  </Box>
                </Box>
                <RHFSlider
                  control={control}
                  name={"samplingRate"}
                  disabled={!canEditSampling}
                  helperText={errors.samplingRate?.message}
                  defaultValue={getSamplingRatePercent(projectDetail, module)}
                  min={0}
                  valueLabelDisplay="auto"
                  max={100}
                  marks={samplingRateMarks}
                  step={1}
                  sx={(t) => ({
                    color: t.palette.text.primary,
                    height: 4,
                    mt: -1,
                    "& .MuiSlider-thumb": {
                      width: 8,
                      height: 8,
                      "&:hover, &.Mui-focusVisible": {
                        boxShadow: `0px 0px 0px 8px ${"rgb(0 0 0 / 16%)"}`,
                        ...t.applyStyles("dark", {
                          boxShadow: `0px 0px 0px 8px ${"rgb(255 255 255 / 16%)"}`,
                        }),
                      },
                      "&.Mui-active": {
                        width: 20,
                        height: 20,
                      },
                    },
                    "& .MuiSlider-rail": {
                      opacity: 0.28,
                    },
                    ...t.applyStyles("dark", {
                      color: t.palette.common.white,
                    }),
                  })}
                />
                <Box
                  sx={{
                    display: "flex",
                    justifyContent: "space-between",
                    mt: -1.5,
                  }}
                >
                  <ButtonBase
                    disabled={!canEditSampling}
                    onClick={() => setValue("samplingRate", 0)}
                  >
                    <Typography typography="s2" fontWeight="fontWeightMedium">
                      0%
                    </Typography>
                  </ButtonBase>
                  <ButtonBase
                    disabled={!canEditSampling}
                    onClick={() => setValue("samplingRate", 100)}
                  >
                    <Typography typography="s2" fontWeight="fontWeightMedium">
                      100%
                    </Typography>
                  </ButtonBase>
                </Box>
              </Box>
            </ShowComponent>
            <ShowComponent condition={module === "observe" && !!id}>
              <OtlpForwardingSettings projectId={id} />
            </ShowComponent>
          </DialogContent>

          <DialogActions
            sx={{
              padding: theme.spacing(1.5),
            }}
          >
            {!canDelete && (
              <Typography
                variant="s3"
                color="text.secondary"
                sx={{ mr: "auto" }}
              >
                {canEdit
                  ? "Only workspace or organization admins can delete projects."
                  : "Ask a workspace admin for edit access."}
              </Typography>
            )}
            <Button
              aria-label="Cancel-configure-project"
              variant="outlined"
              color="inherit"
              size="small"
              onClick={handleClose}
              sx={{
                width: "90px",
              }}
            >
              Cancel
            </Button>
            <Button
              aria-label="delete-project"
              variant="outlined"
              color="inherit"
              size="small"
              disabled={!canDelete}
              onClick={handleDeleteClick}
              sx={{
                minWidth: "90px",
              }}
            >
              Delete
            </Button>
            <LoadingButton
              aria-label="update-project"
              type="submit"
              size="small"
              loading={isUpdating}
              disabled={!canEdit || !isValid}
              sx={{
                minWidth: "90px",
              }}
              variant="contained"
              color="primary"
            >
              Update
            </LoadingButton>
          </DialogActions>
        </form>
      </ClosableDialog>
      {canDelete && (
        <DeleteProject
          open={deleteDialogOpen}
          onClose={() => {
            setDeleteDialogOpen(false);
            handleClose();
          }}
          projectId={projectDetail?.id}
          projectName={projectDetail?.name}
          projectType={module === "observe" ? "observe" : "experiment"}
          onSuccess={handleDeleteSuccess}
        />
      )}
    </>
  );
};

export default ConfigureProject;

ConfigureProject.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  id: PropTypes.string,
  refreshGrid: PropTypes.func,
  module: PropTypes.oneOf(["prototype", "observe"]),
};

function toRulePayload(rules) {
  return (rules ?? []).map(({ name, regex, replacement }) => ({
    name,
    regex,
    replacement,
  }));
}

export function getSamplingRatePercent(projectDetail, module) {
  if (projectDetail == null) {
    return module === "observe" ? 0 : undefined;
  }
  return Math.round(projectDetail.sampling_rate * 10000) / 100;
}

export function getProjectPiiSettings(projectDetail) {
  const metadata = projectDetail?.metadata;
  return {
    piiRedactionEnabled:
      projectDetail?.pii_redaction_enabled ??
      metadata?.pii_redaction_enabled ??
      false,
    piiRedactionMode:
      projectDetail?.pii_redaction_mode ??
      metadata?.pii_redaction_mode ??
      "mask_pii",
    piiCustomRules:
      projectDetail?.pii_custom_rules ?? metadata?.pii_custom_rules ?? [],
  };
}
