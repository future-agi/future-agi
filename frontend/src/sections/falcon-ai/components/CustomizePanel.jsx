import React, {
  useEffect,
  useState,
  useCallback,
  useMemo,
  useRef,
} from "react";
import ButtonBase from "@mui/material/ButtonBase";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import Alert from "@mui/material/Alert";
import IconButton from "@mui/material/IconButton";
import TextField from "@mui/material/TextField";
import InputAdornment from "@mui/material/InputAdornment";
import ListItemButton from "@mui/material/ListItemButton";
import ListItemText from "@mui/material/ListItemText";
import ListItemIcon from "@mui/material/ListItemIcon";
import Divider from "@mui/material/Divider";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import CircularProgress from "@mui/material/CircularProgress";
import { alpha, useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { safeOAuthAuthorizationUrl } from "src/utils/oauth-redirect";
import { HOST_API } from "src/config-global";
import {
  listSkills,
  fetchConnectors,
  deleteConnector,
  updateConnectorTools,
  discoverConnectorTools,
} from "../hooks/useFalconAPI";
import useFalconStore from "../store/useFalconStore";
import { skillIcon } from "../helpers/skillIcon";
import ToolsSkeleton from "./ToolsSkeleton";
import ConnectorDetailError from "./ConnectorDetailError";
import GatewayServerDetail, { isGatewayServer } from "./GatewayServerDetail";
import { useConnectorToolPermissions } from "../hooks/useConnectorToolPermissions";
import { useOAuthPopup } from "../hooks/useOAuthPopup";
import OAuthSignInNotice from "./OAuthSignInNotice";
import OAuthSignInError from "./OAuthSignInError";
import {
  LAST_ENABLED_TOOL_HINT,
  isExplicitlyReadOnlyTool,
  isOnlyEnabledTool,
  resolveEnabledNames,
  toolActionErrorMessage,
} from "./connectorTools";

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------
const CONNECTOR_CATEGORIES = {
  Web: ["github", "gitlab", "jira", "confluence", "slack", "notion", "linear"],
  Desktop: ["vscode", "cursor", "terminal"],
  Data: ["postgres", "mysql", "bigquery", "snowflake", "redis"],
  Cloud: ["aws", "gcp", "azure", "vercel"],
  Custom: [],
};

function categorizeConnector(connector) {
  const name = (connector.name || connector.type || "").toLowerCase();
  for (const [category, keywords] of Object.entries(CONNECTOR_CATEGORIES)) {
    if (category === "Custom") continue;
    if (keywords.some((kw) => name.includes(kw))) return category;
  }
  return "Custom";
}

function getConnectorIcon(connector) {
  if (connector.icon) return connector.icon;
  const name = (connector.name || connector.type || "").toLowerCase();
  if (name.includes("github")) return "mdi:github";
  if (name.includes("gitlab")) return "mdi:gitlab";
  if (name.includes("jira")) return "mdi:jira";
  if (name.includes("slack")) return "mdi:slack";
  if (name.includes("notion")) return "simple-icons:notion";
  if (name.includes("postgres")) return "solar:database-linear";
  if (name.includes("mysql")) return "solar:database-linear";
  if (name.includes("redis")) return "solar:database-linear";
  if (name.includes("aws")) return "mdi:aws";
  if (name.includes("gcp")) return "mdi:google-cloud";
  if (name.includes("azure")) return "mdi:microsoft-azure";
  if (name.includes("vscode")) return "mdi:microsoft-visual-studio-code";
  return "solar:widget-linear";
}

// ---------------------------------------------------------------------------
// Sub-components
// ---------------------------------------------------------------------------

function Panel1NavItem({ icon, label, active, onClick }) {
  const theme = useTheme();
  return (
    <ListItemButton
      selected={active}
      onClick={onClick}
      sx={{
        borderRadius: "6px",
        mb: "2px",
        px: 1.5,
        py: 0,
        height: 28,
        minHeight: 0,
        color: active ? "text.primary" : "text.secondary",
        bgcolor: active ? theme.palette.action.selected : "transparent",
        "&:hover": {
          bgcolor: theme.palette.action.hover,
        },
        "&.Mui-selected": {
          bgcolor: theme.palette.action.selected,
        },
      }}
    >
      <ListItemIcon sx={{ minWidth: 24, color: "inherit" }}>
        <Iconify icon={icon} width={14} />
      </ListItemIcon>
      <ListItemText
        primary={label}
        primaryTypographyProps={{
          fontSize: 11,
          fontWeight: active ? 500 : 400,
        }}
      />
    </ListItemButton>
  );
}

Panel1NavItem.propTypes = {
  icon: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  active: PropTypes.bool,
  onClick: PropTypes.func,
};

// ---------------------------------------------------------------------------
// Panel 1: Navigation sidebar
// ---------------------------------------------------------------------------
function NavigationPanel({ selectedTab, onTabChange }) {
  return (
    <Box
      sx={{
        width: 224,
        minWidth: 224,
        flexShrink: 0,
        display: "flex",
        flexDirection: "column",
        borderRight: "1px solid",
        borderColor: "border.default",
        height: "100%",
      }}
    >
      {/* Header with back arrow */}
      <Box
        sx={{
          px: 1.5,
          pt: 2,
          pb: 1,
          display: "flex",
          alignItems: "center",
          gap: 0.5,
        }}
      >
        <IconButton
          size="small"
          onClick={() => useFalconStore.getState().setShowCustomize(false)}
          sx={{ color: "text.secondary" }}
        >
          <Iconify icon="solar:arrow-left-linear" width={18} />
        </IconButton>
        <Typography
          sx={{
            fontSize: 11,
            fontWeight: 600,
            color: "text.primary",
          }}
        >
          Customize
        </Typography>
      </Box>

      {/* Nav items */}
      <Box sx={{ px: 0.75, flex: 1 }}>
        <Panel1NavItem
          icon="solar:bolt-linear"
          label="Skills"
          active={selectedTab === "skills"}
          onClick={() => onTabChange("skills")}
        />
        <Panel1NavItem
          icon="solar:widget-linear"
          label="Connectors"
          active={selectedTab === "connectors"}
          onClick={() => onTabChange("connectors")}
        />
      </Box>

      {/* Bottom CTA */}
      <Box
        sx={{
          px: 1.5,
          pb: 2,
          pt: 1,
        }}
      >
        <Typography
          sx={{
            fontSize: 11,
            color: "text.disabled",
            lineHeight: 1.4,
          }}
        >
          Give Chat role-level expertise
        </Typography>
      </Box>
    </Box>
  );
}

NavigationPanel.propTypes = {
  selectedTab: PropTypes.string.isRequired,
  onTabChange: PropTypes.func.isRequired,
};

// ---------------------------------------------------------------------------
// Panel 2: Skills list
// ---------------------------------------------------------------------------
function SkillsListPanel({
  skills,
  selectedId,
  onSelect,
  onCreateClick,
  loading,
}) {
  const [search, setSearch] = useState("");

  const filtered = useMemo(() => {
    if (!search.trim()) return skills;
    const q = search.toLowerCase();
    return skills.filter(
      (s) =>
        s.name?.toLowerCase().includes(q) ||
        s.description?.toLowerCase().includes(q),
    );
  }, [skills, search]);

  return (
    <Box
      sx={{
        width: 224,
        minWidth: 224,
        flexShrink: 0,
        display: "flex",
        flexDirection: "column",
        borderRight: "1px solid",
        borderColor: "border.default",
        height: "100%",
      }}
    >
      {/* Header */}
      <Box
        sx={{
          px: 1.5,
          pt: 2,
          pb: 0.5,
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
        }}
      >
        <Typography
          sx={{ fontSize: 11, fontWeight: 600, color: "text.primary" }}
        >
          Skills
        </Typography>
        <Box sx={{ display: "flex", gap: 0.25 }}>
          <IconButton
            size="small"
            onClick={onCreateClick}
            title="Create skill"
            sx={{ color: "text.secondary" }}
          >
            <Iconify icon="solar:add-linear" width={18} />
          </IconButton>
        </Box>
      </Box>

      {/* Search */}
      <Box sx={{ px: 0.75, pb: 0.5 }}>
        <TextField
          size="small"
          fullWidth
          placeholder="Search skills..."
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <Iconify
                  icon="solar:magnifier-linear"
                  width={13}
                  sx={{ color: "text.disabled" }}
                />
              </InputAdornment>
            ),
          }}
          sx={{
            "& .MuiInputBase-root": {
              fontSize: 11,
              height: 28,
              borderRadius: "6px",
              bgcolor: "transparent",
            },
            "& .MuiOutlinedInput-notchedOutline": {
              borderColor: "divider",
            },
          }}
        />
      </Box>

      {/* List */}
      <Box sx={{ flex: "1 1 0", minHeight: 0, overflow: "auto", px: 0.75 }}>
        {loading && (
          <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
            <CircularProgress size={18} sx={{ color: "text.disabled" }} />
          </Box>
        )}

        {!loading && filtered.length === 0 && (
          <Typography
            sx={{
              fontSize: 11,
              color: "text.disabled",
              textAlign: "center",
              py: 3,
            }}
          >
            {search ? "No matching skills" : "No skills yet"}
          </Typography>
        )}

        {filtered.map((skill) => {
          const isActive = skill.id === selectedId;
          return (
            <ListItemButton
              key={skill.id}
              selected={isActive}
              onClick={() => onSelect(skill)}
              sx={{
                borderRadius: "6px",
                mb: "1px",
                px: 1,
                py: 0,
                height: 28,
                minHeight: 0,
                color: "text.primary",
                bgcolor: isActive ? "action.selected" : "transparent",
                "&:hover": {
                  bgcolor: isActive ? "action.selected" : "action.hover",
                },
                "&.Mui-selected": {
                  bgcolor: "action.selected",
                  "&:hover": { bgcolor: "action.selected" },
                },
              }}
            >
              <ListItemIcon sx={{ minWidth: 26, color: "inherit" }}>
                <Iconify
                  icon={skillIcon(skill.icon, "solar:star-linear")}
                  width={14}
                />
              </ListItemIcon>
              <ListItemText
                primary={
                  <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
                    <Typography variant="body2" noWrap>
                      {skill.name}
                    </Typography>
                    {(skill.is_builtin || skill.is_system) && (
                      <Typography
                        component="span"
                        variant="caption"
                        color="text.tertiary"
                      >
                        SYS
                      </Typography>
                    )}
                  </Box>
                }
              />
            </ListItemButton>
          );
        })}
      </Box>

      {/* Create skill footer */}
      <Box sx={{ px: 0.75, pb: 1 }}>
        <Divider sx={{ mb: 0.5 }} />
        <ListItemButton
          onClick={onCreateClick}
          sx={{
            borderRadius: "6px",
            px: 1,
            py: "6px",
            minHeight: 0,
          }}
        >
          <ListItemIcon sx={{ minWidth: 26, color: "primary.main" }}>
            <Iconify icon="solar:add-linear" width={14} />
          </ListItemIcon>
          <ListItemText
            primary="Create Skill"
            primaryTypographyProps={{
              fontSize: 11,
              fontWeight: 600,
              color: "primary.main",
            }}
          />
        </ListItemButton>
      </Box>
    </Box>
  );
}

