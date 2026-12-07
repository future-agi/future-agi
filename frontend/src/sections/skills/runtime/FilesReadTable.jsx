import PropTypes from 'prop-types';
import { Stack, Table, TableBody, TableCell, TableHead, TableRow, Typography } from '@mui/material';
import ContentSkeleton from 'src/components/content-skeleton';
import { useSkillRuntime } from 'src/api/skills/runtime';
import { stackedTableSx } from 'src/sections/skills/components/responsiveTable';
import { MetricCell } from './LoadedByTable';
import { FILES_READ, FILES_READ_COPY, METRIC, formatCount } from './runtimeCopy';

// Per-file load evidence for one published version (group_by=file). Each
// row is a published file the server matched by position and content hash;
// paths come from the stored version only. Reads the server could not match
// are shown as counts, never as names. Rows overlap: one load can read many
// files, so nothing is summed across rows.

const COLUMNS = Object.freeze(['traces', 'failed', 'last']);

/** The footer lines: counts only, never a reported value. */
export function filesReadNotes(summary) {
  const evidence = summary?.filesRead || {};
  return [
    evidence.unmanagedReads > 0 && FILES_READ_COPY.unmanaged(evidence.unmanagedReads),
    evidence.droppedReads > 0 && FILES_READ_COPY.dropped(evidence.droppedReads),
    evidence.unmatchedEntries > 0 && FILES_READ_COPY.unmatched(evidence.unmatchedEntries),
    evidence.malformedLoads > 0 && FILES_READ_COPY.malformed(evidence.malformedLoads),
  ].filter(Boolean);
}

export default function FilesReadTable({ skillId, versionId, version, window: windowValue, projectIds = [] }) {
  const query = useSkillRuntime(skillId, {
    window: windowValue,
    projectIds,
    versionIds: versionId ? [versionId] : [],
    groupBy: 'file',
    enabled: Boolean(skillId && versionId),
  });
  if (!versionId) return null;
  if (query.isPending && query.fetchStatus !== 'idle') {
    return <ContentSkeleton variant="rows" rows={2} label={FILES_READ_COPY.loading} />;
  }
  if (query.isError) {
    return <Typography variant="s3" color="text.secondary" data-line="files-read-error">{FILES_READ_COPY.error}</Typography>;
  }
  const data = query.data;
  const rows = (data?.rows || []).filter((row) => row.file && typeof row.file.path === 'string');
  const notes = filesReadNotes(data?.summary);
  // No evidence at all: apps that report files read have not loaded this version.
  if (!rows.length && !notes.length) return null;
  return (
    <Stack spacing={1} data-section="files-read">
      <Typography variant="m3" component="h3">{FILES_READ}</Typography>
      <Typography variant="s3" color="text.secondary">{FILES_READ_COPY.lead(version)}</Typography>
      {rows.length > 0 && (
        <Table size="small" aria-label={FILES_READ} sx={stackedTableSx}>
          <TableHead>
            <TableRow>
              <TableCell>{FILES_READ_COPY.file}</TableCell>
              <TableCell align="right">{FILES_READ_COPY.loads}</TableCell>
              <TableCell align="right">{METRIC.traces}</TableCell>
              <TableCell align="right">{METRIC.failedRequests}</TableCell>
              <TableCell>{METRIC.lastLoaded}</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((row) => (
              <TableRow key={`${row.versionId}:${row.file.ordinal}`} data-row="file">
                <TableCell>
                  <Typography variant="s1" component="span" sx={{ fontFamily: 'monospace', wordBreak: 'break-all' }}>{row.file.path}</Typography>
                </TableCell>
                <TableCell align="right">{formatCount(row.loads)}</TableCell>
                {COLUMNS.map((column) => (
                  <TableCell key={column} align={column === 'last' ? 'left' : 'right'}>
                    <MetricCell row={row} column={column} what={row.file.path} />
                  </TableCell>
                ))}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
      {data?.nextCursor && <Typography variant="s3" color="text.secondary" data-line="files-read-more">{FILES_READ_COPY.more}</Typography>}
      {notes.map((line) => <Typography key={line} variant="s3" color="text.secondary" data-line="files-read-note">{line}</Typography>)}
    </Stack>
  );
}

FilesReadTable.propTypes = {
  skillId: PropTypes.string.isRequired,
  versionId: PropTypes.string,
  version: PropTypes.number,
  window: PropTypes.string,
  projectIds: PropTypes.array,
};
