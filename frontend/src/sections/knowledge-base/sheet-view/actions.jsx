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

export default function Actions({
  sx,
  selectedFiles,
  onClearSelection,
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
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const handleActionClick = (action) => {
    switch (action) {
      case "Cancel":
        onClearSelection();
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
  // A select-all lists its files only when every match was loaded.
  const selectionListed = !selectedAll || selectedFiles?.length === count;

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
              disabled: !selectionListed || !selectionReady,
              tooltip: !selectionListed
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
              onClick: () => {
                if (RolePermission.KNOWLEDGE_BASE[PERMISSIONS.DELETE][role]) {
                  handleActionClick("Delete");
                }
              },
            },
          ]}
        />
      ) : (
        <Stack direction={"row"} alignItems={"center"} gap={"16px"}>
          {/* <CustomTooltip show={true} title={"Edit Name"} arrow> */}
          <IconButton
            onClick={() => {
              if (RolePermission.KNOWLEDGE_BASE[PERMISSIONS.UPDATE][role]) {
                setOpenEditDialog(true);
              }
            }}
            sx={{
              padding: 0,
              margin: 0,
              width: "16px",
            }}
          >
            <Box component={"img"} src="/assets/icons/ic_pen.svg" />
          </IconButton>
          {/* </CustomTooltip> */}
          <Button
            disabled={status?.status !== "Completed"}
            onClick={() => onUseInEnvironment(null)}
            variant="outlined"
            color="primary"
          >
            Use in Environment
          </Button>
          <Button
            disabled={status?.status !== "Completed"}
            onClick={() => {
              if (RolePermission.KNOWLEDGE_BASE[PERMISSIONS.CREATE][role]) {
                handleActionClick("create-synthetic-data");
              }
            }}
            sx={{
              typography: "s1",
            }}
            variant="contained"
            color="primary"
          >
            Create Synthetic data
          </Button>
          <Button
            type="button"
            sx={{
              typography: "s1",
            }}
            startIcon={<Iconify icon="solar:add-linear" />}
            variant="outlined"
            color="primary"
            onClick={() => {
              if (RolePermission.KNOWLEDGE_BASE[PERMISSIONS.UPDATE][role]) {
                setOpenAddRow();
              }
            }}
          >
            Add docs
          </Button>
        </Stack>
      )}
    </Stack>
  );
}

Actions.propTypes = {
  sx: PropTypes.object,
  selectedFiles: PropTypes.array,
  onClearSelection: PropTypes.func.isRequired,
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
