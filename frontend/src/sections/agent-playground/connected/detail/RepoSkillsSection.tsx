import { useMemo, useState } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import { useCodeTree } from "src/api/agents/agentDetail";
import { useArchiveSkillFiles } from "src/api/agents/archiveSkillFiles";
import ImportSkillsDialog from "src/sections/skills/library/ImportSkillsDialog";
import { Card, LineSkeleton, Pill } from "./bits";
import { MONO } from "./format";
import {
  buildGithubImportSource,
  extractRepoSkillFolders,
  selectRepoSkillFiles,
  type AgentSourceSnapshot,
  type ArchiveSkillSkippedFile,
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

  const useArchiveImport =
    importFolder !== null && !importSeed && Boolean(versionId);

  const archiveSelection = useMemo(
    () =>
      useArchiveImport
        ? selectRepoSkillFiles(
            (tree.data?.files || []) as CodeTreeFileEntry[],
            importFolder,
          )
        : null,
    [useArchiveImport, tree.data, importFolder],
  );

  const archiveFilesQuery = useArchiveSkillFiles(
    agentId,
    versionId,
    importFolder ?? "",
    archiveSelection?.entries ?? [],
    {
      enabled:
        useArchiveImport && Boolean(archiveSelection?.entries.length),
    },
  );

  const uploadSeed = useMemo(() => {
    if (!useArchiveImport || importFolder === null) return undefined;
    const sourceLabel = importFolder || "Repository root";
    const skipped: ArchiveSkillSkippedFile[] = [
      ...(archiveSelection?.skipped ?? []),
      ...(archiveFilesQuery.data?.skipped ?? []),
    ];
    if (tree.data?.truncated) {
      skipped.push({
        path: sourceLabel,
        reason:
          "Archive file listing was truncated; some supporting files may be omitted.",
      });
    }
    const hasEntries = Boolean(archiveSelection?.entries.length);
    const loadingArchive =
      hasEntries &&
      (archiveFilesQuery.isPending ||
        (archiveFilesQuery.isFetching && !archiveFilesQuery.data));
    const error = !hasEntries
      ? "No readable SKILL.md file was found in this folder."
      : !loadingArchive && archiveFilesQuery.isError
        ? "Couldn't load this skill's files from the uploaded agent archive."
        : null;
    return {
      sourceLabel,
      files: archiveFilesQuery.data?.files ?? [],
      skipped,
      isLoading: loadingArchive,
      error,
      onRetry: hasEntries ? () => archiveFilesQuery.refetch() : undefined,
    };
  }, [
    useArchiveImport,
    importFolder,
    archiveSelection,
    archiveFilesQuery,
    tree.data?.truncated,
  ]);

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
          <Stack spacing={1} sx={{ px: 2, py: 1.5 }}>
            <LineSkeleton sx={{}} width={180} />
            <LineSkeleton sx={{}} width={260} />
          </Stack>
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
          initialUploadSeed={uploadSeed}
        />
      )}
    </>
  );
}
