import PropTypes from "prop-types";
import { Box, Button, Stack, Typography } from "@mui/material";
import { relativeTime } from "src/utils/format-time";
import { useUndoHandEdit } from "src/api/simulate-environments/versions";
import { refusalText } from "../evals/refusalText";
import { REVIEW_COPY } from "../workspace.constants";
import { Refusal } from "../contract/ContractEditDialog";
import ViewerLock from "../../components/ViewerLock";

const COPY = REVIEW_COPY.handEdits;

/**
 * The environment draft's hand edits, oldest first, each with an Undo. A refused undo shows in the list's own alert
 * line, which stays when the drafts are read again and its row is gone.
 */
export default function HandEditsList({
  envId,
  draft,
  canEdit = true,
  reason = null,
  disabled = false,
}) {
  const undo = useUndoHandEdit(envId);
  const edits = draft?.handEdits || [];
  if (!edits.length && !undo.isError) return null;

  return (
    <Box component="section" aria-label={COPY.title}>
      <Typography
        component="h3"
        sx={{
          typography: "m3",
          fontWeight: "fontWeightMedium",
          px: 1.5,
          mb: 0.5,
        }}
      >
        {COPY.title}
      </Typography>
      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
        }}
      >
        {edits.map((edit) => (
          <Stack
            key={edit.id}
            direction="row"
            alignItems="center"
            spacing={1.5}
            sx={{
              px: 1.5,
              py: 1,
              "& + &": { borderTop: 1, borderColor: "divider" },
            }}
          >
            <Box flex={1} minWidth={0}>
              <Typography sx={{ typography: "s2" }}>{edit.summary}</Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                {COPY.madeBy(edit.by, edit.at ? relativeTime(edit.at) : null)}
              </Typography>
            </Box>
            {canEdit && (
              <ViewerLock locked={Boolean(reason)} title={reason || COPY.undo}>
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  aria-label={COPY.undoNamed(edit.summary)}
                  disabled={Boolean(reason) || disabled || undo.isPending}
                  onClick={() =>
                    undo.mutate({
                      editId: edit.id,
                      revision: draft.revision ?? 0,
                    })
                  }
                  sx={{ flexShrink: 0 }}
                >
                  {COPY.undo}
                </Button>
              </ViewerLock>
            )}
          </Stack>
        ))}
      </Box>
      {undo.isError && (
        <Box sx={{ px: 1.5, mt: 0.5 }}>
          <Refusal text={refusalText(undo.error, COPY.undoFailed)} />
        </Box>
      )}
    </Box>
  );
}

HandEditsList.propTypes = {
  envId: PropTypes.string,
  // The environment draft, as `toDrafts` maps it.
  draft: PropTypes.shape({
    revision: PropTypes.number,
    handEdits: PropTypes.arrayOf(
      PropTypes.shape({
        id: PropTypes.string.isRequired,
        summary: PropTypes.string,
        at: PropTypes.string,
        by: PropTypes.string,
      }),
    ),
  }),
  canEdit: PropTypes.bool,
  // Why Undo is held (the builder is working, a rebuild runs).
  reason: PropTypes.string,
  disabled: PropTypes.bool,
};
