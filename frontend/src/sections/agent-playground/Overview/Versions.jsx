import React, { useCallback, useMemo, useState } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import PropTypes from "prop-types";
import { useScrollEnd } from "src/hooks/use-scroll-end";
import VersionList from "src/components/VersionList/VersionList";
import { useAgentPlaygroundStoreShallow } from "../store";
import { useGetGraphVersions } from "src/api/agent-playground/agent-playground";
import { VERSION_STATUS } from "../utils/constants";
import CompareVersionsDialog from "./CompareVersionsDialog";

const Versions = ({ selectedVersion, onVersionChange }) => {
  const { currentAgent } = useAgentPlaygroundStoreShallow((s) => ({
    currentAgent: s.currentAgent,
  }));

  const { data, isLoading, isFetchingNextPage, fetchNextPage, hasNextPage } =
    useGetGraphVersions(currentAgent?.id);

  const versions = useMemo(
    () =>
      (data?.pages ?? []).flatMap((page) =>
        (page.data?.result?.versions ?? []).map((v) => ({
          id: v.id,
          versionNameDisplay: String(v.version_number),
          version_name_display: String(v.version_number),
          version_number: v.version_number,
          created_at: v.created_at,
          commitMessage: v.commit_message ?? v.commitMessage ?? "",
          commit_message: v.commit_message ?? v.commitMessage ?? "",
          status: v.status,
          isDraft: v.status === VERSION_STATUS.DRAFT,
          base_version: v.base_version ?? null,
        })),
      ),
    [data],
  );

  const fetchNext = useCallback(() => {
    if (hasNextPage && !isFetchingNextPage) {
      fetchNextPage();
    }
  }, [hasNextPage, isFetchingNextPage, fetchNextPage]);

  const scrollContainerRef = useScrollEnd(fetchNext, [fetchNext]);
  const [compareVersion, setCompareVersion] = useState(null);

  const renderVersionExtra = useCallback((v) => {
    if (!v.base_version) return null;
    const baseNumber = v.base_version.version_number;
    return (
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        data-testid={`version-base-${v.id}`}
      >
        <Typography typography="s3" color="text.secondary">
          from v{baseNumber}
        </Typography>
        <Button
          size="small"
          variant="text"
          sx={{ minWidth: 0, px: 0.5, py: 0 }}
          aria-label={`Compare version ${v.version_number} with version ${baseNumber}`}
          data-testid={`version-compare-${v.id}`}
          onClick={(event) => {
            // Inside the row's label: don't select the version.
            event.preventDefault();
            event.stopPropagation();
            setCompareVersion(v);
          }}
        >
          Compare
        </Button>
      </Stack>
    );
  }, []);

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        overflowX: "hidden",
      }}
    >
      <VersionList
        versions={versions}
        selectedVersion={selectedVersion}
        onVersionChange={onVersionChange}
        isLoading={isLoading}
        isFetchingNextVersions={isFetchingNextPage}
        scrollContainerRef={scrollContainerRef}
        renderVersionExtra={renderVersionExtra}
        sx={{
          px: 0,
        }}
      />
      <CompareVersionsDialog
        open={!!compareVersion}
        onClose={() => setCompareVersion(null)}
        graphId={currentAgent?.id}
        agentName={currentAgent?.name}
        version={compareVersion}
      />
    </Box>
  );
};

Versions.propTypes = {
  selectedVersion: PropTypes.string,
  onVersionChange: PropTypes.func,
};

Versions.defaultProps = {
  selectedVersion: null,
  onVersionChange: () => {},
};

export default Versions;
