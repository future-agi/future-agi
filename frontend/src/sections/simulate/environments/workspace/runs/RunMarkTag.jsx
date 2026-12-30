import PropTypes from "prop-types";
import { Box, Tooltip } from "@mui/material";

import { VersionBadge } from "../versions/VersionBadge";
import { RUN_MARK_COPY } from "./runMark.constants";

/**
 * "Bridge run" or "New baseline" beside a marked run. Nothing on any other.
 * @param {{ mark?: string | null }} props
 */
export default function RunMarkTag({ mark = null }) {
  if (!mark || !RUN_MARK_COPY.label[mark]) return null;
  return (
    <Tooltip arrow title={RUN_MARK_COPY.tip[mark]}>
      <Box
        component="span"
        data-testid="run-mark"
        sx={{ display: "inline-flex", flexShrink: 0 }}
      >
        <VersionBadge label={RUN_MARK_COPY.label[mark]} role="discovery" />
      </Box>
    </Tooltip>
  );
}
RunMarkTag.propTypes = {
  mark: PropTypes.string,
};
