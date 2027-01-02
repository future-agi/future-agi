import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { enqueueSnackbar } from "notistack";
import { RESPONSE_CODES } from "src/utils/constants";
import { getGatewayAuthenticationErrorMessage } from "src/utils/errorUtils";
import { decisionModelsQueryKey } from "src/api/evaluations/decision-models";
import { invalidateTopicsPricing } from "src/sections/topics/explore/api/topicsKeys";

export const DELETE_MODAL_TYPE = {
  CUSTOM: "custom",
  NORMAL: "normal",
};

// What the delete dialog and its messages call the thing being deleted.
const DELETE_NOUN = {
  [DELETE_MODAL_TYPE.CUSTOM]: "custom model",
  [DELETE_MODAL_TYPE.NORMAL]: "API key",
};

// Mirrors the app-level handler (handleError in src/utils/queryErrorHandler.js,
// the MutationCache onError in src/app.jsx): it shows a message only for a
// gateway authentication error or an error that carries the API's `result`,
// and never for a 429. A delete that fails any other way, such as a request
// that got no response, would otherwise end with no message at all.
const appHandlerShowsMessage = (error) =>
  error?.statusCode != RESPONSE_CODES.LIMIT_REACHED &&
  Boolean(getGatewayAuthenticationErrorMessage(error) || error?.result);

const showFallbackWhenAppIsSilent = (type) => (error) => {
  if (appHandlerShowsMessage(error)) return;
  enqueueSnackbar(`We couldn't delete this ${DELETE_NOUN[type]}. Try again.`, {
    variant: "error",
  });
};

export const useDeleteApiKey = () => {
  const queryClient = useQueryClient();
  const [openDeleteModal, setModal] = useState(null);
  const [type, setType] = useState(DELETE_MODAL_TYPE.NORMAL);

  // The type outlives the modal, so the dialog keeps its words as it fades out.
  const setOpenDeleteModal = (modal) => {
    if (modal) setType(modal.type);
    setModal(modal);
  };

  const { mutate: deleteApiKey, isPending: isDeletingApiKey } = useMutation({
    mutationFn: (id) => axios.delete(endpoints.develop.apiKey.delete(id)),
    onSuccess: () => {
      enqueueSnackbar("API key has been deleted", { variant: "success" });
      queryClient.invalidateQueries({
        queryKey: ["model-list"],
      });
      queryClient.invalidateQueries({ queryKey: ["api-key-status"] });
      queryClient.invalidateQueries({
        queryKey: ["get-started", "first-checks"],
      });
      queryClient.invalidateQueries({ queryKey: decisionModelsQueryKey });
      queryClient.invalidateQueries({ queryKey: ["ask-estimate"] });
      invalidateTopicsPricing(queryClient);
      setOpenDeleteModal(null);
    },
    onError: showFallbackWhenAppIsSilent(DELETE_MODAL_TYPE.NORMAL),
  });

  const { mutate: deleteCustomModel, isPending: isDeletingCustomModel } =
    useMutation({
      mutationFn: (id) =>
        axios.delete(endpoints.settings.customModal.deleteModel, {
          data: { ids: [id] },
        }),
      onSuccess: () => {
        enqueueSnackbar("Custom model has been deleted", {
          variant: "success",
        });
        queryClient.invalidateQueries({ queryKey: ["customModals"] });
        queryClient.invalidateQueries({ queryKey: ["model-list"] });
        queryClient.invalidateQueries({
          queryKey: ["get-started", "first-checks"],
        });
        setOpenDeleteModal(null);
      },
      onError: showFallbackWhenAppIsSilent(DELETE_MODAL_TYPE.CUSTOM),
    });

  const handleDeleteApiKey = () => {
    if (!openDeleteModal) return;

    if (openDeleteModal.type === DELETE_MODAL_TYPE.CUSTOM) {
      deleteCustomModel(openDeleteModal.id);
    } else {
      deleteApiKey(openDeleteModal.id);
    }
  };

  return {
    deleteNoun: DELETE_NOUN[type],
    openDeleteModal,
    setOpenDeleteModal,
    handleDeleteApiKey,
    isDeletingApiKey,
    isDeletingCustomModel,
    isDeleting: isDeletingApiKey || isDeletingCustomModel,
  };
};