SkillsListPanel.propTypes = {
  skills: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
      name: PropTypes.string,
      description: PropTypes.string,
      icon: PropTypes.string,
      isBuiltin: PropTypes.bool,
      is_builtin: PropTypes.bool,
      is_system: PropTypes.bool,
      isSystem: PropTypes.bool,
    }),
  ).isRequired,
  selectedId: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  onSelect: PropTypes.func.isRequired,
  onCreateClick: PropTypes.func.isRequired,
  loading: PropTypes.bool,
};

// ---------------------------------------------------------------------------
// Panel 2: Connectors list
// ---------------------------------------------------------------------------
function ConnectorsListPanel({
  connectors,
  selectedId,
  onSelect,
  onCreateClick,
  loading,
  loadState,
  onRetry,
}) {
  const [search, setSearch] = useState("");

  const grouped = useMemo(() => {
    let items = connectors;
    if (search.trim()) {
      const q = search.toLowerCase();
      items = connectors.filter(
        (c) =>
          c.name?.toLowerCase().includes(q) ||
          c.type?.toLowerCase().includes(q),
      );
    }
    const groups = {};
    for (const conn of items) {
      const cat = categorizeConnector(conn);
      if (!groups[cat]) groups[cat] = [];
      groups[cat].push(conn);
    }
    return groups;
  }, [connectors, search]);

  const categoryOrder = ["Web", "Desktop", "Data", "Cloud", "Custom"];

  return (
    <Box
      sx={{
        width: 224,
        minWidth: 224,
        flexShrink: 0,
        display: "flex",
        flexDirection: "column",
        borderRight: "1px solid",
        borderColor: "border.default",
        height: "100%",
      }}
    >
      {/* Header */}
      <Box
        sx={{
          px: 1.5,
          pt: 2,
          pb: 0.5,
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
        }}
      >
        <Typography
          sx={{ fontSize: 11, fontWeight: 600, color: "text.primary" }}
        >
          Connectors
        </Typography>
        <IconButton
          size="small"
          onClick={onCreateClick}
          title="Add connector"
          sx={{ color: "text.secondary" }}
        >
          <Iconify icon="solar:add-linear" width={18} />
        </IconButton>
      </Box>

      {/* Search */}
      <Box sx={{ px: 0.75, pb: 0.5 }}>
        <TextField
          size="small"
          fullWidth
          placeholder="Search connectors..."
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <Iconify
                  icon="solar:magnifier-linear"
                  width={13}
                  sx={{ color: "text.disabled" }}
                />
              </InputAdornment>
            ),
          }}
          sx={{
            "& .MuiInputBase-root": {
              fontSize: 11,
              height: 28,
              borderRadius: "6px",
              bgcolor: "transparent",
            },
            "& .MuiOutlinedInput-notchedOutline": {
              borderColor: "divider",
            },
          }}
        />
      </Box>

      {/* List */}
      <Box sx={{ flex: "1 1 0", minHeight: 0, overflow: "auto", px: 0.75 }}>
        {loading && (
          <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
            <CircularProgress size={18} sx={{ color: "text.disabled" }} />
          </Box>
        )}

        {!loading && loadState && (
          // A failed or partial load must not read as a complete list: the
          // empty block below would otherwise say no connectors exist.
          <Alert
            severity={loadState === "failed" ? "error" : "warning"}
            sx={{ mx: 0.5, my: 1, typography: "s3" }}
            action={
              onRetry ? (
                <Button color="inherit" size="small" onClick={onRetry}>
                  Retry
                </Button>
              ) : undefined
            }
          >
            {loadState === "failed"
              ? "Connectors could not be loaded."
              : "Some connectors could not be loaded, so this list may be incomplete."}
          </Alert>
        )}

        {!loading &&
          categoryOrder.map((cat) => {
            const items = grouped[cat];
            if (!items || items.length === 0) return null;
            return (
              <React.Fragment key={cat}>
                <Typography
                  sx={{
                    fontSize: 11,
                    fontWeight: 600,
                    color: "text.tertiary",
                    textTransform: "none",
                    letterSpacing: 0.5,
                    px: 0.5,
                    pt: 1.5,
                    pb: 0.25,
                  }}
                >
                  {cat}
                </Typography>
                {items.map((conn) => {
                  const isActive = conn.id === selectedId;
                  const isCustom = conn.is_custom || cat === "Custom";
                  return (
                    <ListItemButton
                      key={conn.id}
                      selected={isActive}
                      onClick={() => onSelect(conn)}
                      sx={{
                        borderRadius: "6px",
                        mb: "1px",
                        px: 1,
                        py: 0,
                        height: 28,
                        minHeight: 0,
                        color: "text.primary",
                        bgcolor: isActive ? "action.selected" : "transparent",
                        "&:hover": {
                          bgcolor: isActive
                            ? "action.selected"
                            : "action.hover",
                        },
                        "&.Mui-selected": {
                          bgcolor: "action.selected",
                          "&:hover": { bgcolor: "action.selected" },
                        },
                      }}
                    >
                      <ListItemIcon sx={{ minWidth: 26, color: "inherit" }}>
                        <Iconify icon={getConnectorIcon(conn)} width={14} />
                      </ListItemIcon>
                      <ListItemText
                        primary={
                          <Box
                            sx={{
                              display: "flex",
                              alignItems: "center",
                              gap: 0.75,
                            }}
                          >
                            <Typography
                              variant="body2"
                              sx={{
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                              }}
                            >
                              {conn.name}
                            </Typography>
                            {isCustom && (
                              <Typography
                                component="span"
                                variant="caption"
                                color="text.tertiary"
                              >
                                CUSTOM
                              </Typography>
                            )}
                          </Box>
                        }
                      />
                    </ListItemButton>
                  );
                })}
              </React.Fragment>
            );
          })}

        {!loading && !loadState && Object.keys(grouped).length === 0 && (
          <Box sx={{ textAlign: "center", py: 4, px: 2 }}>
            <Iconify
              icon="solar:widget-linear"
              width={29}
              sx={{ color: "text.disabled", mb: 1 }}
            />
            <Typography sx={{ fontSize: 11, color: "text.disabled", mb: 1.5 }}>
              {search ? "No matching connectors" : "No connectors added yet"}
            </Typography>
            {!search && (
              <Button size="small" variant="outlined" onClick={onCreateClick}>
                Add connector
              </Button>
            )}
          </Box>
        )}
      </Box>
    </Box>
  );
}

