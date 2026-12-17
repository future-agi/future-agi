import React, { useContext } from "react";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import SelectionBar from "src/components/selection-bar";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { VIEWER_CANT_CREATE_ALERTS } from "src/sections/projects/runPermission";
import { useAlertStore } from "../../store/useAlertStore";

export default function RowActions() {
  const role = useContext(AuthContext)?.role;
  const canManageAlerts = role
    ? Boolean(RolePermission.OBSERVABILITY[PERMISSIONS.ADD_TASKS_ALERTS][role])
    : true;
  // hasUnMutedAlerts is for selected rows
  // currentPageHasMutedAlerts is for whole page selection "select all"
  const {
    selectedRows,
    hasUnMutedAlerts,
    currentPageHasMutedAlerts,
    handleOpenActionModal,
    selectedAll,
    excludingIds,
    totalRows,
    handleCancelSelection,
  } = useAlertStore();

  const count = selectedAll
    ? totalRows - excludingIds?.length
    : selectedRows.length;
  const isMute = selectedAll
    ? !currentPageHasMutedAlerts()
    : hasUnMutedAlerts();

  return (
    <SelectionBar
      count={count}
      onCancel={handleCancelSelection}
      actions={[
        {
          label: "Delete",
          icon: "solar:trash-bin-trash-linear",
          disabled: !canManageAlerts,
          tooltip: !canManageAlerts ? VIEWER_CANT_CREATE_ALERTS : undefined,
          onClick: () => handleOpenActionModal("delete"),
        },
        {
          label: isMute ? "Mute" : "Unmute",
          icon: isMute ? "solar:bell-off-linear" : "solar:bell-linear",
          disabled: !canManageAlerts,
          tooltip: !canManageAlerts ? VIEWER_CANT_CREATE_ALERTS : undefined,
          onClick: () => handleOpenActionModal(isMute ? "mute" : "unmute"),
        },
      ]}
    />
  );
}
