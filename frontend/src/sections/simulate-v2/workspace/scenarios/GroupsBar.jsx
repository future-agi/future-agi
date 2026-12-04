import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  IconButton,
  MenuItem,
  Popover,
  Select,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { ConfirmDialog } from "src/components/custom-dialog";
import CopyCommandButton from "../../components/CopyCommandButton";
import {
  folderOf,
  groupRunPlanOf,
  newerThanSuiteOf,
  suiteDiffOf,
  suiteVersionOf,
  suiteVersionsOf,
} from "../../_mock/scenarioOrg";

/* Light tabs, not boxes: only the open group is shaded. */
const pill = (on) => ({
  px: 1,
  height: 24,
  borderRadius: "6px",
  bgcolor: on ? "action.selected" : "transparent",
  typography: "s3",
  fontWeight: 400,
  color: on ? "text.primary" : "text.secondary",
  gap: 0.5,
  flexShrink: 0,
  "&:hover": { bgcolor: "action.hover", color: "text.primary" },
});

/**
 * Groups as playlists (roadmap scenarios.md "Pack or group"): every group
 * the environment has, one click to show only its scenarios, and Run this
 * group — which resolves the scenarios that can run now and lists the ones
 * sitting out, with why, instead of dropping them. A scenario in two groups
 * is still one scenario.
 */