ConnectorsListPanel.propTypes = {
  connectors: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
      name: PropTypes.string,
      type: PropTypes.string,
      icon: PropTypes.string,
      is_custom: PropTypes.bool,
    }),
  ).isRequired,
  selectedId: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  onSelect: PropTypes.func.isRequired,
  onCreateClick: PropTypes.func.isRequired,
  loading: PropTypes.bool,
  loadState: PropTypes.oneOf([null, "failed", "partial"]),
  onRetry: PropTypes.func,
};

// ---------------------------------------------------------------------------
// Panel 3: Skill detail + inline editor
// ---------------------------------------------------------------------------
function SkillDetailPanel({
  skill,
  isEditing,
  onEdit,
  onDuplicate,
  onSaved,
  onCancelEdit,
}) {
  const theme = useTheme();
  const isSystem = skill?.is_builtin || skill?.is_system;

  // ── Inline editor state ──
  const [form, setForm] = useState({
    name: "",
    description: "",
    icon: "solar:star-linear",
    instructions: "",
    trigger_phrases: [],
    tool_names: [],
    example_trajectories: [],
  });
  const [phraseInput, setPhraseInput] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (isEditing && skill) {
      setForm({
        name: skill.name || "",
        description: skill.description || "",
        icon: skill.icon || "solar:star-linear",
        instructions: skill.instructions || "",
        trigger_phrases: skill.trigger_phrases || [],
        tool_names: Array.isArray(skill.tool_names) ? skill.tool_names : [],
        example_trajectories: Array.isArray(skill.example_trajectories)
          ? skill.example_trajectories
          : [],
      });
    } else if (isEditing && !skill) {
      setForm({
        name: "",
        description: "",
        icon: "solar:star-linear",
        instructions: "",
        trigger_phrases: [],
        tool_names: [],
        example_trajectories: [],
      });
    }
    setError(null);
    setPhraseInput("");
  }, [isEditing, skill]);

  const handleChange = (field) => (e) =>
    setForm((p) => ({ ...p, [field]: e.target.value }));

  const handleAddPhrase = (e) => {
    if (e.key === "Enter" && phraseInput.trim()) {
      e.preventDefault();
      const phrase = phraseInput.trim();
      if (!form.trigger_phrases.includes(phrase)) {
        setForm((p) => ({
          ...p,
          trigger_phrases: [...p.trigger_phrases, phrase],
        }));
      }
      setPhraseInput("");
    }
  };

  const handleSave = async () => {
    if (!form.name.trim()) {
      setError("Name is required");
      return;
    }
    if (!form.instructions.trim()) {
      setError("Instructions are required");
      return;
    }
    if (form.trigger_phrases.length === 0) {
      setError("At least one trigger phrase is required");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const { createSkill, updateSkill } = await import(
        "../hooks/useFalconAPI"
      );
      if (skill?.id && !skill.is_builtin && !skill.is_system) {
        const { example_trajectories: _omitTrajectories, ...updatePayload } =
          form;
        await updateSkill(skill.id, updatePayload);
      } else {
        await createSkill(form);
      }
      onSaved?.();
    } catch (err) {
      setError(
        err?.response?.data?.error ||
          err?.response?.data?.detail ||
          err?.message ||
          "Failed to save",
      );
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async () => {
    if (!skill?.id || isSystem) return;
    setSaving(true);
    try {
      const { deleteSkill } = await import("../hooks/useFalconAPI");
      await deleteSkill(skill.id);
      onSaved?.();
    } catch {
      /* silent */
    } finally {
      setSaving(false);
    }
  };

  // ── Empty state ──
  if (!skill && !isEditing) {
    return (
      <Box
        sx={{
          flex: 1,
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
          px: 4,
        }}
      >
        <Iconify
          icon="solar:bolt-linear"
          width={43}
          sx={{ color: "text.disabled", mb: 2 }}
        />
        <Typography sx={{ fontSize: 11, fontWeight: 600, mb: 0.5 }}>
          Create new skills
        </Typography>
        <Typography
          sx={{
            fontSize: 11,
            color: "text.secondary",
            textAlign: "center",
            maxWidth: 320,
          }}
        >
          Teach Chat your processes, team norms, and expertise. Skills guide how
          the agent responds.
        </Typography>
      </Box>
    );
  }

  // ── Inline editor ──
  if (isEditing) {
    return (
      <Box
        sx={{
          flex: 1,
          display: "flex",
          flexDirection: "column",
          overflow: "auto",
          p: 3,
        }}
      >
        <Typography sx={{ fontSize: 14, fontWeight: 600, mb: 2.5 }}>
          {skill?.id ? "Edit Skill" : "Create Skill"}
        </Typography>

        {error && (
          <Typography sx={{ fontSize: 11, color: "error.main", mb: 1.5 }}>
            {error}
          </Typography>
        )}

        <Typography
          sx={{
            fontSize: 11,
            fontWeight: 600,
            color: "text.secondary",
            mb: 0.5,
          }}
        >
          Name{" "}
          <Typography component="span" sx={{ color: "error.main" }}>
            *
          </Typography>
        </Typography>
        <TextField
          size="small"
          fullWidth
          placeholder="e.g. Build a Dataset"
          required
          value={form.name}
          onChange={handleChange("name")}
          error={!!error && !form.name.trim()}
          sx={{
            mb: 2,
            "& .MuiInputBase-root": { fontSize: 11, borderRadius: "8px" },
          }}
        />

        <Typography
          sx={{
            fontSize: 11,
            fontWeight: 600,
            color: "text.secondary",
            mb: 0.5,
          }}
        >
          Description
        </Typography>
        <TextField
          size="small"
          fullWidth
          placeholder="What does this skill do?"
          value={form.description}
          onChange={handleChange("description")}
          sx={{
            mb: 2,
            "& .MuiInputBase-root": { fontSize: 11, borderRadius: "8px" },
          }}
        />

        <Typography
          sx={{
            fontSize: 11,
            fontWeight: 600,
            color: "text.secondary",
            mb: 0.5,
          }}
        >
          Instructions{" "}
          <Typography component="span" sx={{ color: "error.main" }}>
            *
          </Typography>
        </Typography>
        <TextField
          size="small"
          fullWidth
          multiline
          minRows={6}
          maxRows={16}
          required
          placeholder="Write detailed instructions for how Chat should behave when this skill is active..."
          value={form.instructions}
          onChange={handleChange("instructions")}
          error={!!error && !form.instructions.trim()}
          sx={{
            mb: 2,
            "& .MuiInputBase-root": {
              fontSize: 11,
              borderRadius: "8px",
              fontFamily: "monospace",
            },
          }}
        />

        <Typography
          sx={{
            fontSize: 11,
            fontWeight: 600,
            color: "text.secondary",
            mb: 0.5,
          }}
        >
          Trigger phrases{" "}
          <Typography component="span" sx={{ color: "error.main" }}>
            *
          </Typography>{" "}
          <Typography
            component="span"
            sx={{ fontSize: 11, color: "text.disabled" }}
          >
            (press Enter to add)
          </Typography>
        </Typography>
        <TextField
          size="small"
          fullWidth
          placeholder="e.g. /build-dataset"
          error={!!error && form.trigger_phrases.length === 0}
          value={phraseInput}
          onChange={(e) => setPhraseInput(e.target.value)}
          onKeyDown={handleAddPhrase}
          sx={{
            mb: 1,
            "& .MuiInputBase-root": { fontSize: 11, borderRadius: "8px" },
          }}
        />
        {form.trigger_phrases.length > 0 && (
          <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5, mb: 2 }}>
            {form.trigger_phrases.map((p) => (
              <Chip
                key={p}
                label={p}
                size="small"
                onDelete={() =>
                  setForm((prev) => ({
                    ...prev,
                    trigger_phrases: prev.trigger_phrases.filter(
                      (x) => x !== p,
                    ),
                  }))
                }
              />
            ))}
          </Box>
        )}

        <Box sx={{ display: "flex", gap: 1, mt: 1 }}>
          <Button
            variant="contained"
            size="small"
            onClick={handleSave}
            disabled={saving}
          >
            {saving ? "Saving..." : "Save"}
          </Button>
          <Button variant="outlined" size="small" onClick={onCancelEdit}>
            Cancel
          </Button>
          {skill?.id && !isSystem && (
            <Button
              variant="text"
              size="small"
              color="error"
              onClick={handleDelete}
              disabled={saving}
              sx={{
                ml: "auto",
              }}
            >
              Delete
            </Button>
          )}
        </Box>
      </Box>
    );
  }

  // ── Read-only detail ──
  return (
    <Box
      sx={{
        flex: 1,
        display: "flex",
        flexDirection: "column",
        overflow: "auto",
        p: 3,
      }}
    >
      {/* Header */}
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          justifyContent: "space-between",
          mb: 2,
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 1.5 }}>
          <Box
            sx={{
              width: 40,
              height: 40,
              borderRadius: "8px",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              bgcolor: alpha(theme.palette.primary.main, 0.1),
              color: "primary.main",
            }}
          >
            <Iconify
              icon={skillIcon(skill.icon, "solar:star-linear")}
              width={18}
            />
          </Box>
          <Box>
            <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
              <Typography sx={{ fontSize: 14, fontWeight: 600 }}>
                {skill.name}
              </Typography>
              {isSystem && (
                <Chip
                  label="SYSTEM"
                  size="small"
                  variant="outlined"
                  sx={{
                    letterSpacing: 0.5,
                    borderColor: alpha(theme.palette.info.main, 0.4),
                    color: "info.main",
                  }}
                />
              )}
            </Box>
            {skill.description && (
              <Typography
                sx={{ fontSize: 11, color: "text.secondary", mt: 0.25 }}
              >
                {skill.description}
              </Typography>
            )}
          </Box>
        </Box>

        <Box sx={{ display: "flex", gap: 0.5 }}>
          {isSystem ? (
            <Button
              size="small"
              variant="outlined"
              startIcon={<Iconify icon="solar:copy-linear" width={13} />}
              onClick={() => onDuplicate(skill)}
            >
              Duplicate
            </Button>
          ) : (
            <IconButton
              size="small"
              onClick={() => onEdit(skill)}
              title="Edit"
              sx={{ color: "text.secondary" }}
            >
              <Iconify icon="solar:pen-linear" width={18} />
            </IconButton>
          )}
        </Box>
      </Box>

      {/* Metadata */}
      <Box sx={{ display: "flex", gap: 4, mb: 2 }}>
        <Box>
          <Typography
            sx={{
              fontSize: 11,
              fontWeight: 600,
              color: "text.disabled",
              mb: 0.25,
            }}
          >
            Added by
          </Typography>
          <Typography sx={{ fontSize: 11 }}>
            {skill.created_by_display || (isSystem ? "System" : "You")}
          </Typography>
        </Box>
      </Box>

      {/* Trigger phrases */}
      {skill.trigger_phrases?.length > 0 && (
        <Box sx={{ mb: 2 }}>
          <Typography
            sx={{
              fontSize: 11,
              fontWeight: 600,
              color: "text.disabled",
              mb: 0.5,
            }}
          >
            Trigger phrases
          </Typography>
          <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5 }}>
            {skill.trigger_phrases.map((phrase) => (
              <Chip
                key={phrase}
                label={phrase}
                size="small"
                variant="outlined"
              />
            ))}
          </Box>
        </Box>
      )}

      {/* Description */}
      {skill.description && (
        <Box sx={{ mb: 2 }}>
          <Typography
            sx={{
              fontSize: 11,
              fontWeight: 600,
              color: "text.disabled",
              mb: 0.5,
            }}
          >
            Description
          </Typography>
          <Typography
            sx={{ fontSize: 11, color: "text.secondary", lineHeight: 1.6 }}
          >
            {skill.description}
          </Typography>
        </Box>
      )}

      {/* Instructions */}
      <Box sx={{ mb: 2 }}>
        <Typography
          sx={{
            fontSize: 11,
            fontWeight: 600,
            color: "text.disabled",
            mb: 0.5,
          }}
        >
          Instructions
        </Typography>
        {skill.instructions ? (
          <Box
            sx={{
              p: 2,
              borderRadius: "8px",
              bgcolor: "background.neutral",
              border: (t) => `1px solid ${t.palette.divider}`,
            }}
          >
            <Typography
              component="pre"
              sx={{
                fontSize: 11,
                lineHeight: 1.7,
                color: "text.secondary",
                fontFamily: "monospace",
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
                m: 0,
              }}
            >
              {skill.instructions}
            </Typography>
          </Box>
        ) : (
          <Typography
            sx={{ fontSize: 11, color: "text.disabled", fontStyle: "italic" }}
          >
            No instructions defined yet.{" "}
            {!isSystem && "Click Edit to add instructions."}
          </Typography>
        )}
      </Box>

      {/* Spacer to push edit button to bottom */}
      <Box sx={{ flex: 1 }} />

      {/* Edit button at bottom for custom skills */}
      {!isSystem && (
        <Box sx={{ pt: 2, borderTop: (t) => `1px solid ${t.palette.divider}` }}>
          <Button
            fullWidth
            variant="outlined"
            startIcon={<Iconify icon="solar:pen-linear" width={14} />}
            onClick={() => onEdit(skill)}
          >
            Edit skill
          </Button>
        </Box>
      )}
    </Box>
  );
}

