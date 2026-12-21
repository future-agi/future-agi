import { useMemo, useState } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import { useCodeTree } from "src/api/agents/agentDetail";
import ImportSkillsDialog from "src/sections/skills/library/ImportSkillsDialog";
import { StockDensity } from "src/theme/stock-density";
import { Card, LineSkeleton, Pill } from "./bits";
import { MONO } from "./format";
import {
  buildGithubImportSource,
  extractRepoSkillFolders,
  type AgentSourceSnapshot,
  type CodeTreeFileEntry,
} from "./agentSkillsUtils";

export interface RepoSkillsSectionProps {
  agentId: string;
  versionId: string | null;
  versionSource?: AgentSourceSnapshot | null;
  canEdit: boolean;
}

export default function RepoSkillsSection({
  agentId,
  versionId,
  versionSource,
  canEdit,
}: RepoSkillsSectionProps) {
  const tree = useCodeTree(agentId, versionId, {
    enabled: Boolean(versionId),
    retry: false,
    errorHandled: true,
  });
  const [importFolder, setImportFolder] = useState<string | null>(null);

  const repoSkills = useMemo(
    () =>
      extractRepoSkillFolders((tree.data?.files || []) as CodeTreeFileEntry[]),
    [tree.data],
  );

  const importSeed = useMemo(
    () =>
      importFolder !== null
        ? buildGithubImportSource(versionSource, importFolder)
        : undefined,
    [versionSource, importFolder],
  );

  const initialTab = importSeed ? "github" : "upload";

  return (
    <>
      <Card
        title={
          <Stack direction="row" spacing={1} alignItems="center">
            <span>Repository skills</span>
            {!tree.isLoading && <Pill>{repoSkills.length}</Pill>}
          </Stack>
        }
      >
        {tree.isLoading && (
          <StockDensity>
            <Stack spacing={1} sx={{ px: 2, py: 1.5 }}>
              <LineSkeleton sx={{}} width={180} />
              <LineSkeleton sx={{}} width={260} />
            </Stack>
          </StockDensity>
        )}

        {!tree.isLoading && tree.isError && (
          <Typography
            sx={{ px: 2, py: 1.5, typography: "s2", color: "text.secondary" }}
          >
            Repository files are temporarily unavailable.
          </Typography>
        )}

        {!tree.isLoading && !tree.isError && repoSkills.length === 0 && (
          <Box sx={{ px: 2, py: 1.5 }}>
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              No SKILL.md folders found in this version&apos;s code.
            </Typography>
          </Box>
        )}

        {!tree.isLoading && !tree.isError && repoSkills.length > 0 && (
          <Stack
            divider={
              <Box sx={{ borderTop: "1px solid", borderColor: "divider" }} />
            }
          >
            {repoSkills.map((item) => (
              <Stack
                key={item.key}
                direction={{ xs: "column", sm: "row" }}
                alignItems={{ xs: "flex-start", sm: "center" }}
                justifyContent="space-between"
                spacing={1.5}
                sx={{ px: 2, py: 1.25 }}
              >
                <Stack spacing={0.25} sx={{ minWidth: 0 }}>
                  <Typography sx={{ typography: "s1", fontWeight: 500 }} noWrap>
                    {item.name}
                  </Typography>
                  <Typography
                    sx={{
                      typography: "s3",
                      color: "text.secondary",
                      fontFamily: MONO,
                    }}
                    noWrap
                  >
                    {item.skillMdPath}
                  </Typography>
                </Stack>
                {canEdit && (
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={() => setImportFolder(item.folder)}
                    sx={{ flexShrink: 0 }}
                  >
                    Add to library
                  </Button>
                )}
              </Stack>
            ))}
          </Stack>
        )}
      </Card>

      {canEdit && importFolder !== null && (
        <ImportSkillsDialog
          open
          onClose={() => setImportFolder(null)}
          initialTab={initialTab}
          initialGithubSource={importSeed}
        />
      )}
    </>
  );
}