export default function GroupsBar({
  groups,
  rows,
  stateOf,
  total,
  active,
  onPick,
  onCreate,
  onRun,
  onUpdate,
  onRename,
  selectedCount = 0,
  /* Scenarios a search or filter shows, when nothing is selected. */
  filteredCount = 0,
  readOnly = false,
  repeats = 3,
  envId,
}) {
  const [newAnchor, setNewAnchor] = useState(null);
  const [name, setName] = useState("");
  const [confirm, setConfirm] = useState(null);
  const [renameAnchor, setRenameAnchor] = useState(null);
  const [renameTo, setRenameTo] = useState("");
  const [cmpAnchor, setCmpAnchor] = useState(null);
  const [cmpFrom, setCmpFrom] = useState(null);
  const current = groups.find((g) => g.name === active) || null;
  const plan = confirm ? groupRunPlanOf(confirm, rows, stateOf) : null;
  /* Members edited since the suite was saved — it still runs the saved ones. */
  const newer = current ? newerThanSuiteOf(current, rows) : [];

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.75}
      sx={{ mb: 1.25, flexWrap: "wrap", rowGap: 0.75 }}
    >
      <Typography sx={{ typography: "s3", color: "text.tertiary", mr: 0.25 }}>
        Suites
      </Typography>
      <ButtonBase onClick={() => onPick(null)} sx={pill(!current)}>
        All scenarios
        <Box component="span" sx={{ color: "text.tertiary" }}>
          {total}
        </Box>
      </ButtonBase>
      {groups.map((g) => (
        <ButtonBase
          key={g.id}
          onClick={() => onPick(current?.id === g.id ? null : g.name)}
          sx={pill(current?.id === g.id)}
        >
          <Iconify
            icon="solar:folder-2-linear"
            width={14}
            sx={{ color: "text.secondary" }}
          />
          {folderOf(g.name).folder && (
            <Box component="span" sx={{ color: "text.tertiary" }}>
              {`${folderOf(g.name).folder} /`}
            </Box>
          )}
          {folderOf(g.name).leaf}
          <Box component="span" sx={{ color: "text.tertiary" }}>
            {g.ids.length}
          </Box>
        </ButtonBase>
      ))}
      {!readOnly && (
        <Button
          size="small"
          variant="outlined"
          onClick={(e) => setNewAnchor(e.currentTarget)}
          startIcon={<Iconify icon="mingcute:add-line" width={14} />}
          sx={{
            height: 24,
            px: 1,
            typography: "s3",
            color: "text.primary",
            borderColor: "divider",
            flexShrink: 0,
            "& .MuiButton-startIcon": { mr: 0.5 },
          }}
        >
          {!selectedCount && filteredCount
            ? `Save ${filteredCount} as suite`
            : "New suite"}
        </Button>
      )}
      <Box flex={1} />
      {current && newer.length > 0 && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          sx={{ flexShrink: 0 }}
        >
          <Tooltip arrow title="Edited since the suite was saved">
            <Typography sx={{ typography: "s3", color: "status.warning.fg" }}>
              {`~${newer.length} edited`}
            </Typography>
          </Tooltip>
          {onUpdate && !readOnly && (
            <Button
              size="small"
              variant="outlined"
              onClick={() => onUpdate(current)}
              sx={{ color: "text.primary", borderColor: "divider" }}
            >
              Update suite
            </Button>
          )}
        </Stack>
      )}
      {current && (
        <Button
          size="small"
          variant="outlined"
          onClick={(e) => {
            setCmpFrom(suiteVersionsOf(current)[0] ?? null);
            setCmpAnchor(e.currentTarget);
          }}
          sx={{ color: "text.primary", borderColor: "divider", flexShrink: 0 }}
        >
          Compare versions
        </Button>
      )}
      {current && onRename && !readOnly && (
        <Tooltip arrow title="Rename suite">
          <IconButton
            size="small"
            aria-label="Rename suite"
            onClick={(e) => {
              setRenameTo(current.name);
              setRenameAnchor(e.currentTarget);
            }}
          >
            <Iconify
              icon="solar:pen-linear"
              width={16}
              sx={{ color: "text.tertiary" }}
            />
          </IconButton>
        </Tooltip>
      )}
      {current && (
        <Button
          size="small"
          variant="outlined"
          disabled={readOnly || !current.ids.length}
          onClick={() => setConfirm(current)}
          startIcon={<Iconify icon="solar:play-bold" width={14} />}
          sx={{ color: "text.primary", borderColor: "divider", flexShrink: 0 }}
        >
          {`Run ${current.name}`}
        </Button>
      )}

      <Popover
        open={!!newAnchor}
        anchorEl={newAnchor}
        onClose={() => setNewAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        slotProps={{ paper: { sx: { p: 1.5, width: 300, mt: 0.5 } } }}
      >
        <Typography sx={{ typography: "s2", fontWeight: 600, mb: 0.75 }}>
          New suite
        </Typography>
        <TextField
          size="small"
          autoFocus
          fullWidth
          placeholder="Refund release gate"
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}>
          {selectedCount
            ? `From the ${selectedCount} selected`
            : filteredCount
              ? `Saves the ${filteredCount} shown · later matches don't join`
              : "Starts empty · add from Organise"}
        </Typography>
        <Stack
          direction="row"
          justifyContent="flex-end"
          spacing={1}
          sx={{ mt: 1.25 }}
        >
          <Button
            size="small"
            onClick={() => setNewAnchor(null)}
            sx={{ color: "text.secondary" }}
          >
            Cancel
          </Button>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!name.trim()}
            onClick={() => {
              onCreate(name.trim());
              setName("");
              setNewAnchor(null);
            }}
          >
            Create suite
          </Button>
        </Stack>
      </Popover>

      <Popover
        open={!!renameAnchor}
        anchorEl={renameAnchor}
        onClose={() => setRenameAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ paper: { sx: { p: 1.5, width: 300, mt: 0.5 } } }}
      >
        <Typography sx={{ typography: "s2", fontWeight: 600, mb: 0.75 }}>
          Rename suite
        </Typography>
        <TextField
          size="small"
          autoFocus
          fullWidth
          value={renameTo}
          onChange={(e) => setRenameTo(e.target.value)}
        />
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}>
          A slash groups it, like release/refunds
        </Typography>
        <Stack
          direction="row"
          justifyContent="flex-end"
          spacing={1}
          sx={{ mt: 1.25 }}
        >
          <Button
            size="small"
            onClick={() => setRenameAnchor(null)}
            sx={{ color: "text.secondary" }}
          >
            Cancel
          </Button>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={
              !renameTo.trim() ||
              renameTo.trim() === current?.name ||
              groups.some(
                (g) =>
                  g.id !== current?.id &&
                  g.name.toLowerCase() === renameTo.trim().toLowerCase(),
              )
            }
            onClick={() => {
              onRename(current, renameTo.trim());
              setRenameAnchor(null);
            }}
          >
            Rename
          </Button>
        </Stack>
      </Popover>

      <CompareVersions
        anchor={cmpAnchor}
        onClose={() => setCmpAnchor(null)}
        group={current}
        rows={rows}
        from={cmpFrom}
        onFrom={setCmpFrom}
        newer={newer}
        onUpdate={onUpdate}
        readOnly={readOnly}
      />

      {plan && (
        <ConfirmDialog
          open
          onClose={() => setConfirm(null)}
          PaperProps={{ sx: { maxWidth: 560 } }}
          title={`Run ${confirm.name}?`}
          content={
            <Stack spacing={1.25}>
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                {`${plan.run.length} of ${confirm.ids.length} run, ${repeats}× each · fixed at start`}
              </Typography>
              {plan.left.length > 0 && (
                <Box>
                  <Typography
                    sx={{ typography: "s3", fontWeight: 600, mb: 0.5 }}
                  >{`Not running · ${plan.left.length}`}</Typography>
                  <Box
                    sx={{
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: 1,
                    }}
                  >
                    {plan.left.map((l) => (
                      <Stack
                        key={l.id}
                        direction="row"
                        spacing={1.5}
                        sx={{
                          px: 1.25,
                          py: 0.75,
                          "& + &": {
                            borderTop: "1px solid",
                            borderColor: "divider",
                          },
                        }}
                      >
                        <Typography
                          noWrap
                          sx={{ typography: "s3", flex: 1, minWidth: 0 }}
                        >
                          {l.title}
                        </Typography>
                        <Typography
                          sx={{
                            typography: "s3",
                            color: "text.tertiary",
                            flexShrink: 0,
                            maxWidth: 260,
                          }}
                        >
                          {l.why}
                        </Typography>
                      </Stack>
                    ))}
                  </Box>
                </Box>
              )}
              <Box>
                <CopyCommandButton
                  command={`fi sim run --env ${envId || "<env>"} --suite "${confirm.name}" --trials ${repeats}`}
                />
              </Box>
            </Stack>
          }
          action={
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={!plan.run.length}
              onClick={() => {
                const ids = plan.run;
                setConfirm(null);
                onRun(ids);
              }}
            >
              {`Run ${plan.run.length}`}
            </Button>
          }
        />
      )}
    </Stack>
  );
}

