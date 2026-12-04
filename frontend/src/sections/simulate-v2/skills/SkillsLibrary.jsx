import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { paths } from "src/routes/paths";
import {
  Box,
  Button,
  DialogContent,
  DialogTitle,
  IconButton,
  Menu,
  MenuItem,
  Stack,
  Tab,
  Tabs,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import PageHeader from "src/components/page-header";
import { ConfirmDialog } from "src/components/custom-dialog";
import ClosableDialog from "../components/ClosableDialog";
import SideDrawer from "../components/SideDrawer";
import { useConnectedAgents, useSimStore } from "../store";
import { skillSetOf } from "../_mock/skills";
import { connectedAgentPath } from "../improvements/improvementNav";
import {
  addFromRepo,
  agentContextOf,
  createSkill,
  latestV,
  libraryOf,
  usedByOf,
} from "../_mock/skillLibrary";
import { loadedLine, loadsOf, tagsOf } from "./skillMeta";

const head = {
  typography: "s3",
  color: "text.tertiary",
  fontWeight: 500,
  py: 1,
  px: 1.5,
  textAlign: "left",
};
const cell = {
  typography: "s2",
  py: 1,
  px: 1.5,
  borderTop: "1px solid",
  borderColor: "divider",
};
const ago = (iso) => {
  const d = Math.round((Date.now() - new Date(iso)) / 864e5);
  return d < 1 ? "today" : d < 45 ? `${d}d ago` : `${Math.round(d / 30)}mo ago`;
};
const tableBox = {
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "8px",
  overflow: "auto",
  flexShrink: 0,
};
const rowSx = { cursor: "pointer", "&:hover": { bgcolor: "action.hover" } };
const mono = { fontFamily: "ui-monospace, Menlo, monospace" };
/* Same tab rail as the Environments landing page. */
const TAB_SX = {
  minWidth: 0,
  px: 0.75,
  "&:not(:last-of-type)": { mr: 2.5 },
  color: "text.secondary",
  "&.Mui-selected": { color: "text.primary" },
};
const TABS = ["skills", "contexts", "reviews"];
const LABELS = ["production", "staging"];
const descriptionOf = (skill) => {
  const v = skill.versions?.[skill.versions.length - 1];
  const text = v?.files?.[0]?.text || "";
  return (text.match(/description:\s*(.*)/) || [])[1] || "";
};
const whereOf = (c) =>
  c.location === "repo"
    ? `In the agent's repo${c.agentVersion ? ` · with agent ${c.agentVersion}` : ""} · read-only here`
    : `In the library · v${c.v} · tagged ${c.tag}`;

/* A small outlined badge, like the label chips on a skill's page. */
function Badge({ children, tone = "neutral" }) {
  return (
    <Box
      component="span"
      sx={{
        ...mono,
        typography: "s3",
        px: 0.75,
        py: 0.125,
        borderRadius: "4px",
        border: "1px solid",
        borderColor: tone === "primary" ? "primary.main" : "divider",
        color: tone === "primary" ? "primary.main" : "text.secondary",
        whiteSpace: "nowrap",
      }}
    >
      {children}
    </Box>
  );
}
Badge.propTypes = { children: PropTypes.node, tone: PropTypes.string };

function RowMenu({ onOpen, onTest, onAgents }) {
  const [anchor, setAnchor] = useState(null);
  const pick = (fn) => () => {
    setAnchor(null);
    fn();
  };
  return (
    <>
      <IconButton
        size="small"
        aria-label="Skill actions"
        onClick={(e) => {
          e.stopPropagation();
          setAnchor(e.currentTarget);
        }}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      <Menu
        anchorEl={anchor}
        open={!!anchor}
        onClose={() => setAnchor(null)}
        onClick={(e) => e.stopPropagation()}
      >
        <MenuItem onClick={pick(onOpen)}>Open</MenuItem>
        <MenuItem onClick={pick(onTest)}>Test</MenuItem>
        <MenuItem onClick={pick(onAgents)}>Agents</MenuItem>
      </Menu>
    </>
  );
}
RowMenu.propTypes = {
  onOpen: PropTypes.func,
  onTest: PropTypes.func,
  onAgents: PropTypes.func,
};

/**
 * Build → Skills (clarified plan, skills.md): reusable skills in one
 * versioned place. Create or import one, test a version against an agent's
 * environment (did it load: Observed or Unknown), move a label to it — with
 * a reason when it's untested — and attach it to agents.
 * Prototype additions beside the base library: the "Used by" column (agents
 * a skill is attached to) and skills found in agents' code, ready to import.
 */
export default function SkillsLibrary() {
  const { state, dispatch } = useSimStore();
  const { agents } = useConnectedAgents();
  const settings = state.workspaceSettings;
  const library = useMemo(() => libraryOf(settings), [settings]);
  const navigate = useNavigate();
  /* A skill opens on its own page (files, tests, versions, agents). */
  const setOpenId = (id, tab) =>
    navigate(
      `${paths.dashboard.simulate.skill(id)}${tab ? `?tab=${tab}` : ""}`,
    );
  const [openContext, setOpenContext] = useState(null);
  const [creating, setCreating] = useState(false);
  const [importing, setImporting] = useState(false);
  const [query, setQuery] = useState("");
  const [tag, setTag] = useState("");
  const [label, setLabel] = useState("");
  /* The tab lives in the URL so Back from an agent returns to it. */
  const [params, setParams] = useSearchParams();
  const tab = TABS.includes(params.get("tab")) ? params.get("tab") : "skills";
  const setTab = (v) => {
    const next = new URLSearchParams(params);
    if (v === "skills") next.delete("tab");
    else next.set("tab", v);
    setParams(next, { replace: true });
    setQuery("");
  };
  const save = (patch) =>
    Object.entries(patch).forEach(([key, value]) => {
      if (key === "skill") return;
      dispatch({ type: "setWorkspaceSetting", key, value });
    });
  const q = query.trim().toLowerCase();
  const allTags = [...new Set(library.flatMap((s) => tagsOf(s)))].sort();
  const filtering = !!(q || tag || label);
  const shown = library
    .filter((s) =>
      `${s.name} ${s.description} ${s.owner}`.toLowerCase().includes(q),
    )
    .filter((s) => !tag || tagsOf(s).includes(tag))
    .filter((s) => !label || s.tags?.[label] != null);
  /* skills.md: an agent context is an agent's always-on instructions
     (AGENTS.md or similar) and the skills it links. */
  const contexts = useMemo(
    () => agents.map((a) => agentContextOf(a, settings)).filter(Boolean),
    [agents, settings],
  );
  const shownContexts = contexts.filter((c) =>
    `${c.agentName} ${c.file} ${c.skills.join(" ")}`.toLowerCase().includes(q),
  );
  /* skills.md: "Skills found in an agent's source can be imported into the
     library." One row per skill name found in agents' code and not yet in
     the library; a library skill with the same name says the code copy is
     separate. */
  const inCode = useMemo(() => {
    const byName = {};
    agents.forEach((a) => {
      if (!agentContextOf(a, settings)) return;
      skillSetOf(a, settings)
        .skills.filter((s) => s.state !== "library")
        .forEach((s) => {
          const row = (byName[s.id] ||= { skill: s, agents: [] });
          row.agents.push(a);
        });
    });
    return byName;
  }, [agents, settings]);
  const foundAll = Object.values(inCode).filter(
    (r) => !library.some((s) => s.name === r.skill.id),
  );
  const found =
    tag || label
      ? []
      : foundAll.filter((r) => r.skill.id.toLowerCase().includes(q));
  const importSkill = (row) => {
    const out = addFromRepo(settings, row.skill, row.agents[0].name);
    save(out);
    setImporting(false);
    setOpenId(out.skill.id);
  };

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
      }}
    >
      <Box sx={{ px: 2, pt: 2 }}>
        <PageHeader
          sx={{ mb: 1 }}
          title="Skills"
          description="Versioned instructions and files your agents load on demand."
          actions={
            tab === "skills" && (
              <Stack direction="row" spacing={1}>
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() => setImporting(true)}
                  sx={{ color: "text.primary", borderColor: "divider" }}
                >
                  Import
                </Button>
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  onClick={() => setCreating(true)}
                >
                  New skill
                </Button>
              </Stack>
            )
          }
        />
      </Box>
      <Box
        sx={{
          px: 2,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Tabs
          sx={{ boxShadow: "none" }}
          value={tab}
          onChange={(_, v) => setTab(v)}
        >
          <Tab value="skills" disableRipple label="Skills" sx={TAB_SX} />
          <Tab
            value="contexts"
            disableRipple
            label="Agent contexts"
            sx={TAB_SX}
          />
          <Tab value="reviews" disableRipple label="Reviews" sx={TAB_SX} />
        </Tabs>
      </Box>

      <Box
        sx={{
          flex: 1,
          minHeight: 0,
          overflow: "auto",
          p: 2,
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
        }}
      >
        {tab !== "reviews" && (
          <Stack direction="row" alignItems="center" spacing={1.5}>
            <TextField
              size="small"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder={tab === "skills" ? "Search skills" : "Search agents"}
              inputProps={{
                "aria-label": tab === "skills" ? "Search skills" : "Search",
              }}
              sx={{ width: 280 }}
            />
            {tab === "skills" && (
              <>
                <TextField
                  select
                  size="small"
                  value={tag}
                  onChange={(e) => setTag(e.target.value)}
                  SelectProps={{ displayEmpty: true }}
                  inputProps={{ "aria-label": "Tag" }}
                  sx={{ width: 160 }}
                >
                  <MenuItem value="">Any tag</MenuItem>
                  {allTags.map((t) => (
                    <MenuItem key={t} value={t}>
                      {t}
                    </MenuItem>
                  ))}
                </TextField>
                <TextField
                  select
                  size="small"
                  value={label}
                  onChange={(e) => setLabel(e.target.value)}
                  SelectProps={{ displayEmpty: true }}
                  inputProps={{ "aria-label": "Label" }}
                  sx={{ width: 160 }}
                >
                  <MenuItem value="">All labels</MenuItem>
                  {LABELS.map((t) => (
                    <MenuItem key={t} value={t}>
                      {t}
                    </MenuItem>
                  ))}
                </TextField>
              </>
            )}
          </Stack>
        )}

        {tab === "skills" && (
          <Box sx={tableBox}>
            <Box
              component="table"
              sx={{ width: 1, borderCollapse: "collapse" }}
            >
              <Box component="thead">
                <Box component="tr">
                  {[
                    "Name",
                    "Production",
                    "Latest",
                    "Tags",
                    "Used by",
                    "Loaded (7 days)",
                    "Updated",
                    "",
                  ].map((h) => (
                    <Box component="th" key={h || "menu"} sx={head}>
                      {h}
                    </Box>
                  ))}
                </Box>
              </Box>
              <Box component="tbody">
                {shown.map((s) => {
                  const v = latestV(s);
                  const used = usedByOf(s.id, settings);
                  const codeCopies = inCode[s.name]?.agents.length || 0;
                  const loaded = loadedLine(loadsOf(s, settings, agents));
                  const last = s.versions[s.versions.length - 1];
                  return (
                    <Box
                      component="tr"
                      key={s.id}
                      onClick={() => setOpenId(s.id)}
                      sx={rowSx}
                    >
                      <Box component="td" sx={{ ...cell, maxWidth: 380 }}>
                        <Stack direction="row" spacing={1} alignItems="center">
                          <Typography
                            sx={{ typography: "s2", fontWeight: 500 }}
                          >
                            {s.name}
                          </Typography>
                          {s.hasDraft && <Badge>Draft</Badge>}
                        </Stack>
                        <Typography
                          noWrap
                          sx={{ typography: "s3", color: "text.secondary" }}
                        >
                          {s.description}
                        </Typography>
                      </Box>
                      <Box component="td" sx={cell}>
                        {s.tags?.production != null ? (
                          <Badge tone="primary">{`v${s.tags.production}`}</Badge>
                        ) : (
                          <Box component="span" sx={{ color: "text.tertiary" }}>
                            Not in production
                          </Box>
                        )}
                      </Box>
                      <Box component="td" sx={cell}>{`v${v}`}</Box>
                      <Box
                        component="td"
                        sx={{ ...cell, color: "text.secondary" }}
                      >
                        {tagsOf(s).join(", ") || "—"}
                      </Box>
                      <Box component="td" sx={cell}>
                        <Typography
                          sx={{
                            typography: "s2",
                            color: used.length
                              ? "text.primary"
                              : "text.tertiary",
                          }}
                        >
                          {used.length
                            ? `${used.length} agent${used.length === 1 ? "" : "s"}`
                            : "No agents"}
                        </Typography>
                        {codeCopies > 0 && (
                          <Typography
                            sx={{ typography: "s3", color: "text.tertiary" }}
                          >
                            {`A separate copy is in ${codeCopies} agent${codeCopies === 1 ? "'s" : "s'"} code`}
                          </Typography>
                        )}
                      </Box>
                      <Box
                        component="td"
                        sx={{
                          ...cell,
                          fontVariantNumeric: "tabular-nums",
                          color: loaded.muted
                            ? "text.tertiary"
                            : "text.primary",
                        }}
                      >
                        {loaded.text}
                      </Box>
                      <Box component="td" sx={cell}>
                        <Typography sx={{ typography: "s3" }}>
                          {ago(last.at)}
                        </Typography>
                        <Typography
                          sx={{ typography: "s3", color: "text.secondary" }}
                        >
                          {last.by}
                        </Typography>
                      </Box>
                      <Box component="td" sx={{ ...cell, width: 48 }}>
                        <RowMenu
                          onOpen={() => setOpenId(s.id)}
                          onTest={() => setOpenId(s.id, "tests")}
                          onAgents={() => setOpenId(s.id, "agents")}
                        />
                      </Box>
                    </Box>
                  );
                })}
                {found.map((r) => (
                  <Box component="tr" key={`code-${r.skill.id}`}>
                    <Box component="td" sx={{ ...cell, maxWidth: 380 }}>
                      <Typography sx={{ typography: "s2", fontWeight: 500 }}>
                        {r.skill.id}
                      </Typography>
                      <Typography
                        noWrap
                        sx={{ typography: "s3", color: "text.secondary" }}
                      >
                        {descriptionOf(r.skill)}
                      </Typography>
                    </Box>
                    <Box
                      component="td"
                      colSpan={3}
                      sx={{ ...cell, color: "text.tertiary" }}
                    >
                      Found in code · import it to version and test it here
                    </Box>
                    <Box
                      component="td"
                      sx={{ ...cell, color: "text.tertiary" }}
                    >
                      {`In ${r.agents.length} agent${r.agents.length === 1 ? "'s" : "s'"} code`}
                    </Box>
                    <Box
                      component="td"
                      colSpan={3}
                      sx={{ ...cell, textAlign: "right" }}
                    >
                      <Button
                        size="small"
                        variant="outlined"
                        onClick={() => importSkill(r)}
                        sx={{ color: "text.primary", borderColor: "divider" }}
                      >
                        Import
                      </Button>
                    </Box>
                  </Box>
                ))}
                {!shown.length && !found.length && (
                  <Box component="tr">
                    <Box
                      component="td"
                      colSpan={8}
                      sx={{ ...cell, color: "text.tertiary" }}
                    >
                      {filtering
                        ? "No skills match these filters."
                        : "Give your agents a shared library. Create a skill or import one."}
                    </Box>
                  </Box>
                )}
              </Box>
            </Box>
          </Box>
        )}

        {tab === "contexts" && (
          <Box sx={tableBox}>
            <Box
              component="table"
              sx={{ width: 1, borderCollapse: "collapse" }}
            >
              <Box component="thead">
                <Box component="tr">
                  {["Agent", "File", "Linked skills", "Where it lives"].map(
                    (h) => (
                      <Box component="th" key={h} sx={head}>
                        {h}
                      </Box>
                    ),
                  )}
                </Box>
              </Box>
              <Box component="tbody">
                {shownContexts.map((c) => (
                  <Box
                    component="tr"
                    key={c.agentKey}
                    onClick={() => setOpenContext(c.agentKey)}
                    sx={rowSx}
                  >
                    <Box component="td" sx={{ ...cell, maxWidth: 260 }}>
                      <Typography
                        noWrap
                        sx={{ typography: "s2", fontWeight: 500 }}
                      >
                        {c.agentName}
                      </Typography>
                    </Box>
                    <Box component="td" sx={{ ...cell, ...mono }}>
                      {c.file}
                    </Box>
                    <Box
                      component="td"
                      sx={{
                        ...cell,
                        maxWidth: 320,
                        color: c.skills.length
                          ? "text.primary"
                          : "text.tertiary",
                      }}
                    >
                      <Typography
                        noWrap
                        sx={{ typography: "s2", color: "inherit" }}
                      >
                        {c.skills.length ? c.skills.join(", ") : "None linked"}
                      </Typography>
                    </Box>
                    <Box
                      component="td"
                      sx={{ ...cell, color: "text.secondary" }}
                    >
                      {whereOf(c)}
                    </Box>
                  </Box>
                ))}
                {!shownContexts.length && (
                  <Box component="tr">
                    <Box
                      component="td"
                      colSpan={4}
                      sx={{ ...cell, color: "text.tertiary" }}
                    >
                      {contexts.length
                        ? "No agents match."
                        : "No agent with code is connected yet."}
                    </Box>
                  </Box>
                )}
              </Box>
            </Box>
          </Box>
        )}

        {tab === "reviews" && (
          <Box sx={tableBox}>
            <Box
              component="table"
              sx={{ width: 1, borderCollapse: "collapse" }}
            >
              <Box component="thead">
                <Box component="tr">
                  {["Release request", "Status", "Updated"].map((h) => (
                    <Box component="th" key={h} sx={head}>
                      {h}
                    </Box>
                  ))}
                </Box>
              </Box>
              <Box component="tbody">
                {/* Nothing is waiting for review in the prototype's workspace. */}
                <Box component="tr">
                  <Box
                    component="td"
                    colSpan={3}
                    sx={{ ...cell, color: "text.tertiary" }}
                  >
                    No release requests assigned to you.
                  </Box>
                </Box>
              </Box>
            </Box>
          </Box>
        )}
      </Box>

      <SideDrawer
        open={!!openContext}
        onClose={() => setOpenContext(null)}
        width={520}
      >
        {openContext && (
          <ContextDetail
            context={contexts.find((c) => c.agentKey === openContext)}
            library={library}
            onOpenSkill={(id) => setOpenId(id)}
            onClose={() => setOpenContext(null)}
          />
        )}
      </SideDrawer>

      {importing && (
        <ImportDialog
          found={foundAll}
          onClose={() => setImporting(false)}
          onImportFound={importSkill}
          onUpload={(fields) => {
            const out = createSkill(settings, fields);
            save(out);
            setImporting(false);
            setOpenId(out.skill.id);
          }}
        />
      )}
      {creating && (
        <CreateSkillDialog
          onClose={() => setCreating(false)}
          onCreate={(fields) => {
            const out = createSkill(settings, fields);
            save(out);
            setCreating(false);
            setOpenId(out.skill.id);
          }}
        />
      )}
    </Box>
  );
}

