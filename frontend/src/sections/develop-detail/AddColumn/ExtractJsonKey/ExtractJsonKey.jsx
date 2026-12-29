import SideDrawer from "src/components/side-drawer";
import { Box, IconButton, Typography } from "@mui/material";
import useMediaQuery from "@mui/material/useMediaQuery";
import React, { useEffect, useMemo, useState } from "react";
import { useForm } from "react-hook-form";
import Iconify from "src/components/iconify";
import PropTypes from "prop-types";
import RerunScopeField from "../RerunScopeField";
import { withRerunScope } from "../rerunScope";
import { zodResolver } from "@hookform/resolvers/zod";
import { useParams } from "react-router";
import { useMutation, useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { SNACKBAR_AUTO_HIDE_MS } from "src/components/snackbar/styles";
import { isPhoneToastWidth } from "src/components/snackbar/toastPlacement";
import { ExtractJsonKeyValidationSchema } from "./validation";
import PreviewAddColumn from "../PreviewAddColumn";
import { LoadingButton } from "@mui/lab";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import { FormSearchSelectFieldControl } from "src/components/FromSearchSelectField";
import { useExtractJsonKeyStore } from "../../states";
import { useDevelopDetailContext } from "../../Context/DevelopDetailContext";
import {
  useDatasetColumnConfig,
  useGetJsonColumnSchema,
} from "src/api/develop/develop-detail";
import DynamicColumnSkeleton from "../DynamicColumnSkeleton";
import { ShowComponent } from "../../../../components/show";
import { isJsonColumn } from "./columnFilterUtils";
import { rerunResultToast } from "../rerunResult";
import {
  RIGHT_DRAWER_CONTENT_FITS_PHONE,
  rightDrawerLayer,
} from "src/utils/drawerLayer";

// Phones (below sm): the drawer paper scrolls the form and, under it, the
// Test output, so the title row is pinned to the paper's top.
const PHONE_MEDIA = "@media (max-width:599.95px)";
// Room the pinned title row (20px padding + the close button) leaves at the
// top when the Test output is scrolled into view under it.
const PINNED_HEADER_PX = 56;

const PREVIEW_DONE = "Preview generated successfully";
import useRerunDependentColumns from "../../DataTab/useRerunDependentColumns";

const getDefaultValue = () => {
  return {
    column_id: "",
    json_key: "",
    new_column_name: "",
    concurrency: "",
  };
};

export const ExtractJsonKeyChild = ({
  initialData,
  onFormSubmit,
  onClose,
  editId,
}) => {
  const { refreshGrid } = useDevelopDetailContext();
  const phone = useMediaQuery((theme) => theme.breakpoints.down("sm"));
  // On a phone the Test confirmation shows here, under the title, instead
  // of as a toast: phone toasts sit at the top, over the title and close.
  const [previewNotice, setPreviewNotice] = useState("");
  useEffect(() => {
    if (!previewNotice) return undefined;
    const timer = setTimeout(() => setPreviewNotice(""), SNACKBAR_AUTO_HIDE_MS);
    return () => clearTimeout(timer);
  }, [previewNotice]);

  const { control, handleSubmit, reset } = useForm({
    defaultValues: getDefaultValue(),
    resolver: zodResolver(
      ExtractJsonKeyValidationSchema(!!onFormSubmit, !!editId),
    ),
  });

  const { dataset } = useParams();
  const allColumns = useDatasetColumnConfig(dataset);
  const promptToRerunDependents = useRerunDependentColumns(dataset);
  // refetchOnMount: "always" ensures the schema is fresh when the drawer opens,
  // so a newly-created api_call column isn't hidden by a stale cache entry.
  const { data: jsonSchemas = {} } = useGetJsonColumnSchema(dataset, {
    refetchOnMount: "always",
  });

  const columnOptions = useMemo(
    () =>
      allColumns
        ?.filter((column) => isJsonColumn(column, jsonSchemas))
        ?.map((column) => ({
          label: column.headerName,
          value: column.field,
        })),
    [allColumns, jsonSchemas],
  );

  useEffect(() => {
    if (initialData) {
      reset(initialData);
    } else if (!editId) {
      // Reset to default values when opening for new column (no editId)
      reset(getDefaultValue());
    }
  }, [initialData, reset, editId]);

  const { mutate: addColumn, isPending: isSubmitting } = useMutation({
    mutationFn: (data) =>
      axios.post(endpoints.develop.addColumns.extractJsonKey(dataset), data),
    onSuccess: () => {
      enqueueSnackbar("Extract JSON column created successfully", {
        variant: "success",
      });
      refreshGrid(null, true);
      onClose();
    },
  });

  // const onSubmit = (formValues) => addColumn(formValues);

  const {
    data: previewData,
    isSuccess,
    mutate: preview,
    isPending: isPreviewPending,
  } = useMutation({
    mutationFn: (data) =>
      axios.post(
        endpoints.develop.addColumns.preview(dataset, "extract_json"),
        data,
      ),
    onMutate: () => setPreviewNotice(""),
    onSuccess: () => {
      if (isPhoneToastWidth(window.innerWidth)) {
        setPreviewNotice(PREVIEW_DONE);
        return;
      }
      enqueueSnackbar(PREVIEW_DONE, {
        variant: "success",
      });
    },
  });

  const { mutate: updateColumn, isPending: isUpdating } = useMutation({
    mutationFn: (data) =>
      axios.post(
        endpoints.develop.addColumns.updateDynamicColumn(editId),
        data,
      ),
    onSuccess: (res) => {
      const toast = rerunResultToast("Extract a JSON Key", res);
      enqueueSnackbar(toast.text, { variant: toast.variant });
      promptToRerunDependents(editId);
      refreshGrid();
      onClose();
    },
  });

  const [rerunScope, setRerunScope] = useState("all");
  const onSubmit = (formValues) => {
    if (editId) {
      updateColumn(
        withRerunScope(
          {
            config: formValues,
            operation_type: "extract_json",
          },
          rerunScope,
        ),
      );
      return;
    }
    if (onFormSubmit) {
      onFormSubmit({ ...formValues, type: "extract_json" });
    } else {
      addColumn(formValues);
    }
  };

  const handlePreview = handleSubmit(({ column_id, json_key }) => {
    // The preview takes only the column and the key; it answers 400 to any
    // other field (concurrency, the new column's name).
    if (!onFormSubmit) {
      preview({ column_id, json_key });
    }
  });

  const testOutput = !onFormSubmit && (
    <PreviewAddColumn open={isSuccess} previewData={previewData} />
  );

  return (
    <Box
      sx={{
        display: "flex",
        height: "100vh",
        // The paper is a flex column. Don't let it shrink this panel to
        // one screen tall: the sticky header's range must span all the
        // Test output, not end where the preview starts overflowing.
        [PHONE_MEDIA]: { height: "auto", minHeight: "100vh", flexShrink: 0 },
      }}
    >
      {!phone && testOutput}
      <Box
        sx={{
          padding: "20px",
          display: "flex",
          flexDirection: "column",
          gap: 2,
          height: "100%",
          // 550px; on a phone no wider than the screen, so the
          // right-anchored drawer keeps its title in view.
          width: "min(550px, 100vw)",
          // On a phone the Test output is inside the form, after its
          // buttons, so the title row stays pinned over all of it.
          [PHONE_MEDIA]: { height: "auto" },
        }}
        component="form"
        onSubmit={handleSubmit(onSubmit)}
      >
        <Box
          sx={{
            mb: 2,
            // On a phone the title stays in reach, with the form's padding
            // inside its opaque background. Desktop keeps its scroll behavior.
            [PHONE_MEDIA]: {
              position: "sticky",
              top: 0,
              zIndex: 3,
              backgroundColor: "background.paper",
              mt: "-20px",
              mx: "-20px",
              pt: "20px",
              px: "20px",
            },
          }}
        >
          <Box
            sx={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
            }}
          >
            <Typography fontWeight={600} color="text.secondary">
              {editId ? "Edit Extract JSON Key" : "Extract JSON Key"}
            </Typography>
            <IconButton
              aria-label="Close"
              onClick={() => {
                reset();
                onClose();
              }}
              size="small"
            >
              <Iconify icon="solar:close-linear" />
            </IconButton>
          </Box>
          <Typography
            role="status"
            typography="s2"
            color="success.dark"
            sx={{ "&:not(:empty)": { pt: 1 } }}
          >
            {previewNotice}
          </Typography>
        </Box>
        <Box
          sx={{
            gap: 2,
            display: "flex",
            flexDirection: "column",
            flex: 1,
            overflow: "auto",
            pt: onFormSubmit ? 2 : 1,
          }}
        >
          {!onFormSubmit && !editId && (
            <FormTextFieldV2
              label="Name"
              size="small"
              placeholder="Enter column name"
              control={control}
              fieldName="new_column_name"
            />
          )}
          <FormSearchSelectFieldControl
            fullWidth
            label="Column"
            size="small"
            control={control}
            fieldName="column_id"
            options={columnOptions}
            noOptions={"No suitable column"}
          />
          <FormTextFieldV2
            label="JSON Key"
            size="small"
            control={control}
            fieldName="json_key"
            placeholder="Enter JSON Path of the key (to be extracted)"
          />

          <FormTextFieldV2
            label="Concurrency"
            size="small"
            control={control}
            placeholder="Enter concurrency"
            fieldName="concurrency"
            fieldType="number"
          />
        </Box>
        {editId && (
          <RerunScopeField value={rerunScope} onChange={setRerunScope} />
        )}
        <Box sx={{ display: "flex", gap: 1, alignItems: "center" }}>
          {!onFormSubmit && (
            <LoadingButton
              loading={isPreviewPending}
              variant="outlined"
              fullWidth
              size="small"
              onClick={handlePreview}
            >
              Test
            </LoadingButton>
          )}
          <LoadingButton
            loading={isSubmitting || isUpdating}
            type="submit"
            variant="contained"
            color="primary"
            fullWidth
            size="small"
          >
            {editId
              ? "Update Column"
              : onFormSubmit
                ? "Save"
                : "Create New Column"}
          </LoadingButton>
        </Box>
        {/* A block box: the pane's own phone rule wraps a row its parent
            lays out, which the form's column must not do. */}
        {phone && testOutput && <Box>{testOutput}</Box>}
      </Box>
    </Box>
  );
};

