import React from "react";
import PropTypes from "prop-types";
import { KeyStatus } from "src/sections/keys/view/KeyExpiryStatus";

export default function KeyStatusCell({ data }) {
  return <KeyStatus row={data} />;
}

KeyStatusCell.propTypes = { data: PropTypes.object };
