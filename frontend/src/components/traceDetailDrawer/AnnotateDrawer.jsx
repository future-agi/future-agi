import {
  Box,
  Button,
  Divider,
  IconButton,
  LinearProgress,
  Link,
  Typography,
} from "@mui/material";
import SideDrawer from "src/components/side-drawer";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useDeleteAnnotationLabel } from "./useDeleteAnnotationLabel";
import PropTypes from "prop-types";
import React, { useEffect, useMemo, useState } from "react";
import { useSelectedNode } from "./useSelectedNode";
import axios, { endpoints } from "src/utils/axios";
import Iconify from "src/components/iconify";
import { useForm } from "react-hook-form";
import AnnotationFieldWrapper from "src/sections/develop-detail/Annotations/CreateEditLabel/AnnotationFieldWrapper";
import { useAuthContext } from "src/auth/hooks";
import { ShowComponent } from "src/components/show";
import { transformLabelObject } from "src/sections/develop-detail/Annotations/CreateEditLabel/common";
import { useAnnotationLabels } from "src/api/annotation/annotation";
import { useScrollEnd } from "src/hooks/use-scroll-end";
import AnnotationFieldSkeleton from "src/sections/develop-detail/Annotations/CreateEditLabel/AnnotationFieldSkeleton";
import FormTextFieldV2 from "../FormTextField/FormTextFieldV2";
import { createFormSchema } from "./validation/validation";
import { zodResolver } from "@hookform/resolvers/zod";
import CreateEditLabel from "src/sections/develop-detail/Annotations/CreateEditLabel/CreateEditLabel";
import { annotationLabelEventFields } from "src/sections/develop-detail/Annotations/CreateEditLabel/annotationLabelEventFields";
import { PropertyName } from "src/utils/Mixpanel";
import { Events } from "src/utils/Mixpanel";
import { trackEvent } from "src/utils/Mixpanel/mixpanel";
import ConfirmAnnotationDelete from "./ConfirmAnnotationDelete";
import SvgColor from "../svg-color";

