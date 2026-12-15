import { ClosableDialog } from "src/components/custom-dialog";
import {
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
} from "@mui/material";
import PropTypes from "prop-types";

const PersonasBulkDeleteDialog = ({
  open,
  count,
  personas = [],
  skippedCount,
  onConfirm,
  onCancel,
  isLoading,
}) => (
  <ClosableDialog
    open={open}
    onClose={onCancel}
    maxWidth={false}
    PaperProps={{ sx: { maxWidth: 400 } }}
    fullWidth
  >
    <DialogTitle>
      Delete {count} persona{count !== 1 ? "s" : ""}?
    </DialogTitle>
    <DialogContent>
      <DialogContentText>
        This action cannot be undone.
        {skippedCount > 0 && (
          <>
            {" "}
            {skippedCount} Future AGI built-in persona
            {skippedCount !== 1 ? "s" : ""} will be skipped.
          </>
        )}
      </DialogContentText>
      <Box
        component="ul"
        aria-label="Personas to delete"
        sx={{ pl: 3, mb: 0, overflowWrap: "anywhere" }}
      >
        {personas.map((persona) => (
          <li key={persona.id}>{persona.name}</li>
        ))}
      </Box>
    </DialogContent>
    <DialogActions>
      <Button onClick={onCancel} disabled={isLoading}>
        Cancel
      </Button>
      <Button
        onClick={onConfirm}
        color="error"
        variant="contained"
        disabled={isLoading || count === 0}
      >
        {isLoading ? "Deleting..." : "Delete"}
      </Button>
    </DialogActions>
  </ClosableDialog>
);

PersonasBulkDeleteDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  count: PropTypes.number.isRequired,
  personas: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.oneOfType([PropTypes.string, PropTypes.number]).isRequired,
      name: PropTypes.string,
    }),
  ),
  skippedCount: PropTypes.number,
  onConfirm: PropTypes.func.isRequired,
  onCancel: PropTypes.func.isRequired,
  isLoading: PropTypes.bool,
};

export default PersonasBulkDeleteDialog;
