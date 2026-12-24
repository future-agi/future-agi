import SelectionBar from "src/components/selection-bar";
import { Box, Button, IconButton, Stack } from "@mui/material";
import PropTypes from "prop-types";
import { useQueryClient } from "@tanstack/react-query";
import React from "react";
import { useNavigate } from "react-router";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { useAuthContext } from "src/auth/hooks";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";

const VIEWER_REASON =
  "Viewers can't change a knowledge base. Ask a workspace admin for Member access.";

export default function Actions({
  sx,
  selectedFiles,
  setSelectedFiles,
  setSelectedAll,
  gridRef,
  setOpenDeleteDialog,
  setSearchQuery,
  searchQuery,
  status,
  setOpenAddRow,
  knowledgeId,
  setOpenEditDialog,
  selectedAll,
  totalRows,
  excludingIds,
  onUseInEnvironment,
}) {
  const { role } = useAuthContext();
  // A role not known yet holds nothing back: the server has the last word.
  const canWrite = role
    ? Boolean(RolePermission.KNOWLEDGE_BASE[PERMISSIONS.UPDATE][role])
    : true;
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const handleActionClick = (action) => {
    switch (action) {
      case "Cancel":
        if (gridRef.current) {
          gridRef.current.api.deselectAll();
          setSelectedFiles([]);
          setSelectedAll(false);
        }
        break;
      case "Delete":
        setOpenDeleteDialog(true);
        break;

      case "create-synthetic-data":
        queryClient.invalidateQueries({
          queryKey: ["knowledge-base"],
        });
        navigate("/dashboard/develop/create-synthetic-dataset", {
          state: {
            // openSyntheticDrawer: true,
            knowledgeId,
          },
        });
        break;
      default:
        break;
    }
  };

  const selectionReady =
    ["Completed", "PartialCompleted"].includes(status?.status) &&
    selectedFiles?.length > 0 &&
    selectedFiles.every((file) => file.status === "Completed");
  const count = selectedAll
    ? totalRows - excludingIds?.length
    : selectedFiles.length;

  return (
    <Stack
      sx={{
        ...sx,
      }}
      direction={"row"}
      justifyContent={"space-between"}
    >
      <FormSearchField
        size="small"
        placeholder="Search"
        sx={{ minWidth: "360px" }}
        searchQuery={searchQuery}
        onChange={(e) => setSearchQuery(e.target.value)}
      />

      {selectedAll || selectedFiles?.length > 0 ? (
        <SelectionBar
          count={count}
          onCancel={() => handleActionClick("Cancel")}
          sx={{ mr: "5px" }}
          actions={[
            {
              label: "Use in Environment",
              icon: "solar:folder-with-files-linear",
              disabled: selectedAll || !selectionReady,
              tooltip: selectedAll
                ? "Clear Select all and choose exact files"
                : !selectionReady
                  ? "Choose files that have finished processing"
                  : "",
              onClick: () =>
                onUseInEnvironment(selectedFiles.map((file) => file.id)),
            },
            {
              label: "Delete",
              icon: "solar:trash-bin-trash-linear",
              disabled: !canWrite,
              tooltip: canWrite ? "" : VIEWER_REASON,
              onClick: () => handleActionClick("Delete"),
            },
          ]}
        />
      ) : (
        <Stack direction={"row"} alignItems={"center"} gap={"16px"}>
          {/* <CustomTooltip show={true} title={"Edit Name"} arrow> */}
          <ViewerLock locked={!canWrite} title={VIEWER_REASON}>
            <IconButton
              disabled={!canWrite}
              onClick={() => setOpenEditDialog(true)}
              sx={{
                padding: 0,
                margin: 0,
                width: "16px",
                "&.Mui-disabled": { opacity: 0.4 },
              }}
            >
              <Box component={"img"} src="/assets/icons/ic_pen.svg" />
            </IconButton>
          </ViewerLock>
          {/* </CustomTooltip> */}
          <Button
            disabled={status?.status !== "Completed"}
            onClick={() => onUseInEnvironment(null)}
            variant="outlined"
            color="primary"
          >
            Use in Environment
          </Button>
          <ViewerLock
            locked={!canWrite}
            title="Viewers can't create datasets. Ask a workspace admin for Member access."
          >
            <Button
              disabled={status?.status !== "Completed" || !canWrite}
              onClick={() => handleActionClick("create-synthetic-data")}
              sx={{
                typography: "s1",
              }}
              variant="contained"
              color="primary"
            >
              Create Synthetic data
            </Button>
          </ViewerLock>
          <ViewerLock locked={!canWrite} title={VIEWER_REASON}>
            <Button
              type="button"
              sx={{
                typography: "s1",
              }}
              startIcon={<Iconify icon="solar:add-linear" />}
              variant="outlined"
              color="primary"
              disabled={!canWrite}
              onClick={() => setOpenAddRow()}
            >
              Add docs
            </Button>
          </ViewerLock>
        </Stack>
      )}
    </Stack>
  );
}

Actions.propTypes = {
  sx: PropTypes.object,
  selectedFiles: PropTypes.array,
  setSelectedFiles: PropTypes.array,
  gridRef: PropTypes.object.isRequired,
  setSelectedAll: PropTypes.func,
  setOpenDeleteDialog: PropTypes.func,
  setSearchQuery: PropTypes.func,
  searchQuery: PropTypes.func,
  status: PropTypes.object,
  setOpenAddRow: PropTypes.func,
  knowledgeId: PropTypes.string,
  setOpenEditDialog: PropTypes.func,
  totalRows: PropTypes.number,
  selectedAll: PropTypes.bool,
  excludingIds: PropTypes.array,
  onUseInEnvironment: PropTypes.func.isRequired,
};
