import PropTypes from "prop-types";
import { SHOW_TAGS } from "./scenarioOrgFlags";
import { useState } from "react";
import {
  Autocomplete,
  Box,
  Button,
  Dialog,
  IconButton,
  MenuItem,
  Select,
  Stack,
  Tab,
  Tabs,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { ConfirmDialog } from "src/components/custom-dialog";
import CopyCommandButton from "../../components/CopyCommandButton";
import {
  TAG_CATEGORIES,
  TAG_COLORS,
  SUGGESTED_TAGS,
  tagsOf,
  groupsOf,
  editTagPatch,
  deleteTagPatch,
  deleteGroupPatch,
  renameGroupPatch,
  folderOf,
  suiteVersionOf,
  tagCountOf,
  bulkOrgPreviewOf,
  fmt,
  scenarioCli,
} from "../../_mock/scenarioOrg";

const plural = (n, one, many) => `${fmt(n)} ${n === 1 ? one : many}`;

/**
 * Tags and suites in one place (roadmap scenarios.md "Scenario table and
 * organization"): each tag with its name, colour, category and how many
 * scenarios carry it; each suite with its version and members. Renaming
 * keeps identity in every view; past runs stay frozen. Deleting says what it
 * removes before it does, and never deletes a scenario. A slash in a suite
 * name ("release/refunds") groups suites under a folder heading.
 */
export function TagsGroupsManager({
  open,
  onClose,
  envState,
  patch,
  onShowGroup,
  readOnly = false,
}) {
  const [tab, setTab] = useState("suites");
  const [find, setFind] = useState("");
  const [ask, setAsk] = useState(null);
  const tags = tagsOf(envState);
  const groups = [...groupsOf(envState)].sort((a, b) =>
    a.name.localeCompare(b.name),
  );
  const count = (id) => tagCountOf(envState, id);
  const shownTags = tags.filter((t) =>
    t.name.toLowerCase().includes(find.trim().toLowerCase()),
  );
  const view = SHOW_TAGS ? tab : "suites";
  const caption = {
    typography: "s3",
    fontWeight: 600,
    color: "text.tertiary",
  };
  return (
    <Dialog
      open={open}
      onClose={onClose}
      fullWidth
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720, p: 2 } }}
    >
      <Stack direction="row" alignItems="center" sx={{ mb: 1 }}>
        <Typography sx={{ typography: "m2", fontWeight: 600, flex: 1 }}>
          {SHOW_TAGS ? "Tags and suites" : "Suites"}
        </Typography>
        <IconButton size="small" onClick={onClose} aria-label="Close">
          <Iconify
            icon="solar:close-circle-linear"
            width={20}
            sx={{ color: "text.tertiary" }}
          />
        </IconButton>
      </Stack>
      {SHOW_TAGS && (
        <Tabs
          value={tab}
          onChange={(_, v) => setTab(v)}
          sx={{ mb: 1.5, minHeight: 32, "& .MuiTab-root": { minHeight: 32 } }}
        >
          <Tab
            value="suites"
            label={`Suites · ${groups.length}`}
            sx={{ typography: "s2" }}
          />
          <Tab
            value="tags"
            label={`Tags · ${tags.length}`}
            sx={{ typography: "s2" }}
          />
        </Tabs>
      )}
      {view === "tags" && (
        <>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{ mb: 0.75 }}
          >
            <Typography sx={{ ...caption, flex: 1 }}>
              Filters only · rename updates everywhere
            </Typography>
            <TextField
              size="small"
              placeholder="Search tags"
              value={find}
              onChange={(e) => setFind(e.target.value)}
              sx={{ width: 180 }}
            />
          </Stack>
          <Box
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              maxHeight: 360,
              overflow: "auto",
            }}
          >
            {shownTags.length === 0 && (
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.secondary",
                  px: 1.5,
                  py: 1.25,
                }}
              >
                {tags.length
                  ? "No tag matches."
                  : `No tags yet · e.g. ${SUGGESTED_TAGS.slice(0, 3).join(", ")}`}
              </Typography>
            )}
            {shownTags.map((t) => (
              <Stack
                key={t.id}
                direction="row"
                spacing={1}
                alignItems="center"
                sx={{
                  px: 1.5,
                  py: 0.75,
                  "& + &": { borderTop: "1px solid", borderColor: "divider" },
                }}
              >
                <Select
                  size="small"
                  value={t.color}
                  disabled={readOnly}
                  onChange={(e) =>
                    patch(
                      editTagPatch(envState, t.id, { color: e.target.value }),
                    )
                  }
                  sx={{ width: 60 }}
                  renderValue={(c) => (
                    <Box
                      sx={{
                        width: 12,
                        height: 12,
                        borderRadius: "50%",
                        bgcolor: c,
                      }}
                    />
                  )}
                >
                  {TAG_COLORS.map((c) => (
                    <MenuItem key={c} value={c}>
                      <Box
                        sx={{
                          width: 12,
                          height: 12,
                          borderRadius: "50%",
                          bgcolor: c,
                        }}
                      />
                    </MenuItem>
                  ))}
                </Select>
                <TextField
                  size="small"
                  defaultValue={t.name}
                  disabled={readOnly}
                  onBlur={(e) =>
                    e.target.value.trim() &&
                    e.target.value !== t.name &&
                    patch(
                      editTagPatch(envState, t.id, {
                        name: e.target.value.trim(),
                      }),
                    )
                  }
                  sx={{ width: 170 }}
                />
                <Select
                  size="small"
                  value={t.category}
                  disabled={readOnly}
                  onChange={(e) =>
                    patch(
                      editTagPatch(envState, t.id, {
                        category: e.target.value,
                      }),
                    )
                  }
                  sx={{ width: 130, typography: "s2" }}
                >
                  {TAG_CATEGORIES.map((c) => (
                    <MenuItem key={c.id} value={c.id} sx={{ typography: "s2" }}>
                      {c.label}
                    </MenuItem>
                  ))}
                </Select>
                <TextField
                  size="small"
                  placeholder="Description"
                  defaultValue={t.description}
                  disabled={readOnly}
                  onBlur={(e) =>
                    e.target.value !== t.description &&
                    patch(
                      editTagPatch(envState, t.id, {
                        description: e.target.value,
                      }),
                    )
                  }
                  sx={{ flex: 1 }}
                />
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    minWidth: 44,
                    textAlign: "right",
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {fmt(count(t.id))}
                </Typography>
                {!readOnly && (
                  <IconButton
                    size="small"
                    onClick={() => setAsk({ kind: "tag", item: t })}
                    aria-label={`Delete ${t.name}`}
                  >
                    <Iconify
                      icon="solar:trash-bin-trash-linear"
                      width={16}
                      sx={{ color: "text.tertiary" }}
                    />
                  </IconButton>
                )}
              </Stack>
            ))}
          </Box>
        </>
      )}
      {view === "suites" && (
        <>
          <Typography sx={{ ...caption, mb: 0.5 }}>
            Exact sets for a run · a slash groups, release/refunds
          </Typography>
          <Box
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              maxHeight: 360,
              overflow: "auto",
            }}
          >
            {groups.length === 0 && (
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.secondary",
                  px: 1.5,
                  py: 1.25,
                }}
              >
                No suites yet · select scenarios, Add to suite
              </Typography>
            )}
            {groups.map((g, i) => {
              const { folder } = folderOf(g.name);
              const prev = i ? folderOf(groups[i - 1].name).folder : "";
              return (
                <Box key={g.id}>
                  {folder && folder !== prev && (
                    <Stack
                      direction="row"
                      alignItems="center"
                      spacing={0.75}
                      sx={{
                        px: 1.5,
                        py: 0.5,
                        bgcolor: "background.neutral",
                        borderTop: i ? "1px solid" : 0,
                        borderColor: "divider",
                      }}
                    >
                      <Iconify
                        icon="solar:folder-linear"
                        width={14}
                        sx={{ color: "text.tertiary" }}
                      />
                      <Typography
                        sx={{ typography: "s3", color: "text.secondary" }}
                      >
                        {folder}
                      </Typography>
                    </Stack>
                  )}
                  <Stack
                    direction="row"
                    spacing={1}
                    alignItems="center"
                    sx={{
                      px: 1.5,
                      py: 0.75,
                      borderTop:
                        i && !(folder && folder !== prev) ? "1px solid" : 0,
                      borderColor: "divider",
                    }}
                  >
                    <Iconify
                      icon="solar:folder-2-linear"
                      width={16}
                      sx={{ color: "text.secondary" }}
                    />
                    <TextField
                      size="small"
                      defaultValue={g.name}
                      disabled={readOnly}
                      inputProps={{ "aria-label": `Rename ${g.name}` }}
                      onBlur={(e) => {
                        const v = e.target.value.trim();
                        if (v && v !== g.name)
                          patch(renameGroupPatch(envState, g.id, v));
                        else e.target.value = g.name;
                      }}
                      sx={{ flex: 1 }}
                    />
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "text.tertiary",
                        minWidth: 28,
                      }}
                    >{`v${suiteVersionOf(g)}`}</Typography>
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "text.tertiary",
                        minWidth: 90,
                        textAlign: "right",
                        fontVariantNumeric: "tabular-nums",
                      }}
                    >
                      {plural(g.ids.length, "scenario", "scenarios")}
                    </Typography>
                    <Button
                      variant="outlined"
                      size="small"
                      onClick={() => {
                        onShowGroup?.(g.name);
                        onClose();
                      }}
                    >
                      Show
                    </Button>
                    {!readOnly && (
                      <IconButton
                        size="small"
                        onClick={() => setAsk({ kind: "suite", item: g })}
                        aria-label={`Delete ${g.name}`}
                      >
                        <Iconify
                          icon="solar:trash-bin-trash-linear"
                          width={16}
                          sx={{ color: "text.tertiary" }}
                        />
                      </IconButton>
                    )}
                  </Stack>
                </Box>
              );
            })}
          </Box>
        </>
      )}
      {ask && (
        <ConfirmDialog
          open
          onClose={() => setAsk(null)}
          title={
            ask.kind === "tag"
              ? `Delete tag ${ask.item.name}?`
              : `Delete suite ${ask.item.name}?`
          }
          content={
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              {ask.kind === "tag"
                ? `Removes it from ${plural(count(ask.item.id), "scenario", "scenarios")} · scenarios stay`
                : `${plural(ask.item.ids.length, "scenario", "scenarios")} stay · past runs keep theirs`}
            </Typography>
          }
          action={
            <Button
              size="small"
              variant="contained"
              color="error"
              onClick={() => {
                patch(
                  ask.kind === "tag"
                    ? deleteTagPatch(envState, ask.item.id)
                    : deleteGroupPatch(envState, ask.item.id),
                );
                setAsk(null);
              }}
            >
              Delete
            </Button>
          }
        />
      )}
    </Dialog>
  );
}

