import ActionReason from "../components/ActionReason";
import ArchiveConfirmContent from "./archiveCopy";
import { useSkillsAccess } from "../utils/access";
import { useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { Box, Button, IconButton, ListItemIcon, Menu, MenuItem } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { archivedSkillsReady, downloadSkillsZip, useArchiveSkill, useSkill } from "src/api/skills";
import { paths } from "src/routes/paths";
import Iconify from "src/components/iconify";
import { ConfirmDialog } from "src/components/custom-dialog";
import { RunInConsoleMenuItem } from "../components/RunInConsole";
import { copyInstallPlan, installShortcut } from "../utils/installShortcut";

export default function SkillRowMenu({ skill }) {
  const navigate = useNavigate();
  const access = useSkillsAccess();
  const { isViewer, canWrite, canAdmin } = access;
  const archive = useArchiveSkill();
  const restoreGate = archivedSkillsReady();
  const canRestore = restoreGate && canAdmin;
  const [anchor, setAnchor] = useState(null);
  const [confirm, setConfirm] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const detail = useSkill(anchor || confirm ? skill.id : undefined);
  const [releaseRevision, setReleaseRevision] = useState(null);
  const canArchive = detail.data?.permissions?.canArchive === true;
  const install = anchor ? installShortcut(skill, access) : {};
  const download = async () => {
    setAnchor(null);
    setDownloading(true);
    try { await downloadSkillsZip({ names: [skill.name], version: skill.latestVersion }); }
    catch (_failure) { enqueueSnackbar("Couldn't download this skill. Try again.", { variant: "error" }); }
    finally { setDownloading(false); }
  };
  const archiveSkill = async () => {
    if (archive.isPending || !canArchive) return;
    try {
      await archive.mutateAsync({ id: skill.id, expectedReleaseRevision: releaseRevision });
      setConfirm(false);
      enqueueSnackbar("Skill archived", { variant: "success" });
    } catch (_failure) { enqueueSnackbar("Couldn't archive this skill. Try again.", { variant: "error" }); }
  };
  return (
    <Box onClick={(event) => event.stopPropagation()}>
      <IconButton size="small" aria-label={`Actions for ${skill.name}`} aria-haspopup="menu" aria-expanded={Boolean(anchor)}
        onClick={(event) => { event.stopPropagation(); setAnchor(event.currentTarget); }}>
        <Iconify icon="solar:menu-dots-bold" sx={{ pointerEvents: "none" }} />
      </IconButton>
      <Menu anchorEl={anchor} open={Boolean(anchor)} onClose={() => setAnchor(null)} onClick={(event) => event.stopPropagation()}>
        <MenuItem onClick={() => { setAnchor(null); navigate(paths.dashboard.skills.detail(skill.id)); }}><ListItemIcon><Iconify icon="solar:arrow-right-up-linear" width={14} /></ListItemIcon>Open</MenuItem>
        <MenuItem aria-describedby={isViewer ? `edit-${skill.id}-reason` : undefined} disabled={!canWrite} onClick={() => { setAnchor(null); navigate(paths.dashboard.skills.edit(skill.id)); }}><ListItemIcon><Iconify icon="solar:pen-linear" width={14} /></ListItemIcon>Edit</MenuItem>
        <RunInConsoleMenuItem skill={skill} onClick={() => setAnchor(null)} />
        <MenuItem aria-describedby={install.reason ? `install-${skill.id}-reason` : undefined} disabled={!install.command} onClick={() => { setAnchor(null); copyInstallPlan(install.command); }}><ListItemIcon><Iconify icon="solar:copy-linear" width={14} /></ListItemIcon>Copy install command</MenuItem>
        <MenuItem disabled={!skill.latestVersion || downloading} onClick={download}><ListItemIcon><Iconify icon="solar:download-linear" width={14} /></ListItemIcon>Download</MenuItem>
        <MenuItem aria-describedby={!canArchive ? `archive-${skill.id}-reason` : undefined} disabled={!canArchive} onClick={() => { setReleaseRevision(detail.data.releaseRevision); setAnchor(null); setConfirm(true); }}><ListItemIcon><Iconify icon="solar:archive-linear" width={14} /></ListItemIcon>Archive</MenuItem>
        <ActionReason id={`install-${skill.id}-reason`} reason={install.reason} />
        {isViewer && <ActionReason id={`edit-${skill.id}-reason`} reason="Viewers can't edit. Ask a workspace admin for edit access." />}
        {!canArchive && <ActionReason id={`archive-${skill.id}-reason`} reason={detail.isPending ? "Checking archive permission…" : "You can't archive this skill. Ask a workspace admin."} />}
      </Menu>
      <ConfirmDialog open={confirm} onClose={() => { if (!archive.isPending) setConfirm(false); }} closeDisabled={archive.isPending}
        title={`Archive ${skill.name}?`} content={<ArchiveConfirmContent labels={skill.labels} restoreGate={restoreGate} canRestore={canRestore} />}
        action={<Button variant="contained" color="error" disabled={archive.isPending || !canArchive} onClick={(event) => { event.stopPropagation(); archiveSkill(); }}>Archive</Button>} />
    </Box>
  );
}

SkillRowMenu.propTypes = { skill: PropTypes.object.isRequired };
