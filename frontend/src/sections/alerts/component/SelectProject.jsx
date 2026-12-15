import { ClosableDialog } from "src/components/custom-dialog";
import {
  Autocomplete,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  TextField,
  Typography,
  useMediaQuery,
  useTheme,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useCallback, useMemo, useRef, useState } from "react";
import SvgColor from "src/components/svg-color";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { useProjectList } from "src/sections/projects/LLMTracing/common";

const PROJECT_LIST_MAX_HEIGHT = "min(160px, 35dvh)";
const PROJECT_MENU_PADDING = 4;
const PROJECT_MENU_OFFSET = 4;
const PROJECT_MENU_SPACE = `calc(${PROJECT_LIST_MAX_HEIGHT} + ${2 * PROJECT_MENU_PADDING + PROJECT_MENU_OFFSET}px)`;

export default function SelectProject({
  open,
  value,
  onChange,
  onClose,
  onAction,
}) {
  const theme = useTheme();
  // A 560px card is wider than a phone; there the picker takes the whole
  // screen and keeps Cancel / Next in its footer.
  const isPhone = useMediaQuery(theme.breakpoints.down("sm"));
  const { data: projectList, isLoading: isLoadingProjects } = useProjectList();
  const [menuOpen, setMenuOpen] = useState(false);
  const paperRef = useRef(null);
  const menuContainer = useCallback(() => paperRef.current, []);

  const dismiss = () => {
    setMenuOpen(false);
    onClose();
    onChange(null);
  };
  const projectOptions = useMemo(
    () =>
      projectList?.map(({ id, name }) => ({
        label: name,
        value: id,
      })) || [],
    [projectList],
  );
  // Only a list that loaded and came back empty means there is nothing to
  // pick; while loading or after an error the picker stays.
  const noObserveProjects =
    !isLoadingProjects &&
    Array.isArray(projectList) &&
    projectList.length === 0;
  return (
    <ClosableDialog
      fullScreen={isPhone}
      PaperProps={{
        ref: paperRef,
        sx: {
          p: 2,
          maxWidth: "560px",
          minWidth: isPhone ? 0 : "560px",
        },
      }}
      open={open}
      onClose={dismiss}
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
          variant="m2"
          color={"text.primary"}
          fontWeight={"fontWeightMedium"}
        >
          Choose a project
        </Typography>
        <IconButton onClick={dismiss}>
          <SvgColor
            sx={{
              bgcolor: "text.primary",
            }}
            src="/assets/icons/ic_close.svg"
          />
        </IconButton>
      </DialogTitle>
      <DialogContent
        sx={{
          // Leave room for the input's focus halo inside DialogContent.
          padding: `${theme.spacing(2.5, 0.5, 0.5)} !important`,
        }}
      >
        {noObserveProjects ? (
          <Typography variant="s1" color={"text.secondary"}>
            Alerts watch an Observe project. There are no Observe projects yet:
            send your first trace to create one.
          </Typography>
        ) : (
          <Autocomplete
            // Reserve the entire floating surface after the field in the
            // centered card. The full-screen dialog already has that room.
            sx={isPhone ? undefined : { mb: PROJECT_MENU_SPACE }}
            fullWidth
            size="small"
            openOnFocus
            selectOnFocus
            open={open && menuOpen}
            onOpen={() => setMenuOpen(true)}
            onClose={() => setMenuOpen(false)}
            slotProps={{
              // Keep the floating surface inside the modal focus boundary,
              // without growing or clipping it to the scrollable content.
              popper: {
                container: menuContainer,
                placement: "bottom-start",
                modifiers: [
                  {
                    name: "offset",
                    options: { offset: [0, PROJECT_MENU_OFFSET] },
                  },
                ],
              },
              paper: { sx: { p: `${PROJECT_MENU_PADDING}px` } },
            }}
            value={
              projectOptions.find((option) => option.value === value) ?? null
            }
            onChange={(_, option) => onChange(option?.value ?? null)}
            options={projectOptions}
            getOptionKey={(option) => option.value}
            loading={isLoadingProjects}
            loadingText="Loading projects…"
            noOptionsText={
              projectOptions.length
                ? "No option found"
                : "Couldn't load projects. Refresh the page to try again."
            }
            ListboxProps={{
              tabIndex: -1,
              sx: {
                p: 0.5,
                maxHeight: PROJECT_LIST_MAX_HEIGHT,
                // Autocomplete scrolls the active option flush to the edge.
                // Keep the keyboard outline inside the row at either edge.
                "& .MuiAutocomplete-option.Mui-focusVisible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                  outlineOffset: "-2px",
                },
              },
            }}
            renderInput={(params) => (
              <TextField
                {...params}
                label="Project"
                placeholder="Select Option"
                InputLabelProps={{ ...params.InputLabelProps, shrink: true }}
                inputProps={{
                  ...params.inputProps,
                  "data-alert-field": "project",
                }}
              />
            )}
          />
        )}
      </DialogContent>
      <DialogActions
        sx={{
          p: 0,
          mt: 4,
        }}
      >
        <Button size="small" onClick={dismiss} variant="outlined">
          Cancel
        </Button>
        {noObserveProjects ? (
          <Button
            component={RouterLink}
            href={paths.dashboard.observe}
            color={"primary"}
            size="small"
            variant="contained"
            onClick={dismiss}
          >
            Set up Observe
          </Button>
        ) : (
          <Button
            disabled={!value || isLoadingProjects}
            color={"primary"}
            size="small"
            variant="contained"
            data-alert-project-action="next"
            onClick={() => {
              if (!value) return;
              setMenuOpen(false);
              onAction();
            }}
          >
            Next
          </Button>
        )}
      </DialogActions>
    </ClosableDialog>
  );
}

SelectProject.propTypes = {
  open: PropTypes.bool,
  onChange: PropTypes.func,
  value: PropTypes.string,
  onClose: PropTypes.func,
  onAction: PropTypes.func,
};
