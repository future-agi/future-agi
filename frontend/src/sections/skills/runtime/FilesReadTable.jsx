import PropTypes from 'prop-types';
import { Stack, Table, TableBody, TableCell, TableHead, TableRow, Typography } from '@mui/material';
import ContentSkeleton from 'src/components/content-skeleton';
import { runtimeErrorKind, useSkillRuntime } from 'src/api/skills/runtime';
import { stackedTableSx } from 'src/sections/skills/components/responsiveTable';
import { MetricCell } from './LoadedByTable';
import { RuntimeQueryState } from './RuntimeParts';
import { DIAGNOSIS, FILES_READ, FILES_READ_COPY, METRIC, formatCount } from './runtimeCopy';

// Files read: which published files of one version agents read, from a
// group_by=file runtime read. A row is a file of the stored version, found by
// the ordinal the app reported, so every name shown comes from the published
// version. A read that names no published file is counted, never named. One
// load can read several files, so rows overlap and are never added up.
//
// The section makes its own read, with its own loading and error states, so
// the files of the version in view still show when the read of every version
// fails or is too large.

// The columns after File and Loads, drawn with the Loaded by cells.
const METRIC_COLUMNS = Object.freeze([
  { key: 'traces', label: METRIC.traces, align: 'right' },
  { key: 'failed', label: METRIC.failedRequests, align: 'right' },
  { key: 'last', label: METRIC.lastLoaded, align: 'left' },
]);

// The count lines under the table, in the order they are shown.
const COUNT_LINES = Object.freeze([
  ['unmanagedReads', FILES_READ_COPY.unmanaged],
  ['droppedReads', FILES_READ_COPY.dropped],
  ['unmatchedEntries', FILES_READ_COPY.unmatched],
  ['malformedLoads', FILES_READ_COPY.malformed],
]);

/** One sentence per non-zero count in `summary.filesRead`. Counts only, never a reported name or path. */
export function filesReadNotes(summary) {
  const counts = summary?.filesRead ?? {};
  return COUNT_LINES.filter(([key]) => counts[key] > 0).map(([key, sentence]) => sentence(counts[key]));
}

const namesPublishedFile = (row) => typeof row?.file?.path === 'string';

function FilesReadSection({ children }) {
  return (
    <Stack spacing={1} data-section="files-read">
      <Typography variant="m3" component="h3">{FILES_READ}</Typography>
      {children}
    </Stack>
  );
}
FilesReadSection.propTypes = { children: PropTypes.node };

export default function FilesReadTable({ skillId, versionId, version, window: windowValue, projectIds = [] }) {
  const query = useSkillRuntime(skillId, {
    window: windowValue,
    projectIds,
    versionIds: versionId ? [versionId] : [],
    groupBy: 'file',
    enabled: Boolean(skillId && versionId),
  });
  if (!versionId) return null;
  if (query.isError) {
    // The failure sits under its own heading, so it is clear which read failed.
    return (
      <FilesReadSection>
        <RuntimeQueryState
          compact
          query={query}
          errorKind={runtimeErrorKind(query.error)}
          errorTitle={FILES_READ_COPY.error}
          deniedText={DIAGNOSIS.noReadableProjects('skill')}
          loadingLabel={FILES_READ_COPY.loading}
        />
      </FilesReadSection>
    );
  }
  if (query.isPending) {
    return query.fetchStatus === 'idle' ? null : <ContentSkeleton variant="rows" rows={2} label={FILES_READ_COPY.loading} />;
  }
  const data = query.data;
  const files = (data?.rows ?? []).filter(namesPublishedFile);
  const notes = filesReadNotes(data?.summary);
  // No evidence at all: no app that reports the files it read has loaded this version.
  if (!files.length && !notes.length) return null;
  return (
    <FilesReadSection>
      <Typography variant="s3" color="text.secondary">{FILES_READ_COPY.lead(version)}</Typography>
      {files.length > 0 && (
        <Table size="small" aria-label={FILES_READ} sx={stackedTableSx}>
          <TableHead>
            <TableRow>
              <TableCell>{FILES_READ_COPY.file}</TableCell>
              <TableCell align="right">{FILES_READ_COPY.loads}</TableCell>
              {METRIC_COLUMNS.map((column) => <TableCell key={column.key} align={column.align}>{column.label}</TableCell>)}
            </TableRow>
          </TableHead>
          <TableBody>
            {files.map((row) => (
              <TableRow key={`${row.versionId}:${row.file.ordinal}`} data-row="file">
                <TableCell>
                  <Typography variant="s1" component="code" sx={{ fontFamily: 'monospace', overflowWrap: 'anywhere' }}>{row.file.path}</Typography>
                </TableCell>
                <TableCell align="right" sx={{ fontVariantNumeric: 'tabular-nums' }}>{formatCount(row.loads)}</TableCell>
                {METRIC_COLUMNS.map((column) => (
                  <TableCell key={column.key} align={column.align}>
                    <MetricCell row={row} column={column.key} what={row.file.path} />
                  </TableCell>
                ))}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
      {data?.nextCursor && (
        <Typography variant="s3" color="text.secondary" data-line="files-read-more">{FILES_READ_COPY.more}</Typography>
      )}
      {notes.map((note) => (
        <Typography key={note} variant="s3" color="text.secondary" data-line="files-read-note">{note}</Typography>
      ))}
    </FilesReadSection>
  );
}

FilesReadTable.propTypes = {
  skillId: PropTypes.string.isRequired,
  versionId: PropTypes.string,
  version: PropTypes.number,
  window: PropTypes.string,
  projectIds: PropTypes.array,
};