TagsGroupsManager.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  envState: PropTypes.object,
  patch: PropTypes.func,
  onShowGroup: PropTypes.func,
  readOnly: PropTypes.bool,
};

/* Each line is what the dialog says once it knows the exact counts. */
const BULK = {
  tag: {
    title: (n) => `Add a tag to ${plural(n, "scenario", "scenarios")}`,
    verb: "Add tag",
    input: "tag",
    pick: "all",
    line: (v, pv) =>
      `${v && pv.skipped ? `${pv.skipped} already tagged · ` : ""}No new version`,
  },
  untag: {
    title: (n) => `Remove a tag from ${plural(n, "scenario", "scenarios")}`,
    verb: "Remove tag",
    input: "tag",
    pick: "onRows",
    line: (v, pv) =>
      v
        ? `${pv.skipped ? `${pv.skipped} untagged · ` : ""}No new version`
        : "Pick a tag · no new version",
  },
  group: {
    title: (n) => `Add ${plural(n, "scenario", "scenarios")} to a suite`,
    verb: "Add to suite",
    input: "group",
    pick: "all",
    line: (v, pv) =>
      v
        ? `${pv.skipped ? `${pv.skipped} already in it · ` : ""}${pv.isNew ? "New suite v1" : `Suite becomes v${pv.nextVersion}`}`
        : "Pinned at their current revisions",
  },
  ungroup: {
    title: (n) => `Remove ${plural(n, "scenario", "scenarios")} from a suite`,
    verb: "Remove from suite",
    input: "group",
    pick: "onRows",
    line: (v, pv) =>
      v
        ? `${pv.skipped ? `${pv.skipped} not in it · ` : ""}Suite becomes v${pv.nextVersion}`
        : "Pick a suite · scenarios stay in the environment",
  },
  duplicate: {
    title: (n) => `Duplicate ${plural(n, "scenario", "scenarios")}?`,
    verb: "Duplicate",
    line: () =>
      "Copies are new drafts",
  },
  validate: {
    title: (n) => `Validate ${plural(n, "scenario", "scenarios")}?`,
    verb: "Validate",
    line: () =>
      "Readiness, solution, negative controls",
  },
  archive: {
    title: (n) => `Archive ${plural(n, "scenario", "scenarios")}?`,
    verb: "Archive",
    line: () => "Out of new runs · kept in history",
  },
  promote: {
    title: (n) =>
      `Promote ${plural(n, "scenario", "scenarios")} to regression?`,
    verb: "Promote",
    line: () =>
      "Freezes each case and its checks · must-pass",
  },
  export: {
    title: (n) => `Export ${plural(n, "scenario", "scenarios")}?`,
    verb: "Export",
    line: () =>
      "Definitions, tags, citations",
  },
};