ExtractJsonKeyChild.propTypes = {
  initialData: PropTypes.object,
  onFormSubmit: PropTypes.func,
  onClose: PropTypes.func,
  editId: PropTypes.string,
};

const ExtractJsonKey = ({ initialData, onFormSubmit }) => {
  // Using individual store
  const { openExtractJsonKey, setOpenExtractJsonKey } =
    useExtractJsonKeyStore();

  const onClose = () => {
    setOpenExtractJsonKey(false);
  };

  const editId = openExtractJsonKey?.editId;

  const { data: columnConfig, isLoading: isLoadingColumnConfig } = useQuery({
    queryKey: ["dynamic-column-config", editId],
    queryFn: () =>
      axios.get(endpoints.develop.addColumns.getColumnConfig(editId)),
    enabled: Boolean(editId),
    select: (data) => data?.data?.result?.metadata,
  });
  return (
    <SideDrawer
      size="md"
      open={openExtractJsonKey}
      // On a phone no wider than the screen and starting at its left edge.
      sx={RIGHT_DRAWER_CONTENT_FITS_PHONE}
      onClose={onClose}
      variant="persistent"
      PaperProps={{
        sx: {
          height: "100vh",
          position: "fixed",
          // Below md above the app's top bar, so the title and Close show.
          zIndex: (theme) => rightDrawerLayer(theme, 2),
          borderRadius: "8px",
          backgroundColor: "background.paper",
          // The Test output, brought into view on a phone, stops under the
          // pinned title row.
          [PHONE_MEDIA]: { scrollPaddingTop: `${PINNED_HEADER_PX}px` },
        },
      }}
      ModalProps={{
        BackdropProps: {
          style: { backgroundColor: "transparent" },
        },
      }}
    >
      {/* Mount the child only while the drawer is open. The drawer is
          variant="persistent" so it stays in the DOM, which means without
          this gate the child + its useGetJsonColumnSchema hook would mount
          once on first open and never refetch — newly-created API call
          columns would stay invisible until a full page refresh. Gating
          on openExtractJsonKey forces a fresh mount each open, which makes
          the existing `refetchOnMount: "always"` on the schema hook actually
          do its job. */}
      {openExtractJsonKey && (
        <>
          {isLoadingColumnConfig && (
            <Box sx={{ minWidth: "min(510px, 100vw)", height: "100%" }}>
              <DynamicColumnSkeleton />
            </Box>
          )}
          <ShowComponent condition={!isLoadingColumnConfig}>
            <ExtractJsonKeyChild
              initialData={columnConfig ?? initialData}
              onFormSubmit={onFormSubmit}
              onClose={onClose}
              editId={editId}
            />
          </ShowComponent>
        </>
      )}
    </SideDrawer>
  );
};

ExtractJsonKey.propTypes = {
  initialData: PropTypes.object,
  onFormSubmit: PropTypes.func,
};

export default ExtractJsonKey;
