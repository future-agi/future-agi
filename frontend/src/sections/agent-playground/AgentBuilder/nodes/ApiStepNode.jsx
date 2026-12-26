import React, { memo } from "react";
import PropTypes from "prop-types";
import { Typography } from "@mui/material";
import BaseNode from "./BaseNode";
import { NODE_TYPES, getNodeTypeConfig } from "../../utils/constants";

/** A step set up through the API, such as If/Else, under the name of its kind. */
const ApiStepNode = ({ id, data, isConnectable, selected }) => (
  <BaseNode
    id={id}
    data={data}
    isConnectable={isConnectable}
    selected={selected}
    type={NODE_TYPES.API_STEP}
    content={
      <Typography typography="s2_1" color="text.secondary" noWrap>
        {getNodeTypeConfig({ type: NODE_TYPES.API_STEP, data }).title}
      </Typography>
    }
  />
);

ApiStepNode.propTypes = {
  id: PropTypes.string.isRequired,
  data: PropTypes.object.isRequired,
  isConnectable: PropTypes.bool,
  selected: PropTypes.bool,
};

export default memo(ApiStepNode);