/* Import: skills found in agents' code, or a SKILL.md from disk. */
function ImportDialog({ found, onClose, onImportFound, onUpload }) {
  return (
    <ClosableDialog
      open
      onClose={onClose}
      PaperProps={{ sx: { maxWidth: 520, width: "100%" } }}
    >
      <DialogTitle sx={{ typography: "m2" }}>Import skills</DialogTitle>
      <DialogContent>
        <Stack spacing={1.5}>
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            Found in your agents&apos; code
          </Typography>
          {found.length ? (
            <Box sx={tableBox}>
              <Box
                component="table"
                sx={{ width: 1, borderCollapse: "collapse" }}
              >
                <Box component="tbody">
                  {found.map((r, i) => (
                    <Box component="tr" key={r.skill.id}>
                      <Box
                        component="td"
                        sx={{ ...cell, ...(i === 0 && { borderTop: 0 }) }}
                      >
                        {r.skill.id}
                        <Typography
                          sx={{ typography: "s3", color: "text.tertiary" }}
                        >
                          {`In ${r.agents.map((a) => a.name).join(", ")}`}
                        </Typography>
                      </Box>
                      <Box
                        component="td"
                        sx={{
                          ...cell,
                          ...(i === 0 && { borderTop: 0 }),
                          textAlign: "right",
                        }}
                      >
                        <Button
                          size="small"
                          variant="outlined"
                          onClick={() => onImportFound(r)}
                          sx={{ color: "text.primary", borderColor: "divider" }}
                        >
                          Import
                        </Button>
                      </Box>
                    </Box>
                  ))}
                </Box>
              </Box>
            </Box>
          ) : (
            <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
              No skills found in connected agents&apos; code.
            </Typography>
          )}
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            From a file
          </Typography>
          <Box>
            <Button
              size="small"
              variant="outlined"
              component="label"
              sx={{ color: "text.primary", borderColor: "divider" }}
            >
              Upload SKILL.md
              <input
                hidden
                type="file"
                accept=".md,text/markdown,text/plain"
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  e.target.value = "";
                  if (!f) return;
                  f.text().then((text) => {
                    const m = (k) =>
                      (new RegExp(`^${k}:\\s*(.*)$`, "m").exec(text) ||
                        [])[1] || "";
                    onUpload({
                      name: m("name") || f.name.replace(/\.md$/i, ""),
                      description: m("description"),
                      text,
                    });
                  });
                }}
              />
            </Button>
          </Box>
        </Stack>
      </DialogContent>
    </ClosableDialog>
  );
}
ImportDialog.propTypes = {
  found: PropTypes.array.isRequired,
  onClose: PropTypes.func.isRequired,
  onImportFound: PropTypes.func.isRequired,
  onUpload: PropTypes.func.isRequired,
};