SkillDetailPanel.propTypes = {
  skill: PropTypes.shape({
    id: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
    name: PropTypes.string,
    description: PropTypes.string,
    icon: PropTypes.string,
    instructions: PropTypes.string,
    trigger_phrases: PropTypes.arrayOf(PropTypes.string),
    tool_names: PropTypes.arrayOf(PropTypes.string),
    example_trajectories: PropTypes.arrayOf(PropTypes.object),
    is_builtin: PropTypes.bool,
    is_system: PropTypes.bool,
    created_by_display: PropTypes.string,
  }),
  isEditing: PropTypes.bool,
  onEdit: PropTypes.func,
  onDuplicate: PropTypes.func,
  onSaved: PropTypes.func,
  onCancelEdit: PropTypes.func,
};

// ---------------------------------------------------------------------------
// Panel 3: Connector detail + inline editor
// ---------------------------------------------------------------------------
function ConnectorDetailPanel({
  connector,
  isEditing,
  onDisconnect,
  onReauth,
  onToolToggle,
  onToolsAllow,
  toolError,
  pendingNames,
  loading,
  detailError,
  onRetry,
  onSaved,
  onCancelEdit,
  onEdit,
  onSignIn,
  signInNotice,
  onContinueSignIn,
  signInError,
  onSignInError,
  onAuthenticated,
}) {
  const theme = useTheme();

  // ── Inline editor state ──
  const [form, setForm] = useState({
    name: "",
    server_url: "",
    api_key: "",
    oauth_client_id: "",
    oauth_client_secret: "",
  });
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);
  const storedClientId =
    connector?.oauth_client_id || connector?.oauthClientId || "";

  useEffect(() => {
    if (isEditing && connector?.id) {
      setForm({
        name: connector.name || "",
        server_url: connector.server_url || connector.serverUrl || "",
        api_key: "",
        oauth_client_id: storedClientId,
        oauth_client_secret: "",
      });
      setShowAdvanced(Boolean(storedClientId));
    } else if (isEditing) {
      setForm({
        name: "",
        server_url: "",
        api_key: "",
        oauth_client_id: "",
        oauth_client_secret: "",
      });
      setShowAdvanced(false);
    }
    setError(null);
  }, [isEditing, connector, storedClientId]);

  const handleChange = (field) => (e) =>
    setForm((p) => ({ ...p, [field]: e.target.value }));

  const handleSave = async () => {
    if (!form.name.trim() || !form.server_url.trim()) {
      setError("Name and Server URL are required");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      // The save imports the API module once, here, so no import of it is
      // pending when onSaved starts the saved connector's detail read.
      const { createConnector, updateConnector, authenticateConnector } =
        await import("../hooks/useFalconAPI");
      const payload = { name: form.name, server_url: form.server_url };
      // The connector API stores a token as a bearer credential; an empty
      // field sends none, so a saved credential is kept.
      const token = form.api_key.trim().replace(/^bearer\s+/i, "");
      if (token) {
        payload.auth_type = "bearer";
        payload.auth_header_name = "Authorization";
        payload.auth_header_value = token;
      }
      // An unchanged client ID is left out: after a new address the server
      // registers its own client. A secret always goes with its client ID.
      const clientId = form.oauth_client_id.trim();
      const clientSecret = form.oauth_client_secret.trim();
      if (clientSecret && !clientId) {
        setError("Enter the OAuth client ID for this secret.");
        return;
      }
      if (clientId && (clientId !== storedClientId || clientSecret)) {
        payload.oauth_client_id = clientId;
      }
      if (clientSecret) payload.oauth_client_secret = clientSecret;

      let result;
      if (connector?.id) {
        result = await updateConnector(connector.id, payload);
      } else {
        result = await createConnector(payload);
      }

      const connectorData = result?.result || result;
      // Hands the saved connector over so the detail view stays open on it;
      // the sign-in notice below has to land somewhere the user can see it.
      onSaved?.(connectorData);

      // After creating/updating, auto-trigger authentication
      if (connectorData?.id) {
        onSignInError?.(connectorData.id, null);
        try {
          const authResult = await authenticateConnector(connectorData.id);
          const authUrl =
            authResult?.authorization_url ||
            authResult?.auth_url ||
            authResult?.oauth_url;
          // Only an https authorization page is opened.
          const safeAuthUrl = safeOAuthAuthorizationUrl(authUrl);
          if (safeAuthUrl) {
            // A blocked popup surfaces as a notice with a Continue button on
            // the saved connector's detail view.
            onSignIn?.(connectorData.id, safeAuthUrl.href);
          } else if (authUrl) {
            // The editor has closed; say it on the saved connector instead.
            onSignInError?.(
              connectorData.id,
              "The connector's sign-in address is not allowed.",
            );
          } else {
            // Without OAuth, authenticate tests the connection and returns the
            // connector's updated record: verification, tools or the failure.
            const updated = authResult?.result || authResult;
            if (updated?.id === connectorData.id) onAuthenticated?.(updated);
          }
        } catch (authErr) {
          // The connector is saved; only its sign-in setup failed. Say so on
          // the saved connector's detail view, where Re-authenticate retries.
          onSignInError?.(
            connectorData.id,
            `Connector saved, but sign-in setup failed: ${toolActionErrorMessage(
              authErr,
              "Authentication failed.",
            )}`,
          );
        }
      }
    } catch (err) {
      setError(
        err?.response?.data?.error ||
          err?.response?.data?.detail ||
          err?.message ||
          "Failed to save",
      );
    } finally {
      setSaving(false);
    }
  };

  // ── Empty state ──
  if (!connector && !isEditing) {
    return (
      <Box
        sx={{
          flex: 1,
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
          px: 4,
        }}
      >
        <Iconify
          icon="solar:widget-linear"
          width={43}
          sx={{ color: "text.disabled", mb: 2 }}
        />
        <Typography sx={{ fontSize: 11, fontWeight: 600, mb: 0.5 }}>
          Connect your tools
        </Typography>
        <Typography
          sx={{
            fontSize: 11,
            color: "text.secondary",
            textAlign: "center",
            maxWidth: 320,
          }}
        >
          Add MCP connectors to give Chat access to external services like
          GitHub, Slack, databases, and more.
        </Typography>
      </Box>
    );
  }

  // ── Inline editor ──
  if (isEditing) {
    const isNew = !connector?.id;
    const inputSx = {
      mb: 2,
      "& .MuiInputBase-root": {
        fontSize: 11,
        borderRadius: "8px",
        height: 48,
        bgcolor: "background.neutral",
      },
      "& .MuiOutlinedInput-notchedOutline": {
        borderColor: "border.default",
      },
    };

    return (
      <Box
        sx={{
          flex: 1,
          display: "flex",
          flexDirection: "column",
          overflow: "auto",
          p: 4,
          maxWidth: 600,
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 1, mb: 0.5 }}>
          <Typography sx={{ fontSize: 18, fontWeight: 600 }}>
            {isNew ? "Add custom connector" : "Edit connector"}
          </Typography>
          {isNew && (
            <Chip
              label="BETA"
              size="small"
              variant="outlined"
              sx={{
                borderColor: alpha(theme.palette.info.main, 0.4),
                color: "info.main",
              }}
            />
          )}
        </Box>
        <Typography sx={{ fontSize: 11, color: "text.secondary", mb: 3 }}>
          Connect Chat to your data and tools.
        </Typography>

        {error && (
          <Box
            sx={{
              mb: 2,
              p: 1.5,
              borderRadius: "8px",
              bgcolor: alpha(theme.palette.error.main, 0.08),
            }}
          >
            <Typography sx={{ fontSize: 11, color: "error.main" }}>
              {error}
            </Typography>
          </Box>
        )}

        <TextField
          fullWidth
          placeholder="Name"
          value={form.name}
          onChange={handleChange("name")}
          sx={inputSx}
        />

        <TextField
          fullWidth
          placeholder="Remote MCP server URL"
          value={form.server_url}
          onChange={handleChange("server_url")}
          sx={inputSx}
        />

        {/* Advanced settings — collapsible */}
        <ButtonBase
          component="div"
          onClick={() => setShowAdvanced(!showAdvanced)}
          sx={{
            justifyContent: "flex-start",
            textAlign: "left",
            display: "flex",
            alignItems: "center",
            gap: 0.75,
            mb: 2,
            cursor: "pointer",
            userSelect: "none",
          }}
        >
          <Iconify
            icon={
              showAdvanced
                ? "solar:alt-arrow-up-linear"
                : "solar:alt-arrow-down-linear"
            }
            width={18}
            sx={{ color: "text.secondary" }}
          />
          <Typography sx={{ fontSize: 11, fontWeight: 600 }}>
            Advanced settings
          </Typography>
        </ButtonBase>

        {showAdvanced && (
          <>
            <TextField
              fullWidth
              placeholder="OAuth Client ID (optional)"
              value={form.oauth_client_id}
              onChange={handleChange("oauth_client_id")}
              autoComplete="off"
              sx={inputSx}
            />
            <TextField
              fullWidth
              placeholder="OAuth Client Secret (optional)"
              type="password"
              value={form.oauth_client_secret}
              onChange={handleChange("oauth_client_secret")}
              autoComplete="new-password"
              sx={inputSx}
            />
            <TextField
              fullWidth
              placeholder="API Key / Bearer Token (optional)"
              type="password"
              value={form.api_key}
              onChange={handleChange("api_key")}
              sx={inputSx}
            />
          </>
        )}

        {/* Trust warning */}
        <Typography
          sx={{ fontSize: 11, color: "text.disabled", lineHeight: 1.6, mb: 3 }}
        >
          Only use connectors from developers you trust. Future AGI does not
          control which tools developers make available and cannot verify that
          they will work as intended or that they won&apos;t change.
        </Typography>

        {/* Buttons */}
        <Box sx={{ display: "flex", justifyContent: "flex-end", gap: 1.5 }}>
          <Button
            variant="outlined"
            onClick={onCancelEdit}
            sx={{
              minWidth: 100,
            }}
          >
            Cancel
          </Button>
          <Button
            variant="contained"
            onClick={handleSave}
            disabled={saving}
            sx={{
              minWidth: 100,
            }}
          >
            {saving ? "Adding..." : isNew ? "Add" : "Save"}
          </Button>
        </Box>
      </Box>
    );
  }

  if (isGatewayServer(connector)) {
    return <GatewayServerDetail connector={connector} />;
  }

  const tools = connector.tools || connector.discovered_tools || [];
  const enabledNames = connector.enabled_tool_names || [];
  const isVerified = connector.is_verified ?? false;
  const isActive = connector.is_active ?? true;
  const lastError = connector.last_error || "";
  const authType = connector.auth_type || "none";

  // Split tools using MCP annotations: only explicitly read-only tools without
  // a destructive hint belong in the read-only group.
  const readOnlyTools = tools.filter((t) => isExplicitlyReadOnlyTool(t));
  const interactiveTools = tools.filter((t) => !isExplicitlyReadOnlyTool(t));

  const isToolEnabled = (tool) => {
    if (enabledNames.length === 0 && tool.enabled !== false) return true;
    return enabledNames.includes(tool.name) || tool.enabled === true;
  };

  return (
    <Box
      sx={{
        flex: 1,
        display: "flex",
        flexDirection: "column",
        overflow: "auto",
        p: 3,
      }}
    >
      {/* Header */}
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          justifyContent: "space-between",
          mb: 2,
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 1.5 }}>
          <Box
            sx={{
              width: 40,
              height: 40,
              borderRadius: "8px",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              bgcolor: alpha(theme.palette.primary.main, 0.1),
              color: "primary.main",
            }}
          >
            <Iconify icon={getConnectorIcon(connector)} width={18} />
          </Box>
          <Box>
            <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
              <Typography sx={{ fontSize: 14, fontWeight: 600 }}>
                {connector.name}
              </Typography>
              <Chip
                label={
                  isActive ? (isVerified ? "Connected" : "Pending") : "Inactive"
                }
                size="small"
                variant="outlined"
                color={
                  isActive && isVerified
                    ? "success"
                    : isActive
                      ? "warning"
                      : "default"
                }
              />
            </Box>
            {connector.description && (
              <Typography
                sx={{ fontSize: 11, color: "text.secondary", mt: 0.25 }}
              >
                {connector.description}
              </Typography>
            )}
          </Box>
        </Box>
      </Box>

      {/* Server info */}
      <Box
        sx={{
          mb: 2,
          p: 1.5,
          borderRadius: "8px",
          bgcolor: "background.neutral",
        }}
      >
        <Typography sx={{ fontSize: 11, color: "text.disabled", mb: 0.25 }}>
          Server URL
        </Typography>
        <Typography
          sx={{
            fontSize: 11,
            fontFamily: "monospace",
            color: "text.secondary",
          }}
        >
          {connector.server_url || connector.serverUrl}
        </Typography>
        {authType !== "none" && (
          <Box sx={{ mt: 0.75 }}>
            <Typography sx={{ fontSize: 11, color: "text.disabled", mb: 0.25 }}>
              Authentication
            </Typography>
            <Typography sx={{ fontSize: 11, color: "text.secondary" }}>
              {authType === "api_key"
                ? "API Key"
                : authType === "bearer"
                  ? "Bearer Token"
                  : authType}
            </Typography>
          </Box>
        )}
      </Box>

      {/* Error banner */}
      {connector.discovery_warning && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          {connector.discovery_warning}
        </Alert>
      )}
      {lastError && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {lastError}
        </Alert>
      )}

      <OAuthSignInError error={signInError} storedError={lastError} />

      {signInNotice && signInNotice.connectorId === connector.id && (
        <OAuthSignInNotice
          notice={signInNotice}
          onContinue={onContinueSignIn}
          onSignInAgain={() => onReauth?.(connector.id)}
        />
      )}

      {/* Action buttons */}
      <Box sx={{ display: "flex", gap: 1, mb: 3 }}>
        <Button
          size="small"
          variant="outlined"
          startIcon={<Iconify icon="solar:pen-linear" width={13} />}
          onClick={() => onEdit(connector)}
        >
          Edit
        </Button>
        <Button
          size="small"
          variant="outlined"
          startIcon={<Iconify icon="solar:refresh-linear" width={13} />}
          onClick={() => onReauth?.(connector.id)}
        >
          Re-authenticate
        </Button>
        <Button
          size="small"
          variant="outlined"
          color="error"
          startIcon={<Iconify icon="solar:link-broken-linear" width={13} />}
          onClick={() => onDisconnect(connector.id)}
        >
          Disconnect
        </Button>
      </Box>

      {/* Tool permissions */}
      {tools.length > 0 && (
        <Box>
          <Typography sx={{ fontSize: 11, fontWeight: 600, mb: 1.5 }}>
            Tool permissions
          </Typography>
          <Typography sx={{ fontSize: 11, color: "text.secondary", mb: 2 }}>
            Choose when Chat is allowed to use these tools.
          </Typography>

          {toolError && (
            <Typography
              role="alert"
              typography="s2"
              sx={{ color: "error.main", mb: 2 }}
            >
              {toolError}
            </Typography>
          )}

          {/* Interactive tools */}
          {interactiveTools.length > 0 && (
            <Box sx={{ mb: 2 }}>
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  mb: 0.75,
                }}
              >
                <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
                  <Iconify
                    icon="solar:cursor-linear"
                    width={13}
                    sx={{ color: "text.disabled" }}
                  />
                  <Typography
                    sx={{
                      fontSize: 11,
                      fontWeight: 600,
                      color: "text.secondary",
                    }}
                  >
                    Interactive tools
                  </Typography>
                  <Chip
                    label={interactiveTools.length}
                    size="small"
                    variant="outlined"
                  />
                </Box>
                <Chip
                  label="Always allow"
                  size="small"
                  variant="outlined"
                  sx={{
                    cursor: "pointer",
                  }}
                  onClick={() =>
                    onToolsAllow(
                      connector.id,
                      interactiveTools.map((t) => t.name),
                    )
                  }
                />
              </Box>
              <Box
                sx={{
                  borderRadius: "8px",
                  border: (t) => `1px solid ${t.palette.divider}`,
                  overflow: "hidden",
                }}
              >
                {interactiveTools.map((tool, idx) => (
                  <ToolRow
                    key={tool.name || idx}
                    tool={tool}
                    enabled={isToolEnabled(tool)}
                    onlyEnabled={isOnlyEnabledTool(connector, tool.name)}
                    pending={pendingNames.includes(tool.name)}
                    onToggle={() => onToolToggle(connector.id, tool.name)}
                    isLast={idx === interactiveTools.length - 1}
                  />
                ))}
              </Box>
            </Box>
          )}

          {/* Read-only tools */}
          {readOnlyTools.length > 0 && (
            <Box>
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  mb: 0.75,
                }}
              >
                <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
                  <Iconify
                    icon="solar:eye-linear"
                    width={13}
                    sx={{ color: "text.disabled" }}
                  />
                  <Typography
                    sx={{
                      fontSize: 11,
                      fontWeight: 600,
                      color: "text.secondary",
                    }}
                  >
                    Read-only tools
                  </Typography>
                  <Chip
                    label={readOnlyTools.length}
                    size="small"
                    variant="outlined"
                  />
                </Box>
                <Chip
                  label="Always allow"
                  size="small"
                  variant="outlined"
                  sx={{
                    cursor: "pointer",
                  }}
                  onClick={() =>
                    onToolsAllow(
                      connector.id,
                      readOnlyTools.map((t) => t.name),
                    )
                  }
                />
              </Box>
              <Box
                sx={{
                  borderRadius: "8px",
                  border: (t) => `1px solid ${t.palette.divider}`,
                  overflow: "hidden",
                }}
              >
                {readOnlyTools.map((tool, idx) => (
                  <ToolRow
                    key={tool.name || idx}
                    tool={tool}
                    enabled={isToolEnabled(tool)}
                    onlyEnabled={isOnlyEnabledTool(connector, tool.name)}
                    pending={pendingNames.includes(tool.name)}
                    onToggle={() => onToolToggle(connector.id, tool.name)}
                    isLast={idx === readOnlyTools.length - 1}
                  />
                ))}
              </Box>
            </Box>
          )}
        </Box>
      )}

      {/* The list row carries no tools, so without this the pane would answer
          "nothing discovered" for every connector until its detail lands. */}
      {loading && <ToolsSkeleton />}

      {!loading && detailError && (
        <ConnectorDetailError message={detailError} onRetry={onRetry} />
      )}

      {!loading && !detailError && tools.length === 0 && (
        <Box sx={{ textAlign: "center", py: 3 }}>
          <Iconify
            icon="solar:toolbox-linear"
            width={25}
            sx={{ color: "text.disabled", mb: 1 }}
          />
          <Typography sx={{ fontSize: 11, color: "text.disabled" }}>
            No tools discovered yet. Tools will appear after the connector
            successfully connects.
          </Typography>
        </Box>
      )}
    </Box>
  );
}

