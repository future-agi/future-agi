import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { agentKeys } from "./agentKeys";

export interface ArchiveSkillEntry {
  sourcePath: string;
  relativePath: string;
}

export interface ArchiveSkillSkipped {
  path: string;
  reason: string;
}

export interface ArchiveSkillFilesResult {
  files: File[];
  skipped: ArchiveSkillSkipped[];
}

interface CodeFilePayload {
  path?: string;
  kind?: "text" | "binary" | "too_large";
  content?: string;
}

const ARCHIVE_SKILL_FETCH_CONCURRENCY = 6;

const makeSeededFile = (content: string, relativePath: string): File => {
  const name = relativePath.split("/").pop() || "SKILL.md";
  const file = new File([content], name, { type: "text/plain" });
  Object.defineProperty(file, "path", {
    value: relativePath,
    configurable: true,
  });
  return file;
};

const readCodeFile = async (
  agentId: string,
  versionId: string,
  path: string,
  signal?: AbortSignal,
): Promise<CodeFilePayload | null> => {
  try {
    const response = await axios.get(
      endpoints.agentDefinitions.codeFile(agentId, versionId),
      { params: { path }, signal },
    );
    return (response.data ?? null) as CodeFilePayload | null;
  } catch (error: unknown) {
    const status =
      (error as { statusCode?: number; response?: { status?: number } })
        ?.statusCode ??
      (error as { response?: { status?: number } })?.response?.status;
    if (status === 404) return null;
    throw error;
  }
};

/**
 * Fetches a skill folder's text files from an agent version's stored code
 * archive and builds `File` objects preserving relative paths for
 * `ImportSkillsDialog`.
 */
export function useArchiveSkillFiles(
  agentId: string | null | undefined,
  versionId: string | null | undefined,
  folder: string,
  entries: readonly ArchiveSkillEntry[],
  { enabled = true }: { enabled?: boolean } = {},
) {
  return useQuery<ArchiveSkillFilesResult>({
    queryKey: agentKeys.codeSkillFiles(agentId, versionId, folder, entries),
    queryFn: async ({ signal }) => {
      const results: Array<{
        entry: ArchiveSkillEntry;
        data: CodeFilePayload | null;
      }> = new Array(entries.length);
      let cursor = 0;
      const workerCount = Math.min(
        ARCHIVE_SKILL_FETCH_CONCURRENCY,
        entries.length,
      );
      const runWorker = async () => {
        while (cursor < entries.length) {
          const index = cursor;
          cursor += 1;
          const entry = entries[index];
          const data = await readCodeFile(
            agentId as string,
            versionId as string,
            entry.sourcePath,
            signal,
          );
          results[index] = { entry, data };
        }
      };
      await Promise.all(Array.from({ length: workerCount }, runWorker));

      const files: File[] = [];
      const skipped: ArchiveSkillSkipped[] = [];
      for (const item of results) {
        if (!item?.data) continue;
        const { entry, data } = item;
        if (data.kind === "text" && typeof data.content === "string") {
          files.push(makeSeededFile(data.content, entry.relativePath));
        } else if (data.kind === "binary") {
          skipped.push({
            path: entry.sourcePath,
            reason: "Binary files can't be imported as skills.",
          });
        } else if (data.kind === "too_large") {
          skipped.push({
            path: entry.sourcePath,
            reason: "File exceeds the maximum readable size.",
          });
        }
      }

      const hasSkillMd = files.some((file) => {
        const rel =
          (file as File & { path?: string }).path || file.name;
        return rel === "SKILL.md" || rel.endsWith("/SKILL.md");
      });
      if (!hasSkillMd) {
        throw new Error(
          "Could not load SKILL.md from the uploaded agent archive.",
        );
      }

      return { files, skipped };
    },
    enabled: Boolean(agentId && versionId && entries.length > 0 && enabled),
    staleTime: Infinity,
    retry: false,
    meta: { errorHandled: true },
  });
}