/* One agent's context: its instructions file, where it lives and the skills
   it links. Opens in place; leaving for the agent is a button, not a row click. */
function ContextDetail({ context, library, onOpenSkill, onClose }) {
  const navigate = useNavigate();
  if (!context) return null;
  const inRepo = context.location === "repo";
  return (
    <Stack sx={{ height: "100%", minHeight: 0 }}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          px: 2.5,
          py: 2,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography noWrap sx={{ typography: "s1", fontWeight: 600 }}>
            {context.agentName}
          </Typography>
          <Typography noWrap sx={{ typography: "s3", color: "text.tertiary" }}>
            Agent context
          </Typography>
        </Box>
        <IconButton size="small" onClick={onClose} aria-label="Close">
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      </Stack>
      <Box sx={{ flex: 1, overflow: "auto", px: 2.5, py: 2 }}>
        <Box sx={{ ...tableBox, mb: 2 }}>
          <Box component="table" sx={{ width: 1, borderCollapse: "collapse" }}>
            <Box component="tbody">
              {[
                [
                  "File",
                  <Box key="f" component="span" sx={mono}>
                    {context.file}
                  </Box>,
                ],
                ["Where it lives", whereOf(context)],
                [
                  "Changes",
                  inRepo
                    ? "Through a pull request in the agent's repository"
                    : "Save a new version here; agents pulling its tag get it",
                ],
              ].map(([k, v], i) => (
                <Box component="tr" key={k}>
                  <Box
                    component="td"
                    sx={{
                      ...cell,
                      ...(i === 0 && { borderTop: 0 }),
                      width: 140,
                      color: "text.secondary",
                    }}
                  >
                    {k}
                  </Box>
                  <Box
                    component="td"
                    sx={{ ...cell, ...(i === 0 && { borderTop: 0 }) }}
                  >
                    {v}
                  </Box>
                </Box>
              ))}
            </Box>
          </Box>
        </Box>
        <Typography sx={{ typography: "s2", fontWeight: 600, mb: 0.75 }}>
          Linked skills
        </Typography>
        {context.skills.length ? (
          <Box sx={tableBox}>
            <Box
              component="table"
              sx={{ width: 1, borderCollapse: "collapse" }}
            >
              <Box component="tbody">
                {context.skills.map((name, i) => {
                  const lib = library.find((s) => s.name === name);
                  return (
                    <Box component="tr" key={name}>
                      <Box
                        component="td"
                        sx={{ ...cell, ...(i === 0 && { borderTop: 0 }) }}
                      >
                        {name}
                      </Box>
                      <Box
                        component="td"
                        sx={{
                          ...cell,
                          ...(i === 0 && { borderTop: 0 }),
                          color: "text.secondary",
                        }}
                      >
                        {lib ? "In the library" : "In the agent's code"}
                      </Box>
                      <Box
                        component="td"
                        sx={{
                          ...cell,
                          ...(i === 0 && { borderTop: 0 }),
                          textAlign: "right",
                        }}
                      >
                        {lib && (
                          <Button
                            size="small"
                            variant="outlined"
                            onClick={() => onOpenSkill(lib.id)}
                            sx={{
                              color: "text.primary",
                              borderColor: "divider",
                            }}
                          >
                            Open skill
                          </Button>
                        )}
                      </Box>
                    </Box>
                  );
                })}
              </Box>
            </Box>
          </Box>
        ) : (
          <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
            None linked
          </Typography>
        )}
      </Box>
      <Stack
        direction="row"
        justifyContent="flex-end"
        sx={{
          px: 2.5,
          py: 1.5,
          borderTop: "1px solid",
          borderColor: "divider",
        }}
      >
        <Button
          size="small"
          variant="outlined"
          endIcon={<Iconify icon="solar:arrow-right-up-linear" width={14} />}
          onClick={() =>
            navigate(connectedAgentPath(context.agentId, "definition"))
          }
          sx={{ color: "text.primary", borderColor: "divider" }}
        >
          {inRepo ? "Open source on the agent" : "Open agent"}
        </Button>
      </Stack>
    </Stack>
  );
}
ContextDetail.propTypes = {
  context: PropTypes.object,
  library: PropTypes.array,
  onOpenSkill: PropTypes.func,
  onClose: PropTypes.func,
};