const connectorToolShape = PropTypes.shape({
  name: PropTypes.string,
  id: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  description: PropTypes.string,
  enabled: PropTypes.bool,
});

ConnectorDetailPanel.propTypes = {
  connector: PropTypes.shape({
    id: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
    name: PropTypes.string,
    description: PropTypes.string,
    icon: PropTypes.string,
    type: PropTypes.string,
    server_url: PropTypes.string,
    serverUrl: PropTypes.string,
    tools: PropTypes.arrayOf(connectorToolShape),
    discovered_tools: PropTypes.arrayOf(connectorToolShape),
    enabled_tool_names: PropTypes.arrayOf(PropTypes.string),
    is_verified: PropTypes.bool,
    is_active: PropTypes.bool,
    is_custom: PropTypes.bool,
    last_error: PropTypes.string,
    discovery_warning: PropTypes.string,
    auth_type: PropTypes.string,
    oauth_client_id: PropTypes.string,
    oauthClientId: PropTypes.string,
  }),
  isEditing: PropTypes.bool,
  onDisconnect: PropTypes.func,
  onReauth: PropTypes.func,
  onToolToggle: PropTypes.func,
  onToolsAllow: PropTypes.func,
  toolError: PropTypes.string,
  pendingNames: PropTypes.arrayOf(PropTypes.string),
  loading: PropTypes.bool,
  detailError: PropTypes.string,
  onRetry: PropTypes.func,
  onSaved: PropTypes.func,
  onCancelEdit: PropTypes.func,
  onEdit: PropTypes.func,
  onSignIn: PropTypes.func,
  signInNotice: PropTypes.shape({
    connectorId: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
    reason: PropTypes.string,
  }),
  onContinueSignIn: PropTypes.func,
  signInError: PropTypes.shape({
    message: PropTypes.string,
    serverMessage: PropTypes.string,
  }),
  onSignInError: PropTypes.func,
  onAuthenticated: PropTypes.func,
};

