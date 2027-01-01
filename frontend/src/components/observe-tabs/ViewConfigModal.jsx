import ShareViewDialog from "./ShareViewDialog";
import React, { useState, useEffect } from "react";
import PropTypes from "prop-types";
import { isEqual } from "lodash";
import {
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
  TextField,
  Button,
  FormControl,
  InputLabel,
  Select,
  MenuItem,
  RadioGroup,
  FormControlLabel,
  Radio,
  FormLabel,
  Stack,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import {
  useCreateSavedView,
  useUpdateSavedView,
  useGetSavedViews,
  getOwnViewNames,
} from "src/api/project/saved-views";
import { useObserveHeader } from "src/sections/project/context/ObserveHeaderContext";
import { DisplayTemplateEditor } from "src/sections/projects/LLMTracing/TraceCustomDisplaySection";
import {
  DEFAULT_DISPLAY_TEMPLATE,
  normalizeDisplayTemplate,
  validateDisplayTemplate,
} from "src/sections/projects/LLMTracing/traceDisplayTemplate";
import { useAuthContext } from "src/auth/hooks";
import { enqueueSnackbar } from "notistack";
import { getRequestErrorMessage } from "src/utils/errorUtils";

const TAB_TYPES = [
  { value: "traces", label: "Traces" },
  { value: "spans", label: "Spans" },
  { value: "voice", label: "Voice" },
];

const ViewConfigModal = ({
  open,
  onClose,
  mode = "create",
  initialValues,
  isActiveView = false,
  projectId,
  sampleTrace: sampleTraceProp = null,
  onSuccess,
  projectName,
}) => {
  const [confirmSharing, setConfirmSharing] = useState(false);
  const [name, setName] = useState("");
  const [tabType, setTabType] = useState("traces");
  const [visibility, setVisibility] = useState("personal");
  const [displayTemplate, setDisplayTemplate] = useState(
    DEFAULT_DISPLAY_TEMPLATE,
  );
  const [hadInitialTemplate, setHadInitialTemplate] = useState(false);

  const { mutate: createView, isPending: isCreating } =
    useCreateSavedView(projectId);
  const { mutate: updateView, isPending: isUpdating } =
    useUpdateSavedView(projectId);
  const { activeViewConfig, getViewConfig, getViewRevision, headerConfig } =
    useObserveHeader();
  const { data: savedViewsData } = useGetSavedViews(projectId);

  const isPending = isCreating || isUpdating;

  // Duplicate guard mirroring the backend constraint exactly: per-user,
  // case-sensitive, across all tab types; edit mode excludes the view itself.
  const { user } = useAuthContext();
  const trimmedName = name.trim();
  const ownViewNames = getOwnViewNames(
    (savedViewsData?.custom_views ?? []).filter(
      (v) => v.id !== initialValues?.id,
    ),
    user?.id,
  );
  const isDuplicateName =
    trimmedName.length > 0 && ownViewNames.includes(trimmedName);

  const supportsDisplayTemplate = Boolean(projectId) && tabType === "traces";

  const liveSampleTrace =
    sampleTraceProp ??
    headerConfig?.gridApi?.getDisplayedRowAtIndex?.(0)?.data ??
    null;

  const templateValidation =
    supportsDisplayTemplate && displayTemplate?.enabled
      ? validateDisplayTemplate(displayTemplate)
      : { valid: true, error: null };

  useEffect(() => {
    if (open) {
      setName(initialValues?.name ?? "");
      setTabType(initialValues?.tab_type ?? "traces");
      setVisibility(initialValues?.visibility ?? "personal");
      const existingTemplate = normalizeDisplayTemplate(
        initialValues?.config?.display_template,
      );
      setHadInitialTemplate(Boolean(existingTemplate));
      setDisplayTemplate(
        existingTemplate
          ? { ...DEFAULT_DISPLAY_TEMPLATE, ...existingTemplate }
          : DEFAULT_DISPLAY_TEMPLATE,
      );
    }
  }, [open, initialValues]);

  const handleSubmit = (e, confirmed = false) => {
    e?.preventDefault();
    if (
      !trimmedName ||
      isDuplicateName ||
      !templateValidation.valid ||
      isPending ||
      (mode === "edit" && initialValues?.can_edit === false)
    ) {
      return;
    }
    if (
      !confirmed &&
      visibility !== (initialValues?.visibility ?? "personal")
    ) {
      setConfirmSharing(true);
      return;
    }

    // The page behind this window can show another view: its live settings
    // belong to the edited view only when that view is the open one.
    const snapshot =
      mode === "edit" && !isActiveView ? null : getViewConfig?.() ?? null;
    const baseConfig =
      mode === "edit"
        ? snapshot ?? initialValues?.config ?? {}
        : snapshot ?? {};

    let config = baseConfig;
    if (supportsDisplayTemplate) {
      if (displayTemplate?.enabled) {
        config = {
          ...baseConfig,
          display_template: normalizeDisplayTemplate(displayTemplate),
        };
      } else if (
        hadInitialTemplate ||
        baseConfig?.display_template !== undefined
      ) {
        config = {
          ...baseConfig,
          display_template: null,
        };
      }
    } else if (
      mode === "create" &&
      baseConfig?.display_template !== undefined
    ) {
      // The API accepts templates on trace views only.
      const { display_template: _omit, ...rest } = baseConfig;
      config = rest;
    }

    const basePayload = {
      name: trimmedName,
      visibility,
      config,
    };

    if (mode === "edit" && initialValues?.id) {
      const updatePayload = {
        id: initialValues.id,
        name: trimmedName,
        visibility,
        // Live settings build on the settings the page loaded. When somebody
        // changed the stored ones since, the page's older revision makes the
        // server refuse the save. The page keeps that revision after a rename,
        // a share or a save in this window too, which are no conflict.
        expected_revision:
          (snapshot && !isEqual(activeViewConfig, initialValues.config)
            ? getViewRevision?.()
            : null) ?? initialValues.revision,
      };
      // A view that is not open keeps its stored settings untouched.
      if (snapshot || config !== baseConfig) {
        updatePayload.config = config;
      }
      updateView(updatePayload, {
        onSuccess: (res) => {
          setConfirmSharing(false);
          onClose();
          onSuccess?.(res.data?.result);
        },
        onError: (err) => {
          enqueueSnackbar(
            getRequestErrorMessage(err, "Failed to update view"),
            {
              variant: "error",
            },
          );
        },
      });
    } else {
      createView(
        { project_id: projectId, tab_type: tabType, ...basePayload },
        {
          onSuccess: (res) => {
            setConfirmSharing(false);
            onClose();
            onSuccess?.(res.data?.result);
          },
          onError: (err) => {
            enqueueSnackbar(
              getRequestErrorMessage(err, "Failed to create view"),
              {
                variant: "error",
              },
            );
          },
        },
      );
    }
  };

  return (
    <>
      <Dialog
        open={open}
        onClose={onClose}
        maxWidth={false}
        fullWidth
        PaperProps={{
          component: "form",
          onSubmit: handleSubmit,
          sx: { maxWidth: 560 },
        }}
      >
        <DialogTitle>
          {mode === "edit" ? "Edit View" : "Create New View"}
        </DialogTitle>

        <DialogContent>
          <Stack spacing={2.5} sx={{ mt: 1 }}>
            <TextField
              autoFocus
              required
              label="Name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              size="small"
              fullWidth
              inputProps={{ maxLength: 255 }}
              error={isDuplicateName}
              helperText={
                isDuplicateName ? "A view with this name already exists." : ""
              }
            />

            <FormControl size="small" fullWidth disabled={mode === "edit"}>
              <InputLabel>Type</InputLabel>
              <Select
                value={tabType}
                label="Type"
                onChange={(e) => setTabType(e.target.value)}
              >
                {TAB_TYPES.map((t) => (
                  <MenuItem key={t.value} value={t.value}>
                    {t.label}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>

            <FormControl>
              <FormLabel sx={{ fontSize: 11, mb: 0.5 }}>Visibility</FormLabel>
              <RadioGroup
                value={visibility}
                onChange={(e) => setVisibility(e.target.value)}
                row
              >
                <FormControlLabel
                  value="personal"
                  control={<Radio size="small" />}
                  label="Personal"
                  // Only the creator can take a shared view back.
                  disabled={
                    mode === "edit" &&
                    initialValues?.visibility === "project" &&
                    initialValues?.is_owner === false
                  }
                  slotProps={{ typography: { variant: "body2" } }}
                />
                <FormControlLabel
                  value="project"
                  control={<Radio size="small" />}
                  label="Shared with project"
                  slotProps={{ typography: { variant: "body2" } }}
                />
              </RadioGroup>
            </FormControl>

            {supportsDisplayTemplate && (
              <DisplayTemplateEditor
                value={displayTemplate}
                onChange={setDisplayTemplate}
                sampleTrace={liveSampleTrace}
              />
            )}
          </Stack>
        </DialogContent>

        <DialogActions>
          <Button onClick={onClose} size="small">
            Cancel
          </Button>
          <LoadingButton
            type="submit"
            variant="contained"
            size="small"
            loading={isPending}
            disabled={
              !trimmedName || isDuplicateName || !templateValidation.valid
            }
          >
            {mode === "edit" ? "Save" : "Create"}
          </LoadingButton>
        </DialogActions>
      </Dialog>
      {confirmSharing && (
        <ShareViewDialog
          view={{
            name: trimmedName,
            visibility: initialValues?.visibility ?? "personal",
          }}
          projectName={projectName}
          pending={isPending}
          onClose={() => setConfirmSharing(false)}
          onConfirm={() => handleSubmit(null, true)}
        />
      )}
    </>
  );
};

ViewConfigModal.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  mode: PropTypes.oneOf(["create", "edit"]),
  initialValues: PropTypes.shape({
    id: PropTypes.string,
    revision: PropTypes.number,
    can_edit: PropTypes.bool,
    is_owner: PropTypes.bool,
    name: PropTypes.string,
    tab_type: PropTypes.string,
    visibility: PropTypes.string,
    config: PropTypes.object,
  }),
  // Edit mode: true when the edited view is the one open on the page.
  isActiveView: PropTypes.bool,
  projectId: PropTypes.string.isRequired,
  sampleTrace: PropTypes.object,
  projectName: PropTypes.string,
  onSuccess: PropTypes.func,
};

export default React.memo(ViewConfigModal);