function CreateSkillDialog({ onClose, onCreate }) {
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [body, setBody] = useState("");
  /* Supporting files — scripts, references, templates — beside SKILL.md. */
  const [files, setFiles] = useState([]);
  const missing = !!name.trim() && !body.trim();
  return (
    <ConfirmDialog
      open
      onClose={onClose}
      PaperProps={{ sx: { maxWidth: 560 } }}
      title="New skill"
      content={
        <Stack spacing={1.5} sx={{ pt: 0.5 }}>
          <TextField
            size="small"
            label="Name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="refund-policy"
          />
          <TextField
            size="small"
            label="When it's used"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            placeholder="Use before offering or issuing a refund."
            helperText="The description decides when an agent reaches for it."
          />
          <TextField
            size="small"
            label="Instructions (SKILL.md)"
            value={body}
            onChange={(e) => setBody(e.target.value)}
            multiline
            minRows={4}
            error={missing}
            helperText={
              missing ? "SKILL.md is missing" : "Paste it, or upload the file."
            }
          />
          <Box>
            <Button
              size="small"
              variant="outlined"
              component="label"
              sx={{ color: "text.primary", borderColor: "divider" }}
            >
              Upload SKILL.md
              <input
                hidden
                type="file"
                accept=".md,text/markdown,text/plain"
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  if (f) f.text().then((t) => setBody(t));
                  e.target.value = "";
                }}
              />
            </Button>
            <Button
              size="small"
              variant="outlined"
              component="label"
              sx={{ color: "text.primary", borderColor: "divider", ml: 1 }}
            >
              Add supporting files
              <input
                hidden
                multiple
                type="file"
                onChange={(e) => {
                  const picked = [...(e.target.files || [])];
                  Promise.all(
                    picked.map((f) =>
                      f.text().then((t) => ({ path: f.name, text: t })),
                    ),
                  ).then((next) =>
                    setFiles((cur) => [
                      ...cur.filter(
                        (x) => !next.some((n) => n.path === x.path),
                      ),
                      ...next,
                    ]),
                  );
                  e.target.value = "";
                }}
              />
            </Button>
            {files.length > 0 && (
              <Typography
                sx={{ typography: "s3", color: "text.secondary", mt: 0.75 }}
              >
                {`Supporting files: ${files.map((f) => f.path).join(", ")}`}
              </Typography>
            )}
          </Box>
        </Stack>
      }
      action={
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!name.trim() || !body.trim()}
          onClick={() =>
            onCreate({
              name,
              description,
              files,
              text: body.trimStart().startsWith("---")
                ? body
                : `---\nname: ${name.trim()}\ndescription: ${description.trim()}\n---\n\n${body.trim()}\n`,
            })
          }
        >
          Create v1
        </Button>
      }
    />
  );
}
CreateSkillDialog.propTypes = {
  onClose: PropTypes.func.isRequired,
  onCreate: PropTypes.func.isRequired,
};
