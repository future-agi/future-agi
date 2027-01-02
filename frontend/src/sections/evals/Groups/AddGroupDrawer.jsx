import React, { useContext, useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  IconButton,
  List,
  ListItemButton,
  ListItemIcon,
  ListItemText,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { QueryClientContext } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import Iconify from "src/components/iconify";
import SideDrawer from "src/components/side-drawer";
import { useDebounce } from "src/hooks/use-debounce";
import axios, { endpoints } from "src/utils/axios";
import { OWN_PAGE_EVAL_TYPES } from "src/sections/common/EvalTypes/typedEvalTypes";
import { postEvalsList } from "../hooks/useEvalsList";

const PAGE_SIZE = 50;

const extractError = (err) =>
  err?.response?.data?.result ??
  err?.response?.data?.error ??
  err?.result ??
  err?.error ??
  err?.message ??
  "Could not create evaluator group.";

/**
 * Reusable Add-a-Group drawer for creating a named evaluator group with
 * description and member selection from the Evaluations list or Groups page.
 */
const AddGroupDrawer = ({
  open = false,
  onClose,
  onCreated,
  initialMembers = [],
  navigateOnCreate = false,
}) => {
  const navigate = useNavigate();
  const queryClient = useContext(QueryClientContext);

  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [search, setSearch] = useState("");
  const [picked, setPicked] = useState(() =>
    Array.isArray(initialMembers) ? initialMembers : [],
  );
  const [templates, setTemplates] = useState([]);
  const [isLoading, setIsLoading] = useState(false);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState(null);
  const debouncedSearch = useDebounce(search.trim(), 200);

  useEffect(() => {
    if (open && Array.isArray(initialMembers) && initialMembers.length > 0) {
      setPicked(initialMembers);
    }
  }, [open, initialMembers]);

  useEffect(() => {
    if (!open) return;
    let active = true;
    setIsLoading(true);
    postEvalsList({
      page: 0,
      page_size: PAGE_SIZE,
      search: debouncedSearch,
      // The server refuses a decision tree or a remote scorer in a group.
      filters: { eval_type_not: OWN_PAGE_EVAL_TYPES },
      sort_by: "name",
      sort_order: "asc",
    })
      .then((res) => {
        if (active) setTemplates(res?.data?.result?.items ?? []);
      })
      .catch(() => {
        if (active) setTemplates([]);
      })
      .finally(() => {
        if (active) setIsLoading(false);
      });
    return () => {
      active = false;
    };
  }, [open, debouncedSearch]);

  const resetForm = () => {
    setName("");
    setDescription("");
    setSearch("");
    setPicked([]);
    setSubmitError(null);
  };

  const handleSubmit = async () => {
    if (!canSave || isSubmitting) return;
    setIsSubmitting(true);
    setSubmitError(null);
    try {
      const res = await axios.post(endpoints.develop.eval.groupEvals, {
        name: name.trim(),
        description: description.trim(),
        eval_template_ids: picked.map((item) => item.id),
      });
      const created = res?.data?.result || {
        name: name.trim(),
        description: description.trim(),
      };
      queryClient?.invalidateQueries?.({ queryKey: ["eval-groups"] });
      onCreated?.(created);
      resetForm();
      onClose?.();
      if (navigateOnCreate && created?.id) {
        navigate(`/dashboard/evaluations/groups/${created.id}`);
      }
    } catch (err) {
      setSubmitError(err);
    } finally {
      setIsSubmitting(false);
    }
  };

  const toggleMember = (template) => {
    setPicked((prev) =>
      prev.some((item) => item.id === template.id)
        ? prev.filter((item) => item.id !== template.id)
        : [...prev, template],
    );
  };

  const handleClose = () => {
    setSubmitError(null);
    onClose?.();
  };

  const canSave = name.trim().length > 0 && picked.length > 0;

  return (
    <SideDrawer
      size="sm"
      open={open}
      onClose={handleClose}
      PaperProps={{
        sx: {
          p: 2.5,
          display: "flex",
          flexDirection: "column",
          gap: 2,
        },
      }}
    >
      <Stack direction="row" alignItems="center" justifyContent="space-between">
        <Box>
          <Typography variant="h6" id="add-group-drawer-title">
            Add evaluator group
          </Typography>
          <Typography variant="caption" color="text.secondary">
            Bundle evaluators to reuse together across experiments and tasks.
          </Typography>
        </Box>
        <IconButton size="small" aria-label="Close add group drawer" onClick={handleClose}>
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      </Stack>

      <Stack spacing={2} sx={{ flex: 1, minHeight: 0, overflowY: "auto" }}>
        <TextField
          size="small"
          required
          fullWidth
          label="Group name"
          placeholder="e.g. Production Safety Suite"
          value={name}
          onChange={(e) => setName(e.target.value)}
          inputProps={{ "aria-label": "Group name" }}
        />

        <TextField
          size="small"
          fullWidth
          multiline
          minRows={2}
          label="Group description"
          placeholder="Describe when to run this evaluator group"
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          inputProps={{ "aria-label": "Group description" }}
        />

        <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
          <Typography variant="subtitle2">
            Members ({picked.length})
          </Typography>

          {picked.length > 0 && (
            <Stack direction="row" flexWrap="wrap" gap={0.5}>
              {picked.map((member) => (
                <Chip
                  key={member.id}
                  size="small"
                  label={member.name}
                  onDelete={() => toggleMember(member)}
                />
              ))}
            </Stack>
          )}

          <TextField
            size="small"
            fullWidth
            placeholder="Search evaluators..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            inputProps={{ "aria-label": "Search evaluators" }}
          />

          <Box
            sx={{
              maxHeight: 280,
              overflowY: "auto",
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
            }}
          >
            {isLoading ? (
              <Box sx={{ display: "flex", justifyContent: "center", p: 2.5 }}>
                <CircularProgress size={20} />
              </Box>
            ) : templates.length === 0 ? (
              <Typography variant="body2" color="text.secondary" sx={{ p: 2 }}>
                No evaluators found.
              </Typography>
            ) : (
              <List dense disablePadding>
                {templates.map((template) => {
                  const checked = picked.some((item) => item.id === template.id);
                  return (
                    <ListItemButton
                      key={template.id}
                      selected={checked}
                      onClick={() => toggleMember(template)}
                    >
                      <ListItemIcon sx={{ minWidth: 32 }}>
                        <Checkbox
                          edge="start"
                          size="small"
                          checked={checked}
                          tabIndex={-1}
                          disableRipple
                          inputProps={{ "aria-label": template.name }}
                        />
                      </ListItemIcon>
                      <ListItemText
                        primary={template.name}
                        secondary={template.description || null}
                        secondaryTypographyProps={{ noWrap: true }}
                      />
                    </ListItemButton>
                  );
                })}
              </List>
            )}
          </Box>
        </Box>

        {submitError && (
          <Alert severity="error">{extractError(submitError)}</Alert>
        )}
      </Stack>

      <Stack
        direction="row"
        justifyContent="flex-end"
        spacing={1}
        sx={{ pt: 1.5, borderTop: "1px solid", borderColor: "divider" }}
      >
        <Button variant="outlined" size="small" onClick={handleClose}>
          Cancel
        </Button>
        <Button
          variant="contained"
          size="small"
          disabled={!canSave || isSubmitting}
          onClick={handleSubmit}
        >
          {isSubmitting ? "Creating..." : "Create group"}
        </Button>
      </Stack>
    </SideDrawer>
  );
};

AddGroupDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  onCreated: PropTypes.func,
  initialMembers: PropTypes.array,
  navigateOnCreate: PropTypes.bool,
};

export default AddGroupDrawer;