const MARK = {
  added: { ch: "+", color: "status.success.fg", word: "added" },
  removed: { ch: "−", color: "status.danger.fg", word: "removed" },
  edited: { ch: "~", color: "status.warning.fg", word: "edited" },
};

/* A suite now against one of its earlier versions, as a diff: + joined,
   − left, ~ pinned at a newer revision. */
function CompareVersions({
  anchor,
  onClose,
  group,
  rows,
  from,
  onFrom,
  newer,
  onUpdate,
  readOnly,
}) {
  const versions = suiteVersionsOf(group);
  const diff = group && from != null ? suiteDiffOf(group, rows, from) : null;
  const list = diff
    ? [
        ...diff.added.map((x) => ({ ...x, kind: "added", change: "" })),
        ...diff.removed.map((x) => ({
          ...x,
          kind: "removed",
          change: "",
        })),
        ...diff.newer.map((x) => ({
          ...x,
          kind: "edited",
          change: x.was && x.now ? `${x.was} → ${x.now}` : "newer",
        })),
      ]
    : [];
  const num = (color, ch, n) => (
    <Box
      component="span"
      sx={{ color: n ? color : "text.disabled", fontWeight: 600 }}
    >{`${ch}${n}`}</Box>
  );
  return (
    <Popover
      open={!!anchor}
      anchorEl={anchor}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
      slotProps={{ paper: { sx: { width: 440, mt: 0.5 } } }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        sx={{ px: 1.5, pt: 1.25, pb: 0.75 }}
      >
        <Typography noWrap sx={{ typography: "s2", fontWeight: 600 }}>
          {group?.name || "Compare versions"}
        </Typography>
        <Typography
          sx={{ typography: "s3", color: "text.secondary", flexShrink: 0 }}
        >
          {`v${suiteVersionOf(group)} vs`}
        </Typography>
        {versions.length > 0 && (
          <Select
            size="small"
            value={from ?? ""}
            onChange={(e) => onFrom(e.target.value)}
            sx={{ typography: "s3", height: 24, flexShrink: 0 }}
          >
            {versions.map((v) => (
              <MenuItem key={v} value={v} sx={{ typography: "s3" }}>
                {`v${v}`}
              </MenuItem>
            ))}
          </Select>
        )}
        <Box flex={1} />
        <IconButton size="small" onClick={onClose} aria-label="Close">
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      </Stack>
      {!versions.length ? (
        <Typography
          sx={{ typography: "s3", color: "text.tertiary", px: 1.5, pb: 1.5 }}
        >
          First version · nothing to compare
        </Typography>
      ) : (
        diff && (
          <>
            <Stack
              direction="row"
              spacing={1.5}
              sx={{
                px: 1.5,
                pb: 0.75,
                typography: "s3",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {num("status.success.fg", "+", diff.added.length)}
              {num("status.danger.fg", "−", diff.removed.length)}
              {num("status.warning.fg", "~", diff.newer.length)}
            </Stack>
            <Box sx={{ maxHeight: 320, overflowY: "auto" }}>
              {list.length === 0 && (
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    px: 1.5,
                    py: 1,
                    borderTop: "1px solid",
                    borderColor: "divider",
                  }}
                >
                  No changes
                </Typography>
              )}
              {list.map((x) => {
                const m = MARK[x.kind];
                return (
                  <Stack
                    key={`${x.kind}-${x.id}`}
                    direction="row"
                    alignItems="center"
                    spacing={1}
                    sx={{
                      height: 32,
                      px: 1.5,
                      borderTop: "1px solid",
                      borderColor: "divider",
                      typography: "s3",
                    }}
                  >
                    <Box
                      component="span"
                      sx={{
                        width: 12,
                        textAlign: "center",
                        fontWeight: 600,
                        color: m.color,
                        flexShrink: 0,
                      }}
                    >
                      {m.ch}
                    </Box>
                    <Typography
                      noWrap
                      sx={{ typography: "s3", minWidth: 0, flex: 1 }}
                    >
                      {x.title}
                      <Box component="span" sx={{ color: "text.tertiary" }}>
                        {[x.no ? `#${x.no}` : "", x.who].some(Boolean)
                          ? ` · ${[x.no ? `#${x.no}` : "", x.who]
                              .filter(Boolean)
                              .join(" · ")}`
                          : ""}
                      </Box>
                    </Typography>
                    <Box
                      component="span"
                      sx={{
                        color: x.kind === "edited" ? m.color : "text.secondary",
                        fontVariantNumeric: "tabular-nums",
                        flexShrink: 0,
                      }}
                    >
                      {x.change}
                    </Box>
                  </Stack>
                );
              })}
            </Box>
          </>
        )
      )}
      {newer.length > 0 && onUpdate && !readOnly && (
        <Stack
          direction="row"
          justifyContent="flex-end"
          sx={{ px: 1.5, py: 0.75, borderTop: "1px solid", borderColor: "divider" }}
        >
          <Tooltip
            arrow
            title={`Pins the ${newer.length} edited scenarios at their new revisions`}
          >
            <Button
              size="small"
              variant="outlined"
              onClick={() => onUpdate(group)}
              sx={{ color: "text.primary", borderColor: "divider" }}
            >
              {`Update suite · ${newer.length}`}
            </Button>
          </Tooltip>
        </Stack>
      )}
    </Popover>
  );
}

CompareVersions.propTypes = {
  anchor: PropTypes.any,
  onClose: PropTypes.func,
  group: PropTypes.object,
  rows: PropTypes.array,
  from: PropTypes.number,
  onFrom: PropTypes.func,
  newer: PropTypes.array,
  onUpdate: PropTypes.func,
  readOnly: PropTypes.bool,
};

GroupsBar.propTypes = {
  groups: PropTypes.array.isRequired,
  rows: PropTypes.array.isRequired,
  stateOf: PropTypes.func,
  total: PropTypes.number,
  active: PropTypes.string,
  onPick: PropTypes.func.isRequired,
  onCreate: PropTypes.func.isRequired,
  onRun: PropTypes.func.isRequired,
  onUpdate: PropTypes.func,
  onRename: PropTypes.func,
  selectedCount: PropTypes.number,
  filteredCount: PropTypes.number,
  readOnly: PropTypes.bool,
  repeats: PropTypes.number,
  envId: PropTypes.string,
};
