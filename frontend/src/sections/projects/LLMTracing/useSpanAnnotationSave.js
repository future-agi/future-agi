import { useMutation, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { getAnnotationSaveFailure } from "src/sections/project-detail/annotationSaveResult";

// Saves the annotations entered in the list's AnnotateDrawer. A 200 reply can
// still refuse some labels; they are named from the labels the drawer already
// loaded (useAnnotationLabels' query), so the save makes no extra request.
// The project pins the span id to the copy the list shows.
export const useSpanAnnotationSave = ({ projectId, onSaved }) => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (data) =>
      axios.post(endpoints.project.addAnnotationValuesForSpan(), {
        ...data,
        ...(projectId ? { project_id: projectId } : {}),
      }),
    onSuccess: (response) => {
      const pages = queryClient.getQueryData([
        "project-annotations-labels-paginated",
        projectId,
      ])?.pages;
      const labels = Array.isArray(pages)
        ? pages.flatMap((page) => page?.data?.results ?? [])
        : [];
      const failure = getAnnotationSaveFailure(response, labels);
      if (failure) {
        enqueueSnackbar(failure.message, { variant: failure.variant });
        return;
      }
      enqueueSnackbar("Annotation saved", { variant: "success" });
      onSaved?.();
    },
    onError: () => {
      enqueueSnackbar("Failed to save annotation", { variant: "error" });
    },
  });
};
