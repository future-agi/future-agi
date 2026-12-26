import PropTypes from "prop-types";
import { Button, Tooltip } from "@mui/material";
import EmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";

const VIEWER_CREATE_LABEL_REASON =
  "Viewers can't create annotation labels. Ask a workspace admin for Member access.";

AnnotationLabelEmpty.propTypes = {
  onCreateClick: PropTypes.func.isRequired,
  canWrite: PropTypes.bool,
};

export default function AnnotationLabelEmpty({
  onCreateClick,
  canWrite = true,
}) {
  return (
    <EmptyState
      icon="solar:tag-linear"
      title="No labels yet"
      description="A label is what annotators score: thumbs up or down, a star rating, a number, a category or free text. Queues use them."
      action={
        <Tooltip title={!canWrite ? VIEWER_CREATE_LABEL_REASON : ""}>
          <span>
            <Button
              size="small"
              variant="contained"
              color="primary"
              startIcon={<Iconify icon="solar:add-linear" width={14} />}
              disabled={!canWrite}
              onClick={onCreateClick}
            >
              Create label
            </Button>
          </span>
        </Tooltip>
      }
      docsHref="https://docs.futureagi.com/docs/annotations/concepts/labels"
    />
  );
}
