import React from "react";
import PropTypes from "prop-types";
import SvgColor from "src/components/svg-color";
import Iconify from "src/components/iconify";
import useNodeTypeCard from "./useNodeTypeCard";

/** Icon of a node type in its registry colour (served template or palette entry). */
export default function NodeTypeIcon({ type, size = 16 }) {
  const card = useNodeTypeCard(type);
  return card.iconSrc ? (
    <SvgColor
      src={card.iconSrc}
      sx={{ width: size, height: size, bgcolor: card.color }}
    />
  ) : (
    <Iconify icon={card.icon} width={size} sx={{ color: card.color }} />
  );
}

NodeTypeIcon.propTypes = {
  type: PropTypes.string,
  size: PropTypes.number,
};
