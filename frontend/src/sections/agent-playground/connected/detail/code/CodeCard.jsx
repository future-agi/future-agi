import PropTypes from "prop-types";
import React, { useEffect, useMemo, useRef } from "react";
import { useSearchParams } from "react-router-dom";
import { Box, Button, Stack, Typography } from "@mui/material";
import {
  useCodeChanges,
  useCodeFile,
  useCodeTree,
} from "src/api/agents/agentDetail";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { Card, LineSkeleton } from "../bits";
import { MONO } from "../format";
import FileDiff from "./FileDiff";
import FileTree from "./FileTree";
import FileViewer from "./FileViewer";
import { MIN_CODE_HEIGHT } from "./editorOptions";

const TEMPLATE = "minmax(180px, 260px) minmax(0, 1fr)";
const AGENT_CODE_SUBTITLE =
  "The agent's own source files stored for this version.";

/**
 * The files of a version, a viewer, and the diff against the previous
 * version. `?file=` names the open file and `?diff=1` turns the diff on, so a
 * link lands on the same view.
 */
export default function CodeCard({ agentId, versionId, versionLabel }) {
  const [params, setParams] = useSearchParams();
  const selected = params.get("file") || "";
  const diffOn = params.get("diff") === "1";
  const tree = useCodeTree(agentId, versionId);
  const cardRef = useRef(null);
  const arrivedWithFile = useRef(Boolean(selected));
  useEffect(() => {
    if (!arrivedWithFile.current || !tree.data) return undefined;
    arrivedWithFile.current = false;
    const scroll = () => cardRef.current?.scrollIntoView?.({ block: "start" });
    scroll();
    const settled = setTimeout(scroll, 600);
    return () => clearTimeout(settled);
  }, [tree.data]);
  const changes = useCodeChanges(agentId, versionId);
  const againstId = changes.data?.against || null;
  const showDiff = diffOn && Boolean(againstId);
  const file = useCodeFile(agentId, versionId, showDiff ? "" : selected);
  const changedBy = useMemo(
    () =>
      Object.fromEntries(
        (changes.data?.files ?? []).map((one) => [one.path, one.status]),
      ),
    [changes.data],
  );
  const treeFiles = useMemo(() => {
    const files = tree.data?.files ?? [];
    const present = new Set(files.map((one) => one.path));
    const removed = (changes.data?.files ?? [])
      .filter((one) => one.status === "removed" && !present.has(one.path))
      .map((one) => ({ path: one.path, size: 0, kind: "text" }));
    return removed.length
      ? [...files, ...removed].sort((a, b) => a.path.localeCompare(b.path))
      : files;
  }, [tree.data, changes.data]);

  const set = (next) => {
    const copy = new URLSearchParams(params);
    Object.entries(next).forEach(([key, value]) => {
      if (value) copy.set(key, value);
      else copy.delete(key);
    });
    setParams(copy, { replace: true });
  };

  if (tree.isLoading) {
    return (
      <Card title="Agent code" subtitle={AGENT_CODE_SUBTITLE}>
        <Box sx={{ px: 2, py: 1.5 }}>
          <LineSkeleton width={160} />
        </Box>
      </Card>
    );
  }
  if (tree.isError) {
    return (
      <Card title="Agent code" subtitle={AGENT_CODE_SUBTITLE}>
        <Typography
          sx={{ px: 2, py: 1.5, typography: "s2", color: "text.secondary" }}
        >
          {tree.error?.message || "Code is temporarily unavailable"}
        </Typography>
      </Card>
    );
  }
  if (!tree.data) {
    return (
      <Card title="Agent code" subtitle={AGENT_CODE_SUBTITLE}>
        <Typography
          sx={{ px: 2, py: 1.5, typography: "s2", color: "text.secondary" }}
          data-testid="code-empty"
        >
          No code is stored for this version.
        </Typography>
      </Card>
    );
  }

  const count = tree.data.files.length;
  const changedCount = Object.keys(changedBy).length;
  return (
    <Box ref={cardRef} sx={{ scrollMarginTop: 8, minWidth: 0 }}>
      <Card
        title={`Agent code · ${count} file${count === 1 ? "" : "s"} · ${versionLabel}`}
        subtitle={AGENT_CODE_SUBTITLE}
        action={
          <Stack direction="row" alignItems="center" spacing={1}>
            {changes.data?.against && (
              <Typography
                sx={{ typography: "s2", color: "text.secondary" }}
                data-testid="code-changed-count"
              >
                {changedCount
                  ? `${changedCount} changed since the previous version`
                  : "No change since the previous version"}
              </Typography>
            )}
            {changes.data?.against && (
              <Button
                size="small"
                variant={diffOn ? "contained" : "outlined"}
                color={diffOn ? "primary" : "inherit"}
                onClick={() => set({ diff: diffOn ? "" : "1" })}
                aria-pressed={diffOn}
              >
                Diff vs previous
              </Button>
            )}
          </Stack>
        }
      >
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: TEMPLATE,
            minHeight: MIN_CODE_HEIGHT,
          }}
        >
          <Box
            sx={{
              position: "relative",
              borderRight: "1px solid",
              borderColor: "divider",
            }}
          >
            <Box
              sx={{ position: "absolute", inset: 0, overflowY: "auto", p: 1 }}
            >
              <FileTree
                files={treeFiles}
                subfolder={tree.data.subfolder}
                selected={selected}
                changes={changedBy}
                onSelect={(path) => set({ file: path })}
              />
            </Box>
          </Box>
          <Box sx={{ minWidth: 0, display: "flex", flexDirection: "column" }}>
            {selected && (
              <Stack
                direction="row"
                alignItems="center"
                spacing={1}
                sx={{
                  px: 2,
                  py: 0.75,
                  borderBottom: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Typography
                  noWrap
                  sx={{ typography: "s2", fontFamily: MONO }}
                  data-testid="code-path"
                >
                  {selected}
                </Typography>
                {changedBy[selected] && (
                  <Typography
                    sx={{ typography: "s2", color: "text.secondary" }}
                    data-testid="code-changed-chip"
                  >
                    {`${changedBy[selected]} in ${versionLabel}`}
                  </Typography>
                )}
              </Stack>
            )}
            <Box sx={{ flex: 1 }}>
              {showDiff && selected ? (
                <FileDiff
                  agentId={agentId}
                  versionId={versionId}
                  againstId={againstId}
                  path={selected}
                />
              ) : selected && file.isError ? (
                <Typography
                  sx={{ p: 2, typography: "s2", color: "text.secondary" }}
                  data-testid="file-viewer-error"
                >
                  {`Couldn't load this file: ${errorMessage(file.error, "the request failed.")}`}
                </Typography>
              ) : selected &&
                !file.isPending &&
                !file.isLoading &&
                !file.data ? (
                <Typography
                  sx={{ p: 2, typography: "s2", color: "text.secondary" }}
                  data-testid="file-viewer-missing"
                >
                  This file is not in this version.
                </Typography>
              ) : (
                <FileViewer
                  file={selected ? file.data : null}
                  loading={!!selected && file.isLoading}
                />
              )}
            </Box>
          </Box>
        </Box>
      </Card>
    </Box>
  );
}

CodeCard.propTypes = {
  agentId: PropTypes.string.isRequired,
  versionId: PropTypes.string.isRequired,
  versionLabel: PropTypes.string.isRequired,
};
