import EmptyContent from "src/components/empty-content";
import React from "react";
import { useTheme } from "@mui/material";
import { LoadingButton } from "@mui/lab";
import PropTypes from "prop-types";
import Iconify from "src/components/iconify";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

const EmptyCard = ({
  tab,
  setCurrentTab,
  action,
  actionLabel,
  targetTab = "data",
  showAction,
  requireEditPermission = true,
  datasetId,
  icon = "",
  title = "",
  description = "",
}) => {
  const theme = useTheme();
  const handleAddEvaluation = () => {
    if (targetTab) {
      setCurrentTab?.(targetTab);
    }
    action?.();
  };
  const { role } = useAuthContext();
  const shouldShowAction =
    showAction !== undefined ? showAction : !datasetId;

  // Swap to dark variant if available
  const resolvedIcon =
    theme.palette.mode === "dark" && icon
      ? icon.replace(/\.svg$/, "-dark.svg")
      : icon;

  return (
    <EmptyContent
      img={resolvedIcon || undefined}
      title={title}
      description={description}
      sx={{ width: "100%" }}
      action={
        shouldShowAction ? (
          <LoadingButton
            size="small"
            variant="contained"
            color="primary"
            type="submit"
            onClick={handleAddEvaluation}
            disabled={
              requireEditPermission &&
              !RolePermission.DATASETS[PERMISSIONS.UPDATE][role]
            }
            startIcon={
              <Iconify icon="solar:add-linear" width="14px" height="14px" />
            }
          >
            {actionLabel || `Add ${tab}`}
          </LoadingButton>
        ) : undefined
      }
    />
  );
};

EmptyCard.propTypes = {
  datasetId: PropTypes.any,
  tab: PropTypes.string,
  setCurrentTab: PropTypes.func,
  action: PropTypes.func,
  actionLabel: PropTypes.string,
  targetTab: PropTypes.string,
  showAction: PropTypes.bool,
  requireEditPermission: PropTypes.bool,
  icon: PropTypes.string,
  title: PropTypes.string,
  description: PropTypes.string,
};
export default EmptyCard;
