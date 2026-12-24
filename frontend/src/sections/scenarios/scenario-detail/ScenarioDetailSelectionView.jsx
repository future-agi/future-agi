import SelectionBar from "src/components/selection-bar";
import React from "react";
import { trackEvent } from "src/utils/Mixpanel";
import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import { useParams } from "react-router";
import { useDevelopDetailContext } from "src/sections/develop-detail/Context/DevelopDetailContext";
import { useRefreshScenarioGrid } from "./useRefreshScenarioGrid";
import { useDevelopSelectedRowsStoreShallow } from "src/sections/develop-detail/states";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { Events, PropertyName } from "src/utils/Mixpanel";
import { enqueueSnackbar } from "src/components/snackbar";
import CustomDialog from "src/sections/develop-detail/Common/CustomDialog/CustomDialog";
import DeleteRowAction from "src/sections/develop-detail/DataTab/Delete/DeleteRowAction";
import {
  SelectionUnresolved,
  deleteSelectedRows,
  selectedCount as countSelected,
  selectionProblem,
  takeSelection,
} from "src/sections/develop-detail/DataTab/DataGrid/selectionRows";
import {
  isConflict,
  refusalSentence,
  rowsWord,
} from "src/sections/develop-detail/DataTab/Versions/classicWrites";
import PropTypes from "prop-types";

const ScenarioDetailSelectionView = ({ dataset }) => {
  // The selection the open confirm names (takeSelection), or null. Exactly
  // that one is deleted, whatever filter or search the grid had on.
  const [confirmed, setConfirmed] = useState(null);

  const { scenarioId } = useParams();
  const refreshGrid = useRefreshScenarioGrid(scenarioId);
  const { selectAll, toggledNodes, resetSelectedRows } =
    useDevelopSelectedRowsStoreShallow((s) => ({
      selectAll: s.selectAll,
      toggledNodes: s.toggledNodes,
      resetSelectedRows: s.resetSelectedRows,
    }));

  const { role } = useAuthContext();

  const { gridApi } = useDevelopDetailContext();

  const unCheckedHandler = () => {
    resetSelectedRows();
    gridApi.current?.deselectAll();
  };

  const { mutate: onDeleteDatasetRow, isPending: isDeleting } = useMutation({
    // Reported here, so the app's own error toast stays quiet.
    meta: { errorHandled: true },
    mutationFn: deleteSelectedRows,
    onSuccess: (deleted, taken) => {
      trackEvent(Events.deleteRowSuccessful, {
        [PropertyName.deleteRow]: taken.selectAll
          ? { selectedAllExcept: taken.toggledNodes }
          : { selectedRow: taken.toggledNodes },
      });
      setConfirmed(null);
      unCheckedHandler();
      refreshGrid();
      enqueueSnackbar(
        deleted == null
          ? "Rows deleted successfully"
          : `${rowsWord(deleted)} deleted`,
        { variant: "success" },
      );
    },
    onError: (error) => {
      setConfirmed(null);
      enqueueSnackbar(refusalSentence(error, "Couldn't delete the rows."), {
        variant: "error",
      });
      // The page and the server count other rows: select again, on new ones.
      if (isConflict(error) || error instanceof SelectionUnresolved) {
        unCheckedHandler();
        refreshGrid();
      }
    },
  });

  const askToDelete = () => {
    trackEvent(Events.deleteRowClicked);
    try {
      setConfirmed(
        takeSelection({
          datasetId: dataset,
          api: gridApi.current,
          selectAll,
          toggledNodes,
          versioned: false,
        }),
      );
    } catch (error) {
      enqueueSnackbar(
        selectionProblem(error, "Couldn't read the selected rows."),
        { variant: "error" },
      );
      refreshGrid();
    }
  };

  const selectedCount = countSelected({
    selectAll,
    toggledNodes,
    total: gridApi.current?.getGridOption("context")?.totalRowCount,
  });

  return (
    <>
      <SelectionBar
        count={selectedCount}
        onCancel={() => unCheckedHandler()}
        actions={[
          {
            label: "Delete",
            icon: "solar:trash-bin-trash-linear",
            disabled: !RolePermission.DATASETS[PERMISSIONS.DELETE][role],
            onClick: askToDelete,
          },
        ]}
      />

      {confirmed && (
        <CustomDialog
          title={`Delete Row${confirmed.count > 1 ? `s` : ""}`}
          color="error"
          actionButton="Delete"
          open
          preTitleIcon="solar:trash-bin-trash-bold"
          onClose={() => setConfirmed(null)}
          loading={isDeleting}
          onClickAction={() => onDeleteDatasetRow(confirmed)}
        >
          <DeleteRowAction selectedCount={confirmed.count} />
        </CustomDialog>
      )}
    </>
  );
};

ScenarioDetailSelectionView.propTypes = {
  dataset: PropTypes.string.isRequired,
};

export default ScenarioDetailSelectionView;
