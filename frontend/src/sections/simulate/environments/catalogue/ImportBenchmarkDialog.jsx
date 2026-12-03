import PropTypes from "prop-types";
import { Box, Button, Stack, Typography } from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { useHarnessCatalogue } from "src/api/harness/releases";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { BTN_SX, ROW_BOX_SX, T12, T13 } from "../buildDrawer/drawerStyles";
import InterestAction from "./InterestAction";
import SupportTag from "./SupportTag";
import { formatCardMetaLine } from "./catalogueParams";

/**
 * Dialog listing real public benchmarks from the catalogue API, letting users
 * jump directly into a runnable benchmark, note demand on checks-pending ones,
 * or filter the main Catalogue view to all public benchmarks.
 */
export default function ImportBenchmarkDialog({
  open,
  onClose,
  onUseEntry,
  onRequestInterest,
  onViewAllBenchmarks,
  onImportBenchmark,
  requestingKey = null,
  canEdit = true,
}) {
  const { data, isLoading, error, refetch } = useHarnessCatalogue(
    { source: "public_benchmark" },
    { enabled: open },
  );
  const benchmarks = Array.isArray(data?.results) ? data.results : [];

  const handleViewAll = () => {
    onViewAllBenchmarks();
    onClose();
  };

  return (
    <ModalWrapper
      open={open}
      onClose={onClose}
      title="Public benchmarks"
      subTitle="Public benchmarks pinned to upstream releases. Benchmarks with a verified release can run with your agent."
      actionBtnTitle="View all public benchmarks"
      cancelBtnTitle="Close"
      modalWidth="640px"
      isValid
      onSubmit={handleViewAll}
    >
      <Box sx={{ maxHeight: 380, overflowY: "auto" }}>
        {isLoading ? (
          <ContentSkeleton rows={3} label="Loading public benchmarks" />
        ) : error && !data ? (
          <ErrorState
            title="Couldn't load public benchmarks"
            detail={errorMessage(error)}
            onRetry={() => refetch()}
            sx={{ height: "auto", flexGrow: 0, py: 2 }}
          />
        ) : benchmarks.length === 0 ? (
          <Typography sx={{ ...T13, color: "text.secondary", py: 2 }}>
            No public benchmarks are listed in the catalogue yet.
          </Typography>
        ) : (
          <Stack component="ul" spacing={1} sx={{ listStyle: "none", m: 0, p: 0 }}>
            {benchmarks.map((entry) => {
              const subtitle = [
                entry.source_host,
                entry.release_version,
                formatCardMetaLine(entry),
              ]
                .filter(Boolean)
                .join(" · ");
              const isRequesting = requestingKey === entry.entry_key;
              return (
                <Stack
                  key={entry.entry_key}
                  component="li"
                  direction="row"
                  alignItems="center"
                  spacing={1.5}
                  sx={{ ...ROW_BOX_SX, px: 1.5, py: 1.25 }}
                >
                  <Box flex={1} minWidth={0}>
                    <Stack direction="row" alignItems="center" spacing={1} minWidth={0}>
                      <Typography noWrap sx={{ ...T13, fontWeight: 600 }}>
                        {entry.name}
                      </Typography>
                      <SupportTag
                        status={entry.support_status}
                        label={entry.support_label}
                      />
                    </Stack>
                    {subtitle && (
                      <Typography
                        noWrap
                        sx={{
                          ...T12,
                          color: "text.secondary",
                          mt: 0.25,
                          fontVariantNumeric: "tabular-nums",
                        }}
                      >
                        {subtitle}
                      </Typography>
                    )}
                  </Box>
                  {entry.can_run ? (
                    <Button
                      size="small"
                      variant="contained"
                      color="primary"
                      onClick={() => {
                        onClose();
                        if (onImportBenchmark) onImportBenchmark(entry);
                        else onUseEntry(entry, "start");
                      }}
                      sx={{ ...BTN_SX, flexShrink: 0, whiteSpace: "nowrap" }}
                    >
                      Use with my agent
                    </Button>
                  ) : (
                    <InterestAction
                      entryKey={entry.entry_key}
                      userRequested={Boolean(entry.user_requested)}
                      interestCount={entry.interest_count || 0}
                      canEdit={canEdit}
                      isRequesting={isRequesting}
                      onRequestInterest={onRequestInterest}
                      sx={{ flexShrink: 0 }}
                    />
                  )}
                </Stack>
              );
            })}
          </Stack>
        )}
      </Box>
    </ModalWrapper>
  );
}

ImportBenchmarkDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onUseEntry: PropTypes.func.isRequired,
  onRequestInterest: PropTypes.func.isRequired,
  onViewAllBenchmarks: PropTypes.func.isRequired,
  onImportBenchmark: PropTypes.func,
  requestingKey: PropTypes.string,
  canEdit: PropTypes.bool,
};