// Tool row component for clean per-item rendering
function ToolRow({ tool, enabled, onlyEnabled, pending, onToggle, isLast }) {
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        px: 2,
        py: 1,
        borderBottom: isLast ? "none" : "1px solid",
        borderColor: "border.subtle",
        "&:hover": {
          bgcolor: "action.hover",
        },
      }}
    >
      <Box sx={{ flex: 1, mr: 1 }}>
        <Typography sx={{ fontSize: 11, fontWeight: 500 }}>
          {tool.name || tool.id}
        </Typography>
        {tool.description && (
          <Typography
            noWrap
            sx={{
              fontSize: 11,
              color: "text.secondary",
              mt: 0.15,
              maxWidth: 400,
            }}
          >
            {tool.description}
          </Typography>
        )}
      </Box>
      <Box sx={{ display: "flex", alignItems: "center", gap: 0.25 }}>
        {/* The guard refuses this click; say so before it, not after. */}
        <CustomTooltip
          show={onlyEnabled}
          arrow
          size="small"
          placement="left"
          title={LAST_ENABLED_TOOL_HINT}
        >
          <IconButton
            size="small"
            onClick={onToggle}
            // The accessible name stays put; the native title is suppressed
            // under the tooltip so the two don't stack on hover.
            aria-label={enabled ? "Allowed" : "Denied"}
            title={onlyEnabled ? undefined : enabled ? "Allowed" : "Denied"}
            sx={{
              width: 26,
              color: enabled ? "success.main" : "text.disabled",
            }}
          >
            {pending ? (
              <CircularProgress size={16} role="status" aria-label="Saving" />
            ) : (
              <Iconify
                icon={
                  enabled
                    ? "solar:check-circle-bold"
                    : "solar:close-circle-linear"
                }
                width={18}
              />
            )}
          </IconButton>
        </CustomTooltip>
      </Box>
    </Box>
  );
}

