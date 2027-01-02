import { Box, Button, Stack, Typography } from "@mui/material";
import React, { useMemo } from "react";
import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import { useApiKeysStatus } from "src/api/model/api-keys";
import KeyCard from "src/sections/develop-detail/Common/ConfigureKeys/KeyCard";
import HeaderContent from "./HeaderContent";
import CustomModalKeyCard from "src/components/custom-model-dropdown/CustomModalKeyCard";
import CloudProviderCard from "src/components/custom-model-dropdown/CloudProviderCard";
import PropTypes from "prop-types";
import { filterAndSortProviders } from "../../../../components/custom-model-dropdown/KeysHelper";
import {
  useDeleteApiKey,
  DELETE_MODAL_TYPE,
} from "src/hooks/use-delete-api-key";
import { ConfirmDialog } from "src/components/custom-dialog";
import { LoadingButton } from "@mui/lab";
import SvgColor from "src/components/svg-color";
import ModelRoutes from "../../ModelRoutes";
import { useCustomModels } from "../../useModelRoutes";
import { getNextStepLabel } from "../../constant";
import { trackPostHogEvent } from "src/utils/PostHog/posthog";
import ErrorState from "src/sections/common/ux/ErrorState";
import { useAuthContext } from "src/auth/hooks";
import { READ_ONLY_ROLES, viewerCant } from "src/utils/rolePermissionMapping";

// A disabled fieldset switches off every field and button of the cards in it.
const LOCKABLE_SX = {
  border: 0,
  p: 0,
  m: 0,
  minWidth: 0,
  "&:disabled :disabled": { opacity: 0.6, pointerEvents: "none" },
};

const KeySection = ({ setCurrentLabel }) => {
  const navigate = useNavigate();
  const { data, isFetching, isError, error, refetch } = useApiKeysStatus({});
  const providersFailed = !data && isError;
  // The server refuses a Viewer every new, changed or deleted key and custom
  // model; which providers are set up stays readable.
  const { role } = useAuthContext();
  const isViewer = READ_ONLY_ROLES.includes(role);

  const { data: filteredCustomModels } = useCustomModels();

  const defaultModelProviders = useMemo(() => {
    return filterAndSortProviders(data, "text", "").filter(
      (provider) => String(provider?.provider || "").toLowerCase() !== "palm",
    );
  }, [data]);

  const cloudProviders = useMemo(() => {
    return filterAndSortProviders(data, "json", "");
  }, [data]);
  const {
    deleteNoun,
    openDeleteModal,
    setOpenDeleteModal,
    handleDeleteApiKey,
    isDeleting,
  } = useDeleteApiKey();

  return (
    <Box>
      <Box
        sx={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "flex-start",
          gap: 2,
          flexWrap: "wrap",
        }}
      >
        <HeaderContent
          title="Add model provider keys"
          description="Optional. Lets you run prompts, evals and experiments in Future AGI with your own OpenAI, Anthropic or other keys."
        />
        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          sx={{ flexShrink: 0 }}
        >
          <Button
            variant="outlined"
            size="small"
            onClick={() =>
              navigate(
                paths.dashboard.gateway?.providers ||
                  "/dashboard/gateway/providers",
              )
            }
          >
            Manage in AI Gateway
          </Button>
          <Button
            variant="text"
            size="small"
            sx={{ color: "text.secondary" }}
            onClick={() => {
              trackPostHogEvent("get_started_cta_clicked", {
                step: "keys",
                cta: "skip",
              });
              setCurrentLabel(getNextStepLabel("addKeys"));
            }}
          >
            Skip
          </Button>
        </Stack>
      </Box>
      <ModelRoutes
        inKeyCards
        sentence="Your organization has Future AGI credits, so there are two ways to call models."
      />
      {isViewer && (
        <Typography variant="body2" color="text.secondary" sx={{ mt: 2 }}>
          {viewerCant("add or change provider keys")}
        </Typography>
      )}
      <Box
        component="fieldset"
        disabled={isViewer && !providersFailed}
        sx={LOCKABLE_SX}
      >
      <Box
        data-testid="provider-cards-grid"
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
          p: 2,
          mt: 2,
          display: "grid",
          // One card a row on a phone, two side by side from sm up.
          gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
          gap: 1.5,
          alignContent: "start",
          overflowY: "auto",
          maxHeight: "436px",
          scrollbarGutter: "stable",
        }}
      >
        {providersFailed ? (
          <ErrorState
            compact
            thing="providers"
            error={error}
            onRetry={() => refetch()}
            sx={{ gridColumn: "1 / -1" }}
          />
        ) : (
          <>
            {defaultModelProviders?.map((d) => (
              <KeyCard
                key={d.provider}
                data={d}
                onClose={() => {}}
                isFetching={isFetching}
                onDeleteClick={() =>
                  setOpenDeleteModal({
                    id: d.id,
                    type: DELETE_MODAL_TYPE.NORMAL,
                  })
                }
              />
            ))}
            {(filteredCustomModels || [])?.map((model) => (
              <CustomModalKeyCard
                key={model.id}
                data={model}
                onDeleteClick={() =>
                  setOpenDeleteModal({
                    id: model?.id,
                    type: DELETE_MODAL_TYPE.CUSTOM,
                  })
                }
              />
            ))}
            {cloudProviders.map((provider) =>
              provider.type === "json" ? (
                <CloudProviderCard
                  key={provider.provider}
                  provider={provider}
                  showJsonField={false}
                  onDeleteClick={() =>
                    setOpenDeleteModal({
                      id: provider.id,
                      type: DELETE_MODAL_TYPE.NORMAL,
                    })
                  }
                />
              ) : (
                <KeyCard
                  key={provider.provider}
                  data={provider}
                  onClose={() => {}}
                  isFetching={isFetching}
                  onDeleteClick={() =>
                    setOpenDeleteModal({
                      id: provider.id,
                      type: DELETE_MODAL_TYPE.NORMAL,
                    })
                  }
                />
              ),
            )}
          </>
        )}
      </Box>
      </Box>
      <ConfirmDialog
        content={`Are you sure you want to delete this ${deleteNoun}?`}
        action={
          <LoadingButton
            loading={isDeleting}
            size="small"
            variant="contained"
            color="error"
            onClick={() => handleDeleteApiKey()}
            sx={{ color: "common.white" }}
            startIcon={
              <SvgColor width={14} src={"/assets/icons/ic_delete.svg"} />
            }
          >
            Delete
          </LoadingButton>
        }
        open={!!openDeleteModal}
        onClose={() => setOpenDeleteModal(null)}
        title={`Delete ${deleteNoun}`}
      />
    </Box>
  );
};

KeySection.propTypes = {
  setCurrentLabel: PropTypes.func,
};

export default KeySection;