const AnnotateDrawerChild = ({
  onClose,
  onSubmit,
  defaultValues,
  projectId,
  onAnnotationChanges = null,
  showCreateLabel = false,
  failedReasons = null,
  isRefreshing = false,
}) => {
  const [openCreateEditLabel, setOpenCreateEditLabel] = useState(null);
  const { labels, fetchNextPage, isPending, isFetchingNextPage } =
    useAnnotationLabels(projectId);
  const [deleteLabelId, setDeleteLabelId] = useState(null);
  const formSchema = useMemo(() => {
    return createFormSchema(labels, defaultValues);
  }, [labels, defaultValues]);
  const { mutate: deleteAnnotationLabel, isPending: isDeletingLabel } =
    useDeleteAnnotationLabel({
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: ["callLogs"] });
        setDeleteLabelId(null);
        onAnnotationChanges?.();
      },
    });

  const {
    control,
    handleSubmit,
    setError,
    formState: { errors, dirtyFields },
  } = useForm({
    defaultValues,
    values: defaultValues,
    resetOptions: { keepDirtyValues: true, keepDirty: true, keepErrors: true },
    resolver: zodResolver(formSchema),
    mode: "onChange",
  });

  // A save sends the answers the person changed to a value, with the notes;
  // an answer left as it was stored, or changed back to it, is not sent
  // again. With no such answer, changed notes are sent with the answers as
  // they are, so a note is never lost. With nothing to send, the drawer closes.
  const submitChangedAnswers = (values, event) => {
    const { notes, ...answers } = values;
    const changed = Object.fromEntries(
      Object.entries(answers).filter(
        ([labelId, value]) =>
          dirtyFields[labelId] && value !== "" && value !== undefined,
      ),
    );
    if (Object.keys(changed).length > 0) {
      return onSubmit({ ...changed, notes }, event);
    }
    if (dirtyFields.notes) {
      return onSubmit({ ...answers, notes }, event);
    }
    return onClose();
  };

  // The server's reason for each label it did not save shows under that
  // label's field until the field is changed or the form is sent again.
  useEffect(() => {
    Object.entries(failedReasons ?? {}).forEach(([labelId, reason]) => {
      if (reason) {
        setError(labelId, { type: "server", message: reason });
      }
    });
  }, [failedReasons, setError]);
  const scrollContainer = useScrollEnd(() => {
    if (isPending || isFetchingNextPage) return;
    fetchNextPage();
  }, [fetchNextPage, isFetchingNextPage, isPending]);
  const queryClient = useQueryClient();

  return (
    <>
      <CreateEditLabel
        open={openCreateEditLabel}
        onClose={() => {
          setOpenCreateEditLabel(false);
        }}
        projectId={projectId}
        onSuccess={(_, variables) => {
          queryClient.invalidateQueries({
            queryKey: ["project-annotations-labels", projectId],
          });
          queryClient.invalidateQueries({
            queryKey: ["project-annotations-labels-paginated", projectId],
          });
          trackEvent(Events.projectAnnotation[variables.type], {
            [PropertyName.click]: annotationLabelEventFields(variables),
          });
          setOpenCreateEditLabel(null);
          onAnnotationChanges?.();
        }}
        editData={
          typeof openCreateEditLabel === "object" &&
          openCreateEditLabel !== null
            ? transformLabelObject(openCreateEditLabel)
            : null
        }
      />
      <Box
        sx={{
          overflowY: "auto",
          flex: 1,
        }}
        ref={scrollContainer}
      >
        {labels?.map((item, index) => {
          const transformedItem = transformLabelObject(item);
          return (
            <Box key={transformedItem.id} mb={2}>
              <AnnotationFieldWrapper
                index={index}
                labelName={transformedItem.name}
                type={transformedItem.type}
                settings={transformedItem.settings}
                control={control}
                fieldName={transformedItem.id}
                disableHotkeys={true}
                defaultOpen={true}
                error={errors[transformedItem.id]}
                showActionButtons={true}
                onEditLabelClick={() => setOpenCreateEditLabel(transformedItem)}
                onDeleteLabelClick={() => {
                  setDeleteLabelId(transformedItem.id);
                }}
              />
              {/* A text field shows its message in its own helper text. */}
              <ShowComponent
                condition={
                  transformedItem.type !== "text" &&
                  Boolean(errors[transformedItem.id]?.message)
                }
              >
                <Typography
                  component="p"
                  variant="caption"
                  color="error.main"
                  sx={{ mt: 0.5 }}
                >
                  {errors[transformedItem.id]?.message}
                </Typography>
              </ShowComponent>
            </Box>
          );
        })}
        <ShowComponent
          condition={!isPending && !isFetchingNextPage && labels.length !== 0}
        >
          <FormTextFieldV2
            control={control}
            fieldName="notes"
            size="small"
            label="Notes (optional)"
            fullWidth
            multiline
            rows={4}
            placeholder="Add optional notes here"
            sx={{
              mt: 1,
            }}
          />
        </ShowComponent>
        <ShowComponent condition={isFetchingNextPage || isPending}>
          <AnnotationFieldSkeleton hideButtons />
          <AnnotationFieldSkeleton hideButtons />
          <AnnotationFieldSkeleton hideButtons />
        </ShowComponent>
        <ShowComponent condition={showCreateLabel}>
          <Button
            sx={{ mt: 2 }}
            startIcon={
              <SvgColor
                width={14}
                sx={{ color: "inherit" }}
                src={"/assets/icons/ic_add.svg"}
              />
            }
            variant="outlined"
            color="primary"
            onClick={() => setOpenCreateEditLabel(true)}
          >
            Create Label
          </Button>
        </ShowComponent>
      </Box>

      <Box sx={{ display: "flex", gap: 2, pt: 2, justifyContent: "flex-end" }}>
        <Button onClick={onClose} variant="outlined">
          Cancel
        </Button>
        <Button
          color="primary"
          variant="contained"
          onClick={() => {
            if (Object.keys(dirtyFields).length === 0) {
              onClose();
            } else {
              handleSubmit(submitChangedAnswers)();
            }
          }}
          disabled={isRefreshing}
        >
          Annotate
        </Button>
      </Box>
      <ConfirmAnnotationDelete
        open={Boolean(deleteLabelId)}
        onClose={() => setDeleteLabelId(null)}
        onConfirm={() => deleteAnnotationLabel(deleteLabelId)}
        loading={isDeletingLabel}
      />
    </>
  );
};

AnnotateDrawerChild.propTypes = {
  onClose: PropTypes.func,
  onSubmit: PropTypes.func,
  defaultValues: PropTypes.object,
  projectId: PropTypes.string,
  showCreateLabel: PropTypes.bool,
  onAnnotationChanges: PropTypes.func,
  failedReasons: PropTypes.object,
  isRefreshing: PropTypes.bool,
};