ToolRow.propTypes = {
  tool: PropTypes.shape({
    name: PropTypes.string,
    id: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
    description: PropTypes.string,
    enabled: PropTypes.bool,
  }).isRequired,
  enabled: PropTypes.bool,
  onlyEnabled: PropTypes.bool,
  pending: PropTypes.bool,
  onToggle: PropTypes.func.isRequired,
  isLast: PropTypes.bool,
};

// ---------------------------------------------------------------------------
// Main component
// ---------------------------------------------------------------------------
export default function CustomizePanel() {
  const [selectedTab, setSelectedTab] = useState("skills");
  const [skills, setSkills] = useState([]);
  const [connectors, setConnectors] = useState([]);
  const [selectedItem, setSelectedItem] = useState(null);
  const [connectorDetailLoading, setConnectorDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState(null);
  const applyToolNames = useCallback(
    (connectorId, names) => {
      setSelectedItem((prev) =>
        prev?.id === connectorId
          ? { ...prev, enabled_tool_names: names }
          : prev,
      );
      // tool_count is the only tool-derived field the list carries.
      setConnectors((prev) =>
        prev.map((c) =>
          c.id === connectorId ? { ...c, tool_count: names.length } : c,
        ),
      );
    },
    [setSelectedItem, setConnectors],
  );

  const {
    toolError,
    setToolError,
    pendingNames,
    handleToolToggle,
    handleToolsAllow,
  } = useConnectorToolPermissions({
    connector: selectedItem,
    onApply: applyToolNames,
  });
  const [loadingSkills, setLoadingSkills] = useState(false);
  const [loadingConnectors, setLoadingConnectors] = useState(false);
  // null when the last list read was complete; "partial" when a source
  // failed but rows came back; "failed" when the read failed outright.
  const [connectorsLoadState, setConnectorsLoadState] = useState(null);
  const [isEditingSkill, setIsEditingSkill] = useState(false);
  const [isEditingConnector, setIsEditingConnector] = useState(false);
  // Sign-in failures worth showing on a connector, keyed by connector id: a
  // setup failure while saving, or an error callback from its popup. Kept here
  // (not in the selection) so they follow the connector that caused them, and
  // survive a reload whose record carries no last_error. Each is { message,
  // serverMessage }: the app's own sentence and, for a callback, the text its
  // page reported, which is shown apart from that sentence under its own label.
  const [signInErrors, setSignInErrors] = useState({});
  const setSignInError = useCallback((connectorId, message, serverMessage) => {
    setSignInErrors((prev) => {
      if (message) {
        return { ...prev, [connectorId]: { message, serverMessage } };
      }
      if (!(connectorId in prev)) return prev;
      const next = { ...prev };
      delete next[connectorId];
      return next;
    });
  }, []);

  // Monotonic ticket for the detail fetch kicked off by handleSelectItem.
  // Bumped whenever the selection is cleared/changed out from under it, so a
  // response that lands after a newer selection can't overwrite it.
  const detailRequestRef = useRef(0);

  // Abandon any in-flight detail fetch. Its response is ignored once the
  // ticket moves, which means its `finally` no longer clears the loading flag
  // either — so clear it here, or the pane keeps a skeleton up forever.
  const abandonDetailRequest = useCallback(() => {
    detailRequestRef.current += 1;
    setConnectorDetailLoading(false);
  }, []);

  // ---- Load data ----
  const loadSkills = useCallback(async () => {
    setLoadingSkills(true);
    try {
      const data = await listSkills();
      const results = data.results || data || [];
      const skillList = Array.isArray(results) ? results : [];
      setSkills(skillList);
      // Also update the global store so SlashCommandPicker sees new skills
      useFalconStore.getState().setSkills(skillList);
    } catch {
      // silent
    } finally {
      setLoadingSkills(false);
    }
  }, []);

  const loadConnectors = useCallback(async () => {
    setLoadingConnectors(true);
    try {
      const data = await fetchConnectors();
      const results = data.results || data || [];
      setConnectors(Array.isArray(results) ? results : []);
      setConnectorsLoadState(data?.partial === true ? "partial" : null);
    } catch {
      setConnectorsLoadState("failed");
    } finally {
      setLoadingConnectors(false);
    }
  }, []);

  useEffect(() => {
    loadSkills();
    loadConnectors();
  }, [loadSkills, loadConnectors]);

  // ---- Handlers ----
  const handleTabChange = useCallback(
    (tab) => {
      abandonDetailRequest();
      setSelectedTab(tab);
      setSelectedItem(null);
    },
    [abandonDetailRequest],
  );

  const handleSelectItem = useCallback(
    async (item) => {
      setSelectedItem(item); // show immediately with list data
      setIsEditingSkill(false);
      setIsEditingConnector(false);
      setToolError(null); // stale error from the previously selected connector
      setDetailError(null);

      // A gateway server has no record in the connector API: its row is all
      // there is to show here.
      if (!item?.id || isGatewayServer(item)) {
        abandonDetailRequest();
        return;
      }

      // Each call gets its own ticket; a response is only applied if it's
      // still the most recent one requested. Without this, selecting B while
      // A's detail fetch is still in flight lets A's late response clobber
      // B's once it resolves out of order.
      const ticket = ++detailRequestRef.current;
      const isStale = () => ticket !== detailRequestRef.current;

      // Both tabs list from an endpoint whose serializer is a summary: skills
      // arrive without instructions, connectors without discovered_tools or
      // enabled_tool_names. Either pane needs the detail record before it can
      // render what it is for.
      setConnectorDetailLoading(selectedTab === "connectors");
      try {
        const api = await import("../hooks/useFalconAPI");
        if (selectedTab === "skills") {
          const resp = await api.getSkill(item.id);
          if (isStale()) return;
          setSelectedItem(resp.result || resp);
        } else if (selectedTab === "connectors") {
          const detail = await api.getConnector(item.id);
          if (isStale()) return;
          setSelectedItem(detail);
        }
      } catch (error) {
        if (isStale()) return;
        setDetailError(
          toolActionErrorMessage(error, "Couldn't load this connector."),
        );
      } finally {
        if (!isStale()) setConnectorDetailLoading(false);
      }
    },
    [selectedTab, abandonDetailRequest],
  );

  // The callback handler runs later than the render that created it; it reads
  // the live selection from here.
  const selectedIdRef = useRef(null);
  useEffect(() => {
    selectedIdRef.current = selectedItem?.id ?? null;
  }, [selectedItem?.id]);

  // Likewise for the editor: while it is open, a late reload must not replace
  // the record under it, since the form resets whenever that record changes.
  const isEditingConnectorRef = useRef(false);
  useEffect(() => {
    isEditingConnectorRef.current = isEditingConnector;
  }, [isEditingConnector]);

  // Shows a freshly read connector record when it is the one on screen and no
  // editor is open on it.
  const showConnectorRecord = useCallback((detail) => {
    if (!detail?.id || isEditingConnectorRef.current) return;
    setSelectedItem((prev) => (prev?.id === detail.id ? detail : prev));
  }, []);

  // The popup's callback page reports back for the connector the popup was
  // opened for, which need not be the one selected now. The hook only passes
  // messages that came from the popup it opened.
  const handleOAuthCallback = useCallback(
    async ({ connectorId, status, message }) => {
      if (connectorId == null) return;

      if (status === "success") {
        setSignInError(connectorId, null);
        // Refresh the connectors list first
        await loadConnectors();
        try {
          // Backend already discovers tools during OAuth callback, but call
          // discover again to ensure we have the latest tools and to handle
          // any race conditions where the callback hasn't finished yet.
          await discoverConnectorTools(connectorId);
        } catch {
          // Tool discovery may have already been done by the backend callback;
          // if this fails, the connector data from loadConnectors is still valid.
        }
        // Re-selecting closes the editor, so leave a moved selection and an
        // open editor alone, before the list read and again after it.
        const stillShown = () =>
          selectedIdRef.current === connectorId &&
          !isEditingConnectorRef.current;
        if (!stillShown()) return;

        // Re-select through handleSelectItem rather than assigning the row:
        // the list serializer carries neither discovered_tools nor
        // enabled_tool_names, so assigning it would blank the tools the user
        // just authorised. handleSelectItem fetches the detail record and
        // takes a ticket, so a slow response can't land on a newer selection.
        try {
          const data = await fetchConnectors();
          if (!stillShown()) return;
          const results = data.results || data || [];
          const updated = results.find((c) => c.id === connectorId);
          if (updated) await handleSelectItem(updated);
        } catch {
          // silent — loadConnectors already refreshed the list
        }
        return;
      }

      if (status !== "error") return;
      // The app's own sentence, with the callback's text kept apart from it:
      // that text can be the sign-in server's own words. The hook passes it
      // only for an attempt that is still pending.
      setSignInError(
        connectorId,
        "Sign-in did not complete.",
        typeof message === "string" && message.trim() ? message : undefined,
      );
      // No tool discovery: nothing was authorised.
      loadConnectors();
      try {
        const { getConnector } = await import("../hooks/useFalconAPI");
        showConnectorRecord(await getConnector(connectorId));
      } catch {
        // The message above stays; the list reload already ran.
      }
    },
    [loadConnectors, handleSelectItem, setSignInError, showConnectorRecord],
  );

  // Asked by the popup hook when the popup reads as closed with no callback:
  // the callback page may have signed the connector in without reaching us.
  // When it did not, the record read here is shown, as it may carry the
  // reason (a failed token exchange is stored as last_error); a success
  // reloads through the callback path instead.
  const isConnectorSignedIn = useCallback(
    async (connectorId) => {
      const { getConnector } = await import("../hooks/useFalconAPI");
      const detail = await getConnector(connectorId);
      if (detail?.is_verified && !detail?.last_error) return true;
      loadConnectors();
      showConnectorRecord(detail);
      return false;
    },
    [loadConnectors, showConnectorRecord],
  );

  const {
    notice: signInNotice,
    startSignIn,
    continueSignIn,
    cancelPendingSignIn,
  } = useOAuthPopup({
    onCallback: handleOAuthCallback,
    isSignedIn: isConnectorSignedIn,
  });

  const handleCreateSkill = useCallback(() => {
    abandonDetailRequest();
    setSelectedItem(null);
    setIsEditingSkill(true);
  }, [abandonDetailRequest]);

  const handleEditSkill = useCallback(
    (skill) => {
      abandonDetailRequest();
      setSelectedItem(skill);
      setIsEditingSkill(true);
    },
    [abandonDetailRequest],
  );

  const handleDuplicateSkill = useCallback(
    (skill) => {
      abandonDetailRequest();
      // Pre-fill form with skill data but clear id so it creates a new one
      setSelectedItem({
        ...skill,
        id: null,
        name: `${skill.name} (copy)`,
        is_system: false,
        is_builtin: false,
      });
      setIsEditingSkill(true);
    },
    [abandonDetailRequest],
  );

  const handleSkillSaved = useCallback(() => {
    abandonDetailRequest();
    loadSkills();
    setSelectedItem(null);
    setIsEditingSkill(false);
  }, [loadSkills, abandonDetailRequest]);

  const handleCreateConnector = useCallback(() => {
    abandonDetailRequest();
    setSelectedItem(null);
    setIsEditingConnector(true);
  }, [abandonDetailRequest]);

  const handleEditConnector = useCallback(
    (conn) => {
      abandonDetailRequest();
      setSelectedItem(conn);
      setIsEditingConnector(true);
    },
    [abandonDetailRequest],
  );

  // The detail read the latest save started, and for which connector.
  const savedDetailRequestRef = useRef(null);

  const handleConnectorSaved = useCallback(
    (saved) => {
      loadConnectors();
      if (saved?.id) {
        // Land on the saved connector, not an empty pane: sign-in starts right
        // after this and its blocked-popup notice is shown on that connector.
        handleSelectItem(saved);
        savedDetailRequestRef.current = {
          id: saved.id,
          ticket: detailRequestRef.current,
        };
        return;
      }
      abandonDetailRequest();
      setSelectedItem(null);
      setIsEditingConnector(false);
    },
    [loadConnectors, abandonDetailRequest, handleSelectItem],
  );

  // Authentication right after a save returns a non-OAuth connector's updated
  // record. The detail read the save started may carry the record from before
  // authentication and land after this, so this record replaces it and that
  // read is dropped. Only while that read is still the latest request: a newer
  // selection, the editor or a tab change has moved the ticket and keeps its
  // own record.
  const handleConnectorAuthenticated = useCallback(
    (updated) => {
      loadConnectors();
      const saved = savedDetailRequestRef.current;
      if (!saved || saved.id !== updated?.id) return;
      if (saved.ticket !== detailRequestRef.current) return;
      abandonDetailRequest();
      setSelectedItem((prev) => (prev?.id === updated.id ? updated : prev));
    },
    [loadConnectors, abandonDetailRequest],
  );

  const handleReauth = useCallback(
    async (connectorId) => {
      cancelPendingSignIn();
      setSignInError(connectorId, null);
      const existingConnector =
        connectors.find((c) => c.id === connectorId) ||
        (selectedItem?.id === connectorId ? selectedItem : null);
      const alreadyConnected = Boolean(
        existingConnector?.is_verified && !existingConnector?.last_error,
      );
      try {
        const { authenticateConnector } = await import("../hooks/useFalconAPI");
        const result = await authenticateConnector(connectorId);
        // Check for OAuth authorization URL (API may return camelCase or snake_case)
        const authUrl =
          result?.authorizationUrl ||
          result?.authorization_url ||
          result?.auth_url ||
          result?.oauth_url ||
          result?.result?.authorizationUrl ||
          result?.result?.authorization_url;
        if (authUrl) {
          // Only an https authorization page is opened.
          const safeAuthUrl = safeOAuthAuthorizationUrl(authUrl);
          if (!safeAuthUrl) {
            const connector = connectors.find((c) => c.id === connectorId);
            if (connector) {
              setSelectedItem({
                ...connector,
                last_error: "The connector's sign-in address is not allowed.",
              });
            }
            return;
          }
          // A blocked popup becomes a notice whose Continue button reuses
          // this url; one that closes without reporting back offers a new
          // sign-in.
          startSignIn(connectorId, safeAuthUrl.href, { alreadyConnected });
          return; // postMessage handler will refresh when popup completes
        }
        // Non-OAuth: result contains updated connector
        loadConnectors();
        const updatedConnector = result?.result || result;
        if (updatedConnector?.id) {
          setSelectedItem(updatedConnector);
        }
      } catch (err) {
        const connector = connectors.find((c) => c.id === connectorId);
        if (connector) {
          setSelectedItem({
            ...connector,
            last_error: toolActionErrorMessage(err, "Authentication failed"),
          });
        }
      }
    },
    [
      loadConnectors,
      connectors,
      selectedItem,
      startSignIn,
      cancelPendingSignIn,
      setSignInError,
    ],
  );

  const handleDisconnect = useCallback(
    async (connectorId) => {
      try {
        await deleteConnector(connectorId);
        abandonDetailRequest();
        setConnectors((prev) => prev.filter((c) => c.id !== connectorId));
        setSelectedItem(null);
      } catch {
        // silent
      }
    },
    [abandonDetailRequest],
  );

  // ---- Render ----
  return (
    <>
      <Box
        sx={{
          display: "flex",
          height: "100%",
          width: "100%",
          bgcolor: "background.default",
        }}
      >
        {/* Panel 1: Navigation */}
        <NavigationPanel
          selectedTab={selectedTab}
          onTabChange={handleTabChange}
        />

        {/* Panel 2: List */}
        {selectedTab === "skills" ? (
          <SkillsListPanel
            skills={skills}
            selectedId={selectedItem?.id}
            onSelect={handleSelectItem}
            onCreateClick={handleCreateSkill}
            loading={loadingSkills}
          />
        ) : (
          <ConnectorsListPanel
            connectors={connectors}
            selectedId={selectedItem?.id}
            onSelect={handleSelectItem}
            onCreateClick={handleCreateConnector}
            loading={loadingConnectors}
            loadState={connectorsLoadState}
            onRetry={loadConnectors}
          />
        )}

        {/* Panel 3: Detail */}
        {selectedTab === "skills" ? (
          <SkillDetailPanel
            skill={selectedItem}
            isEditing={isEditingSkill}
            onEdit={handleEditSkill}
            onDuplicate={handleDuplicateSkill}
            onSaved={handleSkillSaved}
            onCancelEdit={() => setIsEditingSkill(false)}
          />
        ) : (
          <ConnectorDetailPanel
            connector={selectedItem}
            isEditing={isEditingConnector}
            onDisconnect={handleDisconnect}
            onReauth={handleReauth}
            onToolToggle={handleToolToggle}
            onToolsAllow={handleToolsAllow}
            toolError={toolError}
            pendingNames={pendingNames}
            loading={connectorDetailLoading}
            detailError={detailError}
            onRetry={() => handleSelectItem(selectedItem)}
            onEdit={handleEditConnector}
            onSaved={handleConnectorSaved}
            onSignIn={startSignIn}
            signInNotice={signInNotice}
            onContinueSignIn={continueSignIn}
            signInError={
              selectedItem?.id != null
                ? signInErrors[selectedItem.id]
                : undefined
            }
            onSignInError={setSignInError}
            onAuthenticated={handleConnectorAuthenticated}
            onCancelEdit={() => setIsEditingConnector(false)}
          />
        )}
      </Box>
    </>
  );
}