const CLI_OF = {
  tag: (ids, v) => scenarioCli.tag(ids, v),
  untag: (ids, v) => scenarioCli.untag(ids, v),
  group: (ids, v) => scenarioCli.group(ids, v),
  ungroup: (ids, v) => scenarioCli.ungroup(ids, v),
  validate: (ids) => scenarioCli.validate(ids),
  promote: (ids) => scenarioCli.promote(ids),
};

/**
 * One bulk operation on an exact selection (roadmap scenarios.md: "the
 * confirmation shows the exact count and exclusions"). Tag and suite changes
 * say how many it touches and how many are left out.
 */
export function BulkOrgDialog({
  kind,
  ids,
  rows = [],
  excluded = 0,
  envState,
  env,
  onClose,
  onConfirm,
}) {
  const [value, setValue] = useState("");
  if (!kind) return null;
  const b = BULK[kind];
  const n = ids.length;
  const org = !!b.input;
  const v = value.trim();
  const pv = org ? bulkOrgPreviewOf(kind, rows, v, envState) : null;
  const tagsOn = new Set(rows.flatMap((r) => r.tagIds || []));
  const options =
    b.input === "tag"
      ? b.pick === "onRows"
        ? tagsOf(envState)
            .filter((t) => tagsOn.has(t.id))
            .map((t) => t.name)
        : [
            ...new Set([
              ...tagsOf(envState).map((t) => t.name),
              ...SUGGESTED_TAGS,
            ]),
          ]
      : b.input === "group"
        ? groupsOf(envState)
            .filter(
              (g) => b.pick === "all" || rows.some((r) => g.ids.includes(r.id)),
            )
            .map((g) => g.name)
        : [];
  const known = options.some((o) => o.toLowerCase() === v.toLowerCase());
  const pickOnly = b.pick === "onRows";
  const noop = org && !!v && pv.affected === 0;
  const cli =
    kind === "export"
      ? scenarioCli.export(env)
      : (CLI_OF[kind] || ((x) => scenarioCli.duplicate(x[0])))(ids, v);
  return (
    <ConfirmDialog
      open
      onClose={onClose}
      title={b.title(n)}
      content={
        <Stack spacing={1.25}>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {`${b.line(v, pv)}${excluded ? ` · ${excluded} left out` : ""}`}
          </Typography>
          {org && (
            <Autocomplete
              freeSolo={!pickOnly}
              size="small"
              options={options}
              inputValue={value}
              onInputChange={(_, x) => setValue(x)}
              noOptionsText={
                kind === "untag"
                  ? "None of these has a tag"
                  : "None of these is in a suite"
              }
              renderInput={(p) => (
                <TextField
                  {...p}
                  autoFocus
                  placeholder={
                    b.input === "tag"
                      ? pickOnly
                        ? "Pick a tag"
                        : "risk=duplicate"
                      : pickOnly
                        ? "Pick a suite"
                        : "Refund release gate or release/refunds"
                  }
                />
              )}
            />
          )}
          {noop && (
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              Nothing to change
            </Typography>
          )}
          <Box>
            <CopyCommandButton command={cli} />
          </Box>
        </Stack>
      }
      action={
        <Button
          size="small"
          variant="contained"
          color={kind === "archive" ? "error" : "primary"}
          disabled={org && (!v || noop || (pickOnly && !known))}
          onClick={() => onConfirm(kind, v)}
        >
          {`${b.verb} · ${fmt(org ? pv.affected : n)}`}
        </Button>
      }
    />
  );
}

BulkOrgDialog.propTypes = {
  kind: PropTypes.string,
  ids: PropTypes.array,
  rows: PropTypes.array,
  excluded: PropTypes.number,
  envState: PropTypes.object,
  env: PropTypes.object,
  onClose: PropTypes.func,
  onConfirm: PropTypes.func,
};