const AnnotateDrawer = ({
  open,
  onClose,
  runName,
  observationType,
  observationName,
  onSubmit,
  projectId,
  voiceObserveSpanId = null,
  listSpanId = null,
  failedReasons = null,
}) => {
  const { selectedNode } = useSelectedNode();
  const { user } = useAuthContext();
  const updatedSpanId =
    listSpanId ?? (selectedNode ? selectedNode?.id : voiceObserveSpanId);
  const { data: spanAnnotationData, isPending, isFetching } = useQuery({
    queryKey: ["span-annotation", updatedSpanId, [user?.id], "contains"],
    queryFn: () => {
      return axios.get(endpoints.project.getAnnotationsForSpanId(), {
        params: {
          observation_span_id: updatedSpanId,
          annotators: JSON.stringify([user?.id]),
          exclude_annotators: JSON.stringify([]),
        },
      });
    },
    enabled: open,
    select: (data) => data?.data?.result,
    refetchOnWindowFocus: true,
  });

  const formDefaultValues = useMemo(() => {
    const newAnnotations = spanAnnotationData?.annotations.reduce(
      (acc, curr) => {
        acc[curr.annotation_label_id] = curr.annotation_value;
        return acc;
      },
      {},
    );

    return {
      ...newAnnotations,
      notes: spanAnnotationData?.notes?.[0]?.notes ?? "",
    };
  }, [spanAnnotationData]);
  return (
    <SideDrawer
      size="md"
      overlay
      open={open}
      onClose={onClose}
      BackdropProps={{ invisible: true }}
      PaperProps={{
        sx: { width: "40%", p: 2, display: "flex", flexDirection: "column" },
      }}
    >
      <ShowComponent condition={!isPending}>
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            flex: 1,
            overflow: "hidden",
          }}
        >
          <ShowComponent condition={voiceObserveSpanId === null}>
            <Box
              sx={{
                display: "flex",
                justifyContent: "space-between",
              }}
            >
              <Typography variant="h6">
                Annotate{" "}
                <ShowComponent condition={Boolean(runName)}>
                  {`- ${runName}`}
                </ShowComponent>
              </Typography>
              <IconButton onClick={onClose}>
                <Iconify icon="solar:close-linear" width={18} />
              </IconButton>
            </Box>

            <Typography
              sx={{
                mb: 1,
                fontSize: "14px",
                fontWeight: 400,
              }}
            >
              {observationType} - {observationName}
            </Typography>
          </ShowComponent>
          <ShowComponent condition={Boolean(voiceObserveSpanId)}>
            <Box
              sx={{
                display: "flex",
                flexDirection: "row",
                alignItems: "center",
                justifyContent: "space-between",
                mb: 1,
              }}
            >
              <Typography typography={"m2"} fontWeight={"fontWeightSemiBold"}>
                Label Configuration
              </Typography>
              <Box
                sx={{
                  display: "flex",
                  flexDirection: "row",
                  alignItems: "center",
                  gap: 1,
                }}
              >
                <Link
                  href="https://docs.futureagi.com/docs/observe/features/manual-tracing/annotating-using-api"
                  underline="always"
                  color="status.info.fg"
                  target="_blank"
                  rel="noopener noreferrer"
                  fontWeight="fontWeightMedium"
                >
                  Learn more
                </Link>
                <IconButton onClick={onClose}>
                  <Iconify icon="solar:close-linear" width={18} />
                </IconButton>
              </Box>
            </Box>
            <Divider />
          </ShowComponent>

          <ShowComponent condition={isPending || isFetching}>
            <LinearProgress />
          </ShowComponent>
          <ShowComponent condition={!isPending}>
            <AnnotateDrawerChild
              onClose={onClose}
              onSubmit={onSubmit}
              defaultValues={formDefaultValues}
              projectId={projectId}
              showCreateLabel={Boolean(voiceObserveSpanId)}
              failedReasons={failedReasons}
              isRefreshing={isFetching}
            />
          </ShowComponent>
        </Box>
      </ShowComponent>
    </SideDrawer>
  );
};

AnnotateDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  runName: PropTypes.string,
  observationType: PropTypes.string,
  observationName: PropTypes.string,
  onSubmit: PropTypes.func,
  projectId: PropTypes.string,
  voiceObserveSpanId: PropTypes.string,
  listSpanId: PropTypes.string,
  failedReasons: PropTypes.object,
};

export default AnnotateDrawer;
