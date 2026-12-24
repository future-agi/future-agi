import { Box, Button, IconButton, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React, { useRef } from "react";
import Iconify from "src/components/iconify";
import { ShowComponent } from "src/components/show/ShowComponent";
import SvgColor from "src/components/svg-color";
import { EvalColumnStatusIcon } from "src/sections/common/EvalColumnStatusIcon";
import { getUniqueColorPalette } from "src/utils/utils";
import { useRerunColumnInExperimentStoreShallow } from "./states";
import { EXPERIMENT_COLUMN_STATUS } from "./constants";
import { ScoredBeforeEditChip } from "./ScoredBeforeEdit";

const iconStyle = {
  color: "text.secondary",
};
export const CustomExperimentColumnHeader = (props) => {
  const { displayName, showColumnMenu, col, hideMenu, head, index } = props;
  const refButton = useRef(null);

  const originType = col?.origin_type;
  const dataType = col?.data_type;
  const onMenuClicked = () => {
    showColumnMenu(refButton?.current);
  };

  const setSelectedSourceId = useRerunColumnInExperimentStoreShallow(
    (state) => state?.setSelectedSourceId,
  );
  // Offered by the view that mounts the confirm, for its reader.
  const canRerun = useRerunColumnInExperimentStoreShallow((state) =>
    Boolean(state?.rerunSourceIds?.includes(col?.source_id)),
  );
  const renderIcon = () => {
    if (props?.isGrouped) {
      const color = getUniqueColorPalette(index ? index - 1 : 0);
      return (
        <Box
          sx={{
            px: head ? "9px" : "0",
            py: head ? "3px" : "0",
            borderRadius: "4px",
            marginRight: head ? "9px" : "0",
            backgroundColor: color?.tagBackground,
          }}
        >
          <Typography
            variant="s2_1"
            color={color?.tagForeground}
            fontWeight={"fontWeightMedium"}
          >
            {head}
          </Typography>
        </Box>
      );
    } else if (originType === "run_prompt") {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_run_prompt.svg`}
          sx={{ width: 18, height: 18, color: "info.main" }}
        />
      );
    } else if (originType === "evaluation") {
      return (
        <EvalColumnStatusIcon
          col={col}
          defaultIcon="solar:check-circle-linear"
          defaultColor="info.success"
        />
      );
    } else if (
      originType === "optimisation" ||
      originType === "optimisation_evaluation"
    ) {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_optimize.svg`}
          sx={{ width: 18, height: 18, color: "primary.main" }}
        />
      );
    } else if (originType === "annotation_label") {
      return <Iconify icon="solar:pen-linear" sx={iconStyle} />;
    } else if (dataType === "text") {
      return <Iconify icon="solar:notes-linear" sx={iconStyle} />;
    } else if (dataType === "array") {
      return <Iconify icon="solar:brackets-linear" sx={iconStyle} />;
    } else if (dataType === "integer") {
      return <Iconify icon="solar:hashtag-linear" sx={iconStyle} />;
    } else if (dataType === "float") {
      return <Iconify icon="solar:hashtag-linear" sx={iconStyle} />;
    } else if (dataType === "boolean") {
      return (
        <Iconify icon="solar:tuning-2-linear" sx={iconStyle} />
      );
    } else if (dataType === "datetime") {
      return <Iconify icon="solar:calendar-linear" sx={iconStyle} />;
    } else if (dataType === "json") {
      return <Iconify icon="solar:braces-linear" sx={iconStyle} />;
    } else if (dataType === "image") {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_image.svg`}
          sx={{ width: 18, height: 18, color: "text.secondary" }}
        />
      );
    } else if (dataType === "audio") {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_audio.svg`}
          sx={{ width: 18, height: 18, color: "text.secondary" }}
        />
      );
    }
  };

  return (
    <Box
      id="bla"
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        width: "100%",
        "&:hover .rerun-button": {
          display: "flex",
          backgroundColor: "background.neutral !important",
        },
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.5,
          overflow: "hidden",
        }}
      >
        {renderIcon()}
        <Typography
          fontWeight={600}
          fontSize="12px"
          color={"text.secondary"}
          sx={{
            textOverflow: "ellipsis",
            overflow: "hidden",
          }}
        >
          {displayName}
        </Typography>
        <ScoredBeforeEditChip col={col} />
      </Box>
      {!hideMenu && (
        <IconButton size="small" ref={refButton} onClick={onMenuClicked}>
          <Iconify icon="solar:menu-dots-vertical-linear" />
        </IconButton>
      )}
      <ShowComponent condition={canRerun && originType === "experiment"}>
        <Button
          className="rerun-button"
          startIcon={<SvgColor src="/assets/icons/navbar/ic_evaluate.svg" />}
          variant="outlined"
          size="small"
          color="primary"
          onClick={() => {
            setSelectedSourceId(col?.source_id);
          }}
          disabled={[
            EXPERIMENT_COLUMN_STATUS.RUNNING,
            EXPERIMENT_COLUMN_STATUS.NOT_STARTED,
            EXPERIMENT_COLUMN_STATUS.QUEUED,
          ].includes(col?.status)}
          sx={{
            display: "none",
            flexShrink: 0,
            ":hover ": {
              display: "flex",
            },
            // A touch screen has no hover.
            "@media (hover: none)": { display: "flex" },
          }}
        >
          Re run
        </Button>
      </ShowComponent>
    </Box>
  );
};

CustomExperimentColumnHeader.propTypes = {
  displayName: PropTypes.string.isRequired,
  eSort: PropTypes.object,
  eMenu: PropTypes.object,
  eFilterButton: PropTypes.object,
  eFilter: PropTypes.object,
  eSortOrder: PropTypes.object,
  eSortAsc: PropTypes.object,
  eSortDesc: PropTypes.object,
  eSortNone: PropTypes.object,
  eText: PropTypes.object,
  menuButtonRef: PropTypes.object,
  filterButtonRef: PropTypes.object,
  sortOrderRef: PropTypes.object,
  sortAscRef: PropTypes.object,
  sortDescRef: PropTypes.object,
  sortNoneRef: PropTypes.object,
  filterRef: PropTypes.object,
  showColumnMenu: PropTypes.func,
  col: PropTypes.object,
  hideMenu: PropTypes.bool,
  isGrouped: PropTypes.bool,
  head: PropTypes.string,
  index: PropTypes.number,
};

export default CustomExperimentColumnHeader;
