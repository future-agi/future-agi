import EmptyContent from "src/components/empty-content";
import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import { alpha } from "@mui/material/styles";
import {
  Box,
  Button,
  IconButton,
  InputBase,
  MenuItem,
  Select,
  Stack,
  Tab,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { SegmentedTabs } from "src/components/tabs/tabs";
import {
  SANDBOX_TYPE,
  WORLD_TYPES,
  domainLabelOf,
  filterWorlds,
  prebuiltWorlds,
  sandboxMatches,
  worldTotal,
} from "./landingData";
import { SaasSandboxCard } from "./SaasSandbox";
import { WorldCard } from "./LandingBits";
import TemplateCard from "./TemplateCard";
import UseTemplateDialog from "./UseTemplateDialog";
import { ConfirmDialog } from "src/components/custom-dialog";
import { useSimStore } from "../store";
import { AGENT_TYPES } from "./connectOptions";
import WorldDrawer from "./WorldDrawer";
import { READINESS, SOURCES } from "../_mock/catalogue";

/* Splits a world can offer (catalogue.md: train and test at least). */
const SPLITS = [
  { id: "train", label: "Train" },
  { id: "validation", label: "Validation" },
  { id: "test", label: "Test" },
];

/*
  Every prebuilt world, filterable. A world is the world only — open one to
  see what's in it, pick the agent it's for, and build that agent's
  environment from it. Worlds for Coming-soon agent types are listed, inert.
  `bare` drops the page heading — the Build environment drawer's own header
  says "Prebuilt worlds" and carries the way back.
*/
export default function PrebuiltWorldsView({
  onBack,
  onBuildFromScratch,
  bare = false,
}) {
  const worlds = useMemo(() => prebuiltWorlds(), []);
  const { state, dispatch } = useSimStore();
  const templates = useMemo(
    () => state.envTemplates || [],
    [state.envTemplates],
  );
  const [useTemplate, setUseTemplate] = useState(null);
  const [removeTemplate, setRemoveTemplate] = useState(null);
  const [query, setQuery] = useState("");
  const [type, setType] = useState("all");
  const [domain, setDomain] = useState("all");
  /* Ready, Checks pending (starter cases not proved), Retired or Withdrawn. */
  const [readiness, setReadiness] = useState("all");
  /* T29: browse by split, and by where a world comes from. */
  const [split, setSplit] = useState("all");
  const [source, setSource] = useState("all");
  const [open, setOpen] = useState(null);
  /* Which drawer tab a card opened: the world, Use with my agent or Customize. */
  const [openTab, setOpenTab] = useState("world");
  const shown = useMemo(
    () =>
      filterWorlds(worlds, { query, type, domain, readiness, split, source }),
    [worlds, query, type, domain, readiness, split, source],
  );
  const splitCount = (id) => worlds.filter((w) => !!w.splits?.[id]).length;
  const sourceCount = (id) =>
    worlds.filter((w) => (w.source || "futureagi") === id).length;
  const readinessCount = (id) =>
    worlds.filter((w) => (w.readiness || "ready") === id).length;
  const domains = useMemo(
    () =>
      [...new Set(worlds.map((w) => w.domain))].sort((a, b) =>
        domainLabelOf(a).localeCompare(domainLabelOf(b)),
      ),
    [worlds],
  );
  /* The SaaS sandbox is one more world, pinned first under "Any agent". */
  const total = worldTotal();
  const withSandbox =
    (readiness === "all" || readiness === "ready") &&
    split === "all" &&
    (source === "all" || source === "futureagi") &&
    sandboxMatches({ query, type, domain });
  const countOf = (id) =>
    id === "all"
      ? total
      : id === SANDBOX_TYPE.id
        ? 1
        : worlds.filter((w) => w.type === id).length;
  const types = [
    { id: "all", label: "All task types" },
    { ...SANDBOX_TYPE, icon: "solar:widget-4-linear" },
    ...WORLD_TYPES.map((t) => ({
      ...t,
      icon: AGENT_TYPES.find((a) => a.id === t.id)?.icon,
    })),
  ].filter((t) => countOf(t.id) > 0);
  const listed = type === SANDBOX_TYPE.id ? [] : shown;
  /* Two tabs: what we provide, and what your team saved as templates.
     ?group=team opens the second (Save template's View link). */
  const [group, setGroup] = useState(() => {
    try {
      return new URLSearchParams(window.location.search).get("group") === "team"
        ? "team"
        : "futureagi";
    } catch {
      return "futureagi";
    }
  });
  /* Templates follow search and task type; the catalogue-only filters
     (category, readiness, split, source) don't describe them. */
  const q = query.trim().toLowerCase();
  const templatesShown =
    group === "team"
      ? templates.filter(
          (t) =>
            (type === "all" || t.type === type) &&
            (!q ||
              [t.name, t.description, t.from?.envName]
                .filter(Boolean)
                .some((x) => x.toLowerCase().includes(q))),
        )
      : [];
  const grid = {
    display: "grid",
    gap: 1.5,
    /* minmax(0, …) so a card's one-line footer truncates instead of widening its column. */
    gridTemplateColumns: {
      xs: "minmax(0, 1fr)",
      sm: "repeat(2, minmax(0, 1fr))",
      lg: "repeat(3, minmax(0, 1fr))",
    },
  };
  const selectSx = {
    height: 34,
    flexShrink: 0,
    "& .MuiSelect-select": {
      typography: "s2",
      fontWeight: 600,
      py: 0.75,
      display: "flex",
      alignItems: "center",
      gap: 0.75,
    },
  };

  return (
    <Box sx={{ pb: 4 }}>
      {/* Back sits beside the title, as on the other Environments sub-pages. */}
      {!bare && (
        <Stack
          direction="row"
          alignItems="flex-start"
          spacing={1.5}
          sx={{ mb: 2 }}
        >
          <Tooltip arrow title="Back to build environment">
            <IconButton
              size="small"
              onClick={onBack}
              aria-label="Back to build environment"
              sx={{ mt: 0.25 }}
            >
              <Iconify icon="solar:alt-arrow-left-linear" width={20} />
            </IconButton>
          </Tooltip>
          <Box minWidth={0}>
            <Typography
              component="h2"
              sx={{ typography: "m2", fontWeight: 600 }}
            >
              Ready environments
              <Box
                component="span"
                sx={{ color: "text.secondary", fontWeight: 500, ml: 0.75 }}
              >
                {total}
              </Box>
            </Typography>
            <Typography sx={{ typography: "s2", color: "text.subtitle" }}>
              Tables, tools and rules, as designed. Use one with your agent.
            </Typography>
          </Box>
        </Stack>
      )}

      {/* A segmented toggle: what we provide, or what your team saved. */}
      <Box sx={{ mb: 2 }}>
        <SegmentedTabs
          value={group}
          onChange={(_, v) => setGroup(v)}
          sx={{ flexShrink: 0, width: "fit-content" }}
        >
          <Tab value="futureagi" label="Catalogue" />
          <Tab value="team" label="Your templates" />
        </SegmentedTabs>
      </Box>

      {/* Wraps rather than widening the page when the drawer is narrow. */}
      <Stack
        direction={{ xs: "column", md: "row" }}
        spacing={1.25}
        useFlexGap
        flexWrap="wrap"
        alignItems={{ md: "center" }}
        sx={{ mb: 2, minWidth: 0 }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.75,
            px: 1.25,
            height: 34,
            width: { xs: "100%", md: 260 },
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            "&:focus-within": {
              borderColor: (t) => alpha(t.palette.text.primary, 0.4),
            },
          }}
        >
          <Iconify
            icon="solar:magnifer-linear"
            width={14}
            sx={{ color: "text.disabled" }}
          />
          <InputBase
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search tasks, domains or tools"
            inputProps={{ "aria-label": "Search worlds" }}
            sx={{
              typography: "s2",
              flex: 1,
              "& input::placeholder": { color: "text.disabled", opacity: 1 },
            }}
          />
        </Box>

        {/* Type and domain as two menus, so the row never wraps. */}
        <Select
          size="small"
          value={type}
          onChange={(e) => setType(e.target.value)}
          inputProps={{ "aria-label": "Type" }}
          sx={{ ...selectSx, minWidth: 160 }}
        >
          {types.map((t) => (
            <MenuItem
              key={t.id}
              value={t.id}
              sx={{ typography: "s2", gap: 0.75 }}
            >
              {t.icon && (
                <Iconify
                  icon={t.icon}
                  width={14}
                  sx={{ color: "text.secondary" }}
                />
              )}
              {t.label}
              <Box
                component="span"
                sx={{
                  ml: "auto",
                  pl: 1.5,
                  color: "text.disabled",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {group === "team"
                  ? t.id === "all"
                    ? templates.length
                    : templates.filter((x) => x.type === t.id).length
                  : countOf(t.id)}
              </Box>
            </MenuItem>
          ))}
        </Select>

        {group === "futureagi" && (
          <>
            <Select
              size="small"
              value={domain}
              onChange={(e) => setDomain(e.target.value)}
              inputProps={{ "aria-label": "Category" }}
              sx={{ ...selectSx, minWidth: 150 }}
            >
              <MenuItem value="all" sx={{ typography: "s2" }}>
                All categories
              </MenuItem>
              {domains.map((d) => (
                <MenuItem key={d} value={d} sx={{ typography: "s2" }}>
                  {domainLabelOf(d)}
                </MenuItem>
              ))}
            </Select>

            <Select
              size="small"
              value={readiness}
              onChange={(e) => setReadiness(e.target.value)}
              inputProps={{ "aria-label": "Readiness" }}
              sx={{ ...selectSx, minWidth: 150 }}
            >
              <MenuItem value="all" sx={{ typography: "s2" }}>
                Any readiness
              </MenuItem>
              {Object.entries(READINESS).map(([id, r]) => (
                <MenuItem
                  key={id}
                  value={id}
                  sx={{ typography: "s2", gap: 0.75 }}
                >
                  {r.label}
                  <Box
                    component="span"
                    sx={{
                      ml: "auto",
                      pl: 1.5,
                      color: "text.disabled",
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {readinessCount(id)}
                  </Box>
                </MenuItem>
              ))}
            </Select>

            <Select
              size="small"
              value={split}
              onChange={(e) => setSplit(e.target.value)}
              inputProps={{ "aria-label": "Split" }}
              sx={{ ...selectSx, minWidth: 130 }}
            >
              <MenuItem value="all" sx={{ typography: "s2" }}>
                Any split
              </MenuItem>
              {SPLITS.map((sp) => (
                <MenuItem key={sp.id} value={sp.id} sx={{ typography: "s2" }}>
                  {sp.label}
                  <Box
                    component="span"
                    sx={{
                      ml: "auto",
                      pl: 1.5,
                      color: "text.disabled",
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {splitCount(sp.id)}
                  </Box>
                </MenuItem>
              ))}
            </Select>

            <Select
              size="small"
              value={source}
              onChange={(e) => setSource(e.target.value)}
              inputProps={{ "aria-label": "Source" }}
              sx={{ ...selectSx, minWidth: 140 }}
            >
              <MenuItem value="all" sx={{ typography: "s2" }}>
                Any source
              </MenuItem>
              {Object.entries(SOURCES).map(([id, label]) => (
                <MenuItem key={id} value={id} sx={{ typography: "s2" }}>
                  {label}
                  <Box
                    component="span"
                    sx={{
                      ml: "auto",
                      pl: 1.5,
                      color: "text.disabled",
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {sourceCount(id)}
                  </Box>
                </MenuItem>
              ))}
            </Select>
          </>
        )}

        <Box flex={1} />
        <Typography
          sx={{
            typography: "s2",
            color: "text.secondary",
            fontVariantNumeric: "tabular-nums",
            flexShrink: 0,
          }}
        >
          {group === "team"
            ? `${templatesShown.length} of ${templates.length} ${templates.length === 1 ? "template" : "templates"}`
            : (() => {
                const shown = listed.length + (withSandbox ? 1 : 0);
                /* "of N" only when a filter hides some. */
                return shown === total
                  ? `${total} environments`
                  : `${shown} of ${total} environments`;
              })()}
        </Typography>
      </Stack>

      {group === "team" &&
        (templatesShown.length ? (
          <Box sx={grid}>
            {templatesShown.map((t) => (
              <TemplateCard
                key={t.id}
                template={t}
                onUse={setUseTemplate}
                onRemove={setRemoveTemplate}
              />
            ))}
          </Box>
        ) : (
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {templates.length
              ? "No template matches the search."
              : "Nothing saved yet. Open an environment you built, then ⋯ → Save as a template, to start new ones from it here."}
          </Typography>
        ))}

      {group === "futureagi" &&
        (listed.length || withSandbox ? (
          <Box sx={grid}>
            {withSandbox && <SaasSandboxCard />}
            {listed.map((w) => (
              <WorldCard
                key={w.id}
                world={w}
                onOpen={(world, tab) => {
                  setOpenTab(tab || "world");
                  setOpen(world);
                }}
                actions
                selected={open?.id === w.id}
              />
            ))}
          </Box>
        ) : (
          <EmptyContent
            title="No world matches"
            sx={{ height: "auto", flexGrow: 0 }}
            description="Build the world from scratch, or customize a compatible template."
            action={
              <Stack direction="row" spacing={1} justifyContent="center">
                <Button
                  variant="outlined"
                  color="inherit"
                  size="small"
                  onClick={() => {
                    setQuery("");
                    setType("all");
                    setDomain("all");
                    setReadiness("all");
                    setSplit("all");
                    setSource("all");
                  }}
                >
                  Clear filters
                </Button>
                {/* The way back to the landing, where Build from scratch lives. */}
                <Button
                  variant="outlined"
                  color="inherit"
                  size="small"
                  onClick={onBuildFromScratch || onBack}
                >
                  Build from scratch
                </Button>
                {/* Ready worlds of the chosen type: each is a template to copy and edit. */}
                <Button
                  variant="outlined"
                  color="inherit"
                  size="small"
                  onClick={() => {
                    setQuery("");
                    setDomain("all");
                    setReadiness("ready");
                  }}
                >
                  Customize a compatible template
                </Button>
              </Stack>
            }
          />
        ))}

      <UseTemplateDialog
        template={useTemplate}
        onClose={() => setUseTemplate(null)}
      />
      <ConfirmDialog
        open={!!removeTemplate}
        onClose={() => setRemoveTemplate(null)}
        title="Remove template"
        content={
          removeTemplate
            ? `${removeTemplate.name} is removed for everyone in your workspace. Environments already made from it stay.`
            : ""
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={() => {
              dispatch({ type: "removeEnvTemplate", id: removeTemplate.id });
              setRemoveTemplate(null);
            }}
          >
            Remove
          </Button>
        }
      />

      <WorldDrawer
        world={open}
        initialTab={openTab}
        onClose={() => setOpen(null)}
        onOpenWorld={(id) =>
          setOpen(worlds.find((w) => w.catalogueId === id) || null)
        }
      />
    </Box>
  );
}
PrebuiltWorldsView.propTypes = {
  onBack: PropTypes.func.isRequired,
  /* Opens Build from scratch; without it, back to the landing that has it. */
  onBuildFromScratch: PropTypes.func,
  bare: PropTypes.bool,
};
