import React from "react";
import PropTypes from "prop-types";
import CopyId from "src/sections/common/ux/CopyId";
import { rowApiCopyProps } from "./rowApiPath";

/**
 * The Row view's id chip: copy id and link always; `Copy API path` and
 * `Copy as API call` only where rowApiCopyProps offers them. The chip reads
 * `Copy ID`; the raw id is in its tooltip and on the clipboard, not in the
 * header.
 */
export default function RowIdChip({ datasetId, rowId, link }) {
  return (
    <CopyId
      id={rowId}
      short={12}
      showValue={false}
      link={link}
      {...rowApiCopyProps(datasetId, rowId)}
    />
  );
}

RowIdChip.propTypes = {
  datasetId: PropTypes.string,
  rowId: PropTypes.string,
  link: PropTypes.string,
};
