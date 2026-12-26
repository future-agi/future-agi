import {
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  Typography,
  useTheme,
} from "@mui/material";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import React, { useState } from "react";
import PropTypes from "prop-types";
import { ShowComponent } from "../../../../components/show/ShowComponent";
import { LoadingButton } from "@mui/lab";

export default function CreateSyntheticDatasetOptionModal({
  open,
  onClose,
  onAction,
  isLoading,
  editMode,
  onStop,
  rowCount,
}) {
  // The form's number is how many rows are generated, so an append adds that
  // many whatever the dataset holds now.
  const rowsText = Number(rowCount) > 0 ? `${rowCount} new rows` : "new rows";
  const [optionState, setOptionState] = useState({
    option: "replace_dataset",
    datasetName: "",
  });
  const handleClose = () => {
    if (isLoading) return;
    onClose();
    setOptionState({
      option: "replace_dataset",
      datasetName: "",
    });
  };
  const theme = useTheme();

  return (
    <ClosableDialog
      PaperProps={{
        sx: {
          p: 2,
          maxWidth: "560px",
          minWidth: "560px",
        },
      }}
      open={open}
      onClose={handleClose}
    >
      <DialogTitle
        sx={{
          display: "flex",
          flexDirection: "row",
          justifyContent: "space-between",
          alignItems: "center",
          padding: 0,
          gap: 4,
        }}
      >
        <Typography
          variant="m3"
          color={"text.primary"}
          fontWeight={"fontWeightBold"}
        >
          Create Synthetic Dataset
        </Typography>
      </DialogTitle>
      <DialogContent
        sx={{
          padding: 0,
          mt: 2,
        }}
      >
        <RadioGroup
          value={optionState.option}
          onChange={(e) =>
            setOptionState((prev) => ({ ...prev, option: e.target.value }))
          }
          sx={{
            display: "flex",
            flexDirection: "column",
            gap: theme.spacing(3),
          }}
        >
          <FormControlLabel
            value="replace_dataset"
            sx={{ padding: 0, alignItems: "flex-start" }}
            control={
              <Radio
                sx={{
                  padding: 0,
                  paddingLeft: "10px",
                  paddingTop: "4px",
                }}
              />
            }
            label={
              <Stack sx={{ pl: "12px" }} direction="column" gap="2px">
                <Typography
                  variant="s1"
                  color="text.primary"
                  fontWeight="fontWeightMedium"
                >
                  Replace the current dataset
                </Typography>
                <Typography
                  variant="s2"
                  fontWeight="fontWeightRegular"
                  color="text.secondary"
                >
                  Deletes every row and column in this dataset, including
                  evaluation, run prompt and hand-made columns and any rows you
                  added, then generates new rows.
                </Typography>
              </Stack>
            }
          />

          <FormControlLabel
            value="new_dataset"
            sx={{ padding: 0, alignItems: "flex-start" }}
            control={
              <Radio
                sx={{
                  padding: 0,
                  paddingLeft: "10px",
                  paddingTop: "4px",
                }}
              />
            }
            label={
              <Stack sx={{ pl: "12px" }} direction="column" gap="2px">
                <Typography
                  variant="s1"
                  color="text.primary"
                  fontWeight="fontWeightMedium"
                >
                  Create as new dataset
                </Typography>
                <Typography
                  variant="s2"
                  fontWeight="fontWeightRegular"
                  color="text.secondary"
                >
                  We will generate this as a new dataset while the previous
                  synthetic dataset stays the same
                </Typography>
              </Stack>
            }
          />
          <ShowComponent condition={optionState.option === "new_dataset"}>
            <Box>
              <TextField
                fullWidth
                required
                label={"Dataset name"}
                size="small"
                value={optionState.datasetName}
                onChange={(e) =>
                  setOptionState((prev) => ({
                    ...prev,
                    datasetName: e.target.value,
                  }))
                }
              />
            </Box>
          </ShowComponent>
          <FormControlLabel
            value="add_to_existing_dataset"
            sx={{ padding: 0, alignItems: "flex-start" }}
            control={
              <Radio
                sx={{
                  padding: 0,
                  paddingLeft: "10px",
                  paddingTop: "4px",
                }}
              />
            }
            label={
              <Stack sx={{ pl: "12px" }} direction="column" gap="2px">
                <Typography
                  variant="s1"
                  color="text.primary"
                  fontWeight="fontWeightMedium"
                >
                  Add it to existing dataset
                </Typography>
                <Typography
                  variant="s2"
                  fontWeight="fontWeightRegular"
                  color="text.secondary"
                >
                  {`Generates ${rowsText} and adds them below the rows this dataset has. Existing rows and columns stay as they are.`}
                </Typography>
              </Stack>
            }
          />
        </RadioGroup>
        {/* <ShowComponent condition={optionState.option === "new_dataset"}>
          <Divider
            sx={{
              mt: 2,
            }}
          />
          <Box>
            <TextField
              fullWidth
              required
              label={"Dataset name"}
              size="small"
              value={optionState.datasetName}
              onChange={(e) =>
                setOptionState((prev) => ({
                  ...prev,
                  datasetName: e.target.value,
                }))
              }
              sx={{
                mt: "24px",
              }}
            />
          </Box>
        </ShowComponent> */}
      </DialogContent>
      <DialogActions
        sx={{
          p: 0,
          mt: 1.5,
        }}
      >
        <Stack direction={"row"} gap={1.5} justifyContent={"flex-end"}>
          {isLoading && onStop ? (
            <Button
              variant="outlined"
              color="error"
              onClick={onStop}
              size="small"
            >
              Cancel request
            </Button>
          ) : (
            <Button
              disabled={isLoading}
              variant="outlined"
              onClick={handleClose}
              size="small"
            >
              Cancel
            </Button>
          )}
          <LoadingButton
            disabled={
              isLoading ||
              !optionState.option ||
              (optionState.option === "new_dataset" &&
                !optionState.datasetName.trim())
            }
            onClick={() => {
              if (onAction) {
                onAction(optionState);
              }
            }}
            sx={{ minWidth: "90px" }}
            size="small"
            color="primary"
            variant="contained"
          >
            {optionState.option === "add_to_existing_dataset"
              ? "Add rows"
              : editMode && optionState.option === "replace_dataset"
                ? "Delete and replace"
                : "Create Dataset"}
          </LoadingButton>
        </Stack>
      </DialogActions>
    </ClosableDialog>
  );
}

CreateSyntheticDatasetOptionModal.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  onAction: PropTypes.func,
  isLoading: PropTypes.bool,
  editMode: PropTypes.bool,
  onStop: PropTypes.func,
  rowCount: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
};
