import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  Typography,
  IconButton,
  Box,
  useTheme,
  Divider,
  Stack,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { LoadingButton } from "@mui/lab";

const ConfirmRunEvaluations = ({
  open,
  onClose,
  onConfirm,
  selectedUserEvalList,
  loading,
  getNote,
  title,
  description = "This will overwrite previous evaluation results.",
  cancelLabel = "Cancel",
  confirmLabel = "Run Evaluations",
}) => {
  const theme = useTheme();
  const [evalsToRun, setEvalsToRun] = useState([]);

  useEffect(() => {
    if (open) {
      setEvalsToRun(selectedUserEvalList || []);
    }
  }, [selectedUserEvalList, open]);

  const handleRemoveEval = (id) => {
    const updated = evalsToRun.filter((e) => e.id !== id);
    setEvalsToRun(updated);
    if (updated.length === 0) {
      onClose();
    }
  };

  const handleSelectOnly = (evalItem) => {
    setEvalsToRun([evalItem]);
  };

  const handleResetAll = () => {
    setEvalsToRun(selectedUserEvalList || []);
  };

  const handleConfirm = () => {
    onConfirm(evalsToRun);
  };
  const totalCount = selectedUserEvalList?.length || 0;
  const canResetAll = totalCount > evalsToRun.length;
  // Read from the current list, so removing an eval also drops its note.
  const note = getNote ? getNote(evalsToRun) : null;
  return (
    <Dialog
      open={open}
      onClose={onClose}
      fullWidth
      PaperProps={{
        sx: {
          maxWidth: 560,
          maxHeight: 400,
          display: "flex",
          flexDirection: "column",
          paddingX: theme.spacing(2),
        },
      }}
    >
      <DialogTitle
        sx={{
          paddingTop: theme.spacing(1.5),
          paddingBottom: theme.spacing(0.5),
          paddingX: theme.spacing(0),
        }}
      >
        <Box display="flex" justifyContent="space-between" alignItems="center">
          <Typography fontSize={14} fontWeight={600} color="text.primary">
            {title ?? (
              <>
                Are you sure you want to run the following evaluation
                {evalsToRun.length !== 1 && "s"}?
              </>
            )}
          </Typography>
          <IconButton onClick={onClose} sx={{ p: 0 }}>
            <Iconify icon="solar:close-linear" color="text.primary" />
          </IconButton>
        </Box>
        <Typography variant="body2" color="text.secondary">
          {description}
        </Typography>
        {note && (
          <Typography variant="body2" color="text.secondary">
            {note}
          </Typography>
        )}
      </DialogTitle>

      <DialogContent
        sx={{
          overflow: "hidden",
          flexGrow: 1,
          px: theme.spacing(0),
          mb: theme.spacing(1),
        }}
      >
        <Divider />
        {canResetAll && (
          <Box
            display="flex"
            justifyContent="space-between"
            alignItems="center"
            mt={theme.spacing(1)}
          >
            <Typography variant="caption" color="text.secondary">
              {evalsToRun.length} of {totalCount} selected
            </Typography>
            <Button variant="text" size="small" onClick={handleResetAll}>
              Select all
            </Button>
          </Box>
        )}
        <Stack
          spacing={theme.spacing(1)}
          sx={{
            maxHeight: 160,
            overflowY: "auto",
            mt: theme.spacing(canResetAll ? 0.75 : 1.5),
            "&::-webkit-scrollbar": {
              width: "4px",
            },
            "&::-webkit-scrollbar-thumb": {
              backgroundColor: "action.disabledBackground",
              borderRadius: "4px",
            },
          }}
        >
          {evalsToRun.map((evalItem) => (
            <Box
              key={evalItem.id}
              display="flex"
              justifyContent="space-between"
              alignItems="center"
              height={46}
              border={1}
              borderColor="divider"
              p={theme.spacing(1.5)}
              borderRadius="8px"
            >
              <Typography fontSize={11} fontWeight={500}>
                {evalItem.name}
              </Typography>
              {evalsToRun.length > 1 && (
                <Stack direction="row" spacing={0.5} alignItems="center">
                  <Button
                    variant="text"
                    size="small"
                    aria-label={`Run only ${evalItem.name}`}
                    onClick={() => handleSelectOnly(evalItem)}
                  >
                    Only
                  </Button>
                  <IconButton
                    aria-label="remove-eval"
                    onClick={() => handleRemoveEval(evalItem.id)}
                    sx={{ width: 16, p: 0 }}
                  >
                    <Iconify
                      icon="solar:close-linear"
                      color="text.primary"
                      width={14}
                      height={14}
                    />
                  </IconButton>
                </Stack>
              )}
            </Box>
          ))}
        </Stack>
      </DialogContent>

      <DialogActions
        sx={{
          px: theme.spacing(0),
          pt: theme.spacing(2),
          pb: theme.spacing(2),
        }}
      >
        <Button
          variant="outlined"
          color="inherit"
          onClick={onClose}
          size="small"
          sx={{
            lineHeight: "16px",
          }}
        >
          {cancelLabel}
        </Button>
        <LoadingButton
          loading={loading}
          variant="contained"
          color="primary"
          size="small"
          onClick={handleConfirm}
          disabled={evalsToRun.length === 0}
          sx={{
            lineHeight: "16px",
          }}
        >
          {confirmLabel}
        </LoadingButton>
      </DialogActions>
    </Dialog>
  );
};

ConfirmRunEvaluations.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  onConfirm: PropTypes.func,
  selectedUserEvalList: PropTypes.array,
  loading: PropTypes.bool,
  getNote: PropTypes.func,
  title: PropTypes.node,
  description: PropTypes.node,
  cancelLabel: PropTypes.node,
  confirmLabel: PropTypes.node,
};

export default ConfirmRunEvaluations;
