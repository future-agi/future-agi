import { createContext, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import PropTypes from 'prop-types';
import { enqueueSnackbar } from 'notistack';
import { Avatar, Box, Button, IconButton, Link, ListItemIcon, Menu, MenuItem, Stack, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, TableSortLabel, Typography, useMediaQuery } from '@mui/material';
import { useTheme } from '@mui/material/styles';
import { DataTablePagination } from 'src/components/data-table';
import { dsSize } from 'src/theme/ds-tokens';
import When from '../components/When';
import PageHeader from 'src/components/page-header';
import ListToolbar from 'src/components/list-toolbar';
import FormSearchField from 'src/components/FormSearchField/FormSearchField';
import EmptyState from 'src/components/empty-state';
import ErrorState from 'src/components/error-state';
import ContentSkeleton from 'src/components/content-skeleton';
import Iconify from 'src/components/iconify';
import StatusBadge from 'src/components/status-badge';
import { FilterButton } from 'src/components/filter';
import FilterChips from 'src/sections/projects/LLMTracing/FilterChips';
import { CardSort } from 'src/sections/gateway/mcp/components/CardParts';
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from 'src/theme/sizes';
import ContextImportDialog from './ContextImportDialog';
import { FILTER_CATEGORY_ICONS, FILTER_CATEGORY_LABELS, filterChips, filterFields, filterLists, filtersToRows, readSavedFilters, removeSavedFilters, rowsToFilters, savedFiltersKey, writeSavedFilters } from './contextFilters';
import CapabilityNotice from '../components/CapabilityNotice';
import { stackedTableSx } from '../components/responsiveTable';
import { useSkillsAccess } from '../utils/access';

// Intent: find the context to inspect, without confusing a draft with production.
// Hierarchy: readable names first, independent production/latest/draft facts next.
// Palette/depth/surfaces: neutral flat rows; semantic production badge, one primary.
// Typography/spacing: m3/s1/s3, shared heights, 12px rhythm; stacked phone rows.
// The same library recipe as Skills: two-line rows, no divider under the last row, and below sm a stacked card
// (name, description, then "Production v2 · Latest v2 · 2 min ago") with the row menu at its top right.
const libraryTableSx = (theme) => {
  const base = stackedTableSx(theme);
  const phone = theme.breakpoints.down('sm');
  return {
    ...base,
    '& tbody tr:last-of-type > td': { borderBottom: 0 },
    [phone]: {
      ...base[phone],
      '& tbody tr': { ...base[phone]['& tbody tr'], position: 'relative', borderBottom: `1px solid ${theme.palette.divider}` },
      '& tbody tr:last-of-type': { borderBottom: 0 },
      '& tbody tr > td:first-of-type': { pr: 5 },
      '& tbody td[data-cell="actions"]': { ...base[phone]['& tbody td[data-cell="actions"]'], position: 'absolute', top: 8, right: 0, mt: 0, p: 0 },
    },
  };
};
// Says what the object is: "Agents" sits two rows above it in the sidebar and means something else.
const DESCRIPTION = 'An agent context bundles instructions with the exact skill versions an agent loads.';
// Ask AI's example, from this page, as the design system asks.
const AI_PLACEHOLDER = "Ask AI — e.g. 'production contexts tagged support'";
// Header sorting, as on the Skills library: Name and Updated sort on the server from their headers. The list API also
// sorts by `created`, but its rows carry no created time for a Created column, so no control offers that order.
const SORTS = ['updated', 'name'];
const SORT_FOR_HEADER = { Name: 'name', Updated: 'updated' };
// The phone rows hide the headers, so a "Sort by" select stands in with the same orders. Each value is `sort:order`.
const SORT_OPTIONS = [
  { value: 'updated:desc', label: 'Recently updated' },
  { value: 'updated:asc', label: 'Least recently updated' },
  { value: 'name:asc', label: 'Name A to Z' },
  { value: 'name:desc', label: 'Name Z to A' },
];
// The header sort arrow as a Solar icon; MUI hands it the class that turns it for ascending.
const SortArrow = (props) => <Iconify icon="solar:arrow-down-linear" width={14} {...props} />;
const AuthoringContext = createContext(null);
export function ContextAuthoringProvider({ scopeKey, bindings, children }) {
  return <AuthoringContext.Provider value={{ scopeKey, bindings }}><Stack key={scopeKey} sx={{ minWidth: 0, flex: 1 }}>{children}</Stack></AuthoringContext.Provider>;
}
ContextAuthoringProvider.propTypes = { scopeKey: PropTypes.string.isRequired, bindings: PropTypes.object.isRequired, children: PropTypes.node };
export const useContextAuthoring = () => useContext(AuthoringContext);

function Library({ scopeKey, query, filters = {}, onFilterChange, onOpen, importActions, state }) {
  const { canWrite } = useSkillsAccess();
  const theme = useTheme();
  const phone = useMediaQuery(theme.breakpoints.down('sm'));
  const proposedLinks = importActions?.proposedLinks;
  const [importOpen, setImportOpen] = useState(Array.isArray(proposedLinks) && proposedLinks.length > 0);
  const [menu, setMenu] = useState(null);
  const [filterOpen, setFilterOpen] = useState(false);
  // The Filter pill itself, which takes the focus after Save.
  const filterTriggerRef = useRef(null);
  // The chip or "+" the panel opens next to, as on Tracing; null opens it under the Filter button.
  const [panelAnchor, setPanelAnchor] = useState(null);
  // The tag and label lists, each value once, whether the controller holds a list, one value or none.
  const lists = useMemo(() => filterLists({ tag: filters.tag, label: filters.label }), [filters.tag, filters.label]);
  // Tracing's Save on the chips row, kept in this browser under savedKey: the tag and label only. While the filters on
  // screen are the ones saved, or the ones the controller brought back from there, the chips row is hidden, as on
  // Tracing; their first change shows it again, and it stays shown.
  const savedKey = savedFiltersKey(scopeKey);
  const chipFilters = JSON.stringify([lists.tag, lists.label]);
  const [savedChips, setSavedChips] = useState(() => {
    const saved = readSavedFilters(savedKey);
    return saved && JSON.stringify([saved.tag, saved.label]) === chipFilters ? chipFilters : null;
  });
  const chipsSaved = savedChips === chipFilters;
  const lastChipFilters = useRef(chipFilters);
  useEffect(() => {
    if (lastChipFilters.current === chipFilters) return;
    lastChipFilters.current = chipFilters;
    if (savedChips !== chipFilters) setSavedChips(null);
  }, [chipFilters, savedChips]);
  const scoped = query.scopeKey === scopeKey;
  const data = scoped ? query.data : null;
  const rows = data?.results || [];
  const loading = state === 'loading' || query.isLoading || !scoped;
  // The list keeps its rows while the next sort or filter loads. An empty earlier answer standing in for the next one
  // says nothing about it, so the table keeps its skeleton instead of an empty or first-run state.
  const waiting = loading || (!state && query.isPlaceholderData && !rows.length);
  const error = state === 'error' || query.error;
  const denied = state === 'denied' || [401, 403].includes(query.error?.response?.status ?? query.error?.statusCode ?? query.error?.status ?? query.error?.httpStatus);
  const empty = ['empty', 'filtered-empty'].includes(state) || !rows.length;
  const filtered = state === 'filtered-empty' || Boolean(filters.search) || lists.tag.length > 0 || lists.label.length > 0;
  const outOfRange = empty && !filtered && (data?.page ?? filters.page ?? 1) > 1;
  const firstRun = empty && !filtered && !outOfRange && !waiting && !error && !denied;
  // The empty state's Clear filters also forgets the saved tag and label, which may be what left the list empty while
  // the chips row is hidden.
  const clearFilters = () => {
    removeSavedFilters(savedKey);
    onFilterChange?.({ ...filters, search: '', tag: [], label: [], page: 1 });
  };
  const change = (key, value) => onFilterChange?.({ ...filters, [key]: value, page: 1 });
  const production = (context) => context.labels?.find((label) => label.name === 'production')?.version;
  const productionCount = rows.filter((context) => production(context) != null).length;
  const draftCount = rows.filter((context) => context.hasDraft).length;
  const fullInventory = data?.count === rows.length;
  // The Tag row suggests the loaded rows' tags and the current tags; any other tag can be typed into its value list.
  // Joined into one string so the suggestions change only when the tags do.
  const rowTags = rows.flatMap((context) => context.tags || []).join('\n');
  const fields = useMemo(() => filterFields({ tags: [...lists.tag, ...rowTags.split('\n')], label: lists.label }), [lists, rowTags]);
  const panelRows = useMemo(() => filtersToRows(lists), [lists]);
  const chips = useMemo(() => filterChips(lists), [lists]);
  const sort = SORTS.includes(filters.sort) ? filters.sort : 'updated';
  const order = filters.order === 'asc' ? 'asc' : 'desc';
  // Set only by an explicit `sort`, as on the Skills library; the controller always sends one.
  const sortedColumn = SORTS.includes(filters.sort) ? filters.sort : null;
  // A header first sorts A to Z or oldest first; the sorted header flips its order.
  const sortBy = (column) => onFilterChange?.({ ...filters, sort: column, order: sortedColumn === column && order === 'asc' ? 'desc' : 'asc', page: 1 });
  // Every filter comes from the panel's rows, from page 1.
  // A value cleared in the panel takes its chip away, so the panel moves under the Filter button in the same render.
  // Rows that leave no tag and no label (the panel's Clear all among them) forget the saved ones too, as Tracing's empty
  // panel apply does; otherwise the controller would bring back what was just cleared on the next visit.
  const applyPanel = (nextRows) => {
    const next = rowsToFilters(nextRows);
    if (filterChips(next).length < chips.length) setPanelAnchor(null);
    if (!next.tag.length && !next.label.length) removeSavedFilters(savedKey);
    onFilterChange?.({ ...filters, ...next, page: 1 });
  };
  // The Filter button opens the panel under itself.
  const changeFilterOpen = (next) => {
    if (next) setPanelAnchor(null);
    setFilterOpen(next);
  };
  // A chip or the chips row's "+" opens the panel next to itself.
  const openPanelAt = (anchorEl) => {
    setPanelAnchor(anchorEl || null);
    setFilterOpen(true);
  };
  // The chips row's Clear removes the tag and the label and leaves the search text alone. As on Tracing, it forgets the
  // saved ones too.
  const clearChips = () => {
    setPanelAnchor(null);
    removeSavedFilters(savedKey);
    onFilterChange?.({ ...filters, tag: [], label: [], page: 1 });
  };
  // The chips row's Save, as on Tracing: no dialog, the tag and label on screen are stored and the row hides. The toast
  // says so only once they are stored. The hidden row takes the focused Save button with it, so focus moves to the
  // Filter pill.
  const saveChips = () => {
    if (!writeSavedFilters(savedKey, filters)) {
      enqueueSnackbar("Couldn't save filters in this browser.", { variant: 'error' });
      return;
    }
    setSavedChips(chipFilters);
    filterTriggerRef.current?.focus();
    enqueueSnackbar('Filters saved', { variant: 'success' });
  };
  // Removing a chip, which holds a field's whole list, starts again from page 1.
  const removeChip = (index) => {
    const key = chips[index]?.key;
    if (!key) return;
    setPanelAnchor(null);
    change(key, []);
  };
  // Backstop: a panel whose anchor node has left the page moves under the Filter button before the browser paints.
  useLayoutEffect(() => {
    if (panelAnchor && !panelAnchor.isConnected) setPanelAnchor(null);
  });
  // An open panel keeps the toolbar, and so does a load standing in for the next answer: clearing the last filter must
  // not unmount it while the next page loads.
  const showToolbar = !firstRun && !denied && (rows.length > 0 || filtered || filterOpen || (waiting && !loading));
  // A first-run or denied page has no toolbar, so no panel may stay open behind it.
  if (filterOpen && (firstRun || denied)) setFilterOpen(false);
  const createActions = canWrite && <><Button variant="outlined" disabled={!importActions} onClick={() => setImportOpen(true)}>Import AGENTS.md</Button><Button color="primary" variant="contained" disabled={!importActions} onClick={() => setImportOpen(true)}>New agent context</Button></>;
  if (state === 'off') return <Stack spacing={1.5}><PageHeader title="Agent contexts" description={DESCRIPTION} /><CapabilityNotice title="Agent contexts aren't enabled for this workspace." description="Existing skills stay available. Ask a workspace admin about access." /></Stack>;
  return <Stack spacing={1.5} sx={{ minWidth: 0 }}>
    <PageHeader title="Agent contexts" description={DESCRIPTION} sx={{ mb: 0, flexDirection: { xs: 'column', sm: 'row' }, gap: 1.5, '& > .MuiStack-root': { minWidth: 0, maxWidth: 1, ml: { xs: 0 }, flexWrap: 'wrap' }, '& > .MuiStack-root:last-of-type': { width: { xs: 1, sm: 'auto' }, '& > .MuiButton-root': { flex: { xs: 1, sm: 'none' } } } }} actions={!firstRun && !denied && createActions} />
    {!loading && !error && !denied && !empty && <Typography variant="s3" color="text.secondary">{fullInventory ? `${data.count} ${data.count === 1 ? 'context' : 'contexts'}` : `${rows.length} ${rows.length === 1 ? 'context' : 'contexts'} on this page`} · {productionCount} in production · {draftCount} {draftCount === 1 ? 'draft' : 'drafts'}</Typography>}
    {query.isFetching && !waiting && <StatusBadge status="checking" label="Updating…" />}
    {/* The toolbar and its chips share one box, so the chips sit right under the toolbar, as on the Skills library. */}
    {showToolbar && <Box sx={{ minWidth: 0 }}>
      {/* One row, as on the Skills library and Tracing: the search box, then Filter. Tag and Label are rows in the
          Filter panel; sorting is on the Name and Updated headers. */}
      <ListToolbar useFlexGap alignItems="center" sx={{ flexWrap: 'wrap', rowGap: 1 }}>
        <FormSearchField placeholder="Search agent contexts" autoComplete="off" inputProps={{ 'aria-label': 'Search agent contexts' }} searchQuery={filters.search || ''} onChange={(event) => change('search', event.target.value)} sx={{ width: { sm: 280 }, flex: { xs: 1, sm: 'none' }, minWidth: 0 }} />
        {/* Tracing's Filter pill and panel: Ask AI, then Basic | Query, with the property picker's category sidebar.
            Tag and Label each take one row or one token, with several values of which any matches ("is one of"),
            which is what the list API takes. A chip or "+" anchors the panel to itself. Ask AI turns a sentence into
            those two rows from the panel's own fields and the tags loaded here. */}
        <FilterButton appearance="pill" triggerRef={filterTriggerRef} fields={fields} value={panelRows} onChange={applyPanel} open={filterOpen} onOpenChange={changeFilterOpen} showAi aiGrounding="schema" aiPlaceholder={AI_PLACEHOLDER} categoryLabels={FILTER_CATEGORY_LABELS} categoryIcons={FILTER_CATEGORY_ICONS} {...(panelAnchor ? { anchorEl: panelAnchor } : {})} />
      </ListToolbar>
      {/* Chips repeat the filter values: no PostHog autocapture or replay of them. The strip drops its own side
          padding, as the pagination does, so the chips line up with the box and the table. */}
      {chips.length > 0 && !chipsSaved && <Box className="ph-no-capture" sx={{ minWidth: 0, '& > .MuiBox-root': { px: 0 } }}>
        <FilterChips extraFilters={chips} onRemoveFilter={removeChip} onClearAll={clearChips} onSave={saveChips} onAddFilter={openPanelAt} onChipClick={(_index, anchorEl) => openPanelAt(anchorEl)} />
      </Box>}
    </Box>}
    {waiting ? <ContentSkeleton variant="rows" /> : denied ? <ErrorState title="You don't have access to agent contexts." detail="You don't have access to agent contexts in this workspace. Ask a workspace admin." /> : error ? <ErrorState title="Couldn't load agent contexts." detail="Check your connection and try again." onRetry={query.refetch} /> : outOfRange ? <EmptyState variant="no-results" title="This page is no longer available" description="Your filters are kept." action={<Button variant="outlined" onClick={() => onFilterChange?.({ ...filters, page: 1 })}>Go to first page</Button>} /> : empty ? filtered ? <EmptyState variant="no-results" title="No contexts match these filters" onClearFilters={clearFilters} /> : <EmptyState variant="first-run" icon="solar:folder-with-files-linear" title="Create your first agent context" description="Combine standing instructions with linked skills, then review and release them together." action={canWrite && <Button color="primary" variant="contained" disabled={!importActions} onClick={() => setImportOpen(true)}>Create agent context</Button>} secondaryAction={canWrite && <Button variant="outlined" disabled={!importActions} onClick={() => setImportOpen(true)}>Import AGENTS.md</Button>} /> : <>
      {phone && <CardSort value={`${sort}:${order}`} options={SORT_OPTIONS} onChange={(value) => { const [nextSort, nextOrder] = value.split(':'); onFilterChange?.({ ...filters, sort: nextSort, order: nextOrder, page: 1 }); }} />}
      <TableContainer><Table size="small" aria-label="Agent contexts" sx={libraryTableSx}><TableHead><TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>{['Name', 'Production', 'Latest', 'Updated', ''].map((label) => {
        const column = SORT_FOR_HEADER[label];
        const active = Boolean(column) && sortedColumn === column;
        // Phones hide the header row and sort from Sort by, so the hidden headers hold no buttons to tab to.
        return <TableCell key={label || 'actions'} sortDirection={active ? order : false}>{column && !phone ? <TableSortLabel active={active} direction={active ? order : 'asc'} IconComponent={SortArrow} onClick={() => sortBy(column)}>{label}</TableSortLabel> : label}</TableCell>;
      })}</TableRow></TableHead><TableBody>
        {rows.map((context) => <TableRow hover key={context.id} sx={{ height: { sm: ROW_HEIGHT.twoLine } }}>
          <TableCell sx={{ width: { sm: '40%' } }}><Stack direction="row" alignItems="center" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}><Link component="button" color="text.primary" variant="s1" underline="hover" onClick={() => onOpen?.(context)} disabled={!onOpen} sx={{ fontWeight: 500, overflowWrap: 'anywhere', textAlign: 'left' }}>{context.name}</Link>{context.hasDraft && <StatusBadge status="draft" label="Your draft" />}</Stack><Typography variant="s3" display="block" color="text.secondary">{context.description}</Typography></TableCell>
          <TableCell>{production(context) != null ? (phone ? `Production v${production(context)}` : <StatusBadge status="released" label={`v${production(context)}`} />) : <Typography component="span" variant="s3" color="text.secondary">Not in production</Typography>}</TableCell>
          <TableCell>{context.latestVersion == null ? 'Not published' : `${phone ? 'Latest ' : ''}v${context.latestVersion}`}</TableCell>
          <TableCell>{phone ? <When value={context.updatedAt} /> : <Stack direction="row" alignItems="center" spacing={1}>
            {context.updatedBy && <Avatar alt={context.updatedBy.name} sx={(t) => ({ width: dsSize.avatar.md, height: dsSize.avatar.md, typography: 's3', fontWeight: 600, fontFamily: 'inherit', boxShadow: `inset 0 0 0 1px ${t.palette.divider}` })}>{context.updatedBy.name?.split(/\s+/).map((part) => part[0]).slice(0, 2).join('')}</Avatar>}
            <Stack sx={{ minWidth: 0 }}><Typography variant="s3"><When value={context.updatedAt} /></Typography><Typography variant="s3" color="text.secondary" sx={{ overflowWrap: 'anywhere' }}>{context.updatedBy?.name || 'API'}</Typography></Stack>
          </Stack>}</TableCell>
          <TableCell data-cell="actions" align="right"><IconButton aria-label={`Actions for ${context.name}`} size="small" onClick={(event) => setMenu({ anchor: event.currentTarget, context })}><Iconify icon="solar:menu-dots-bold" width={14} /></IconButton></TableCell>
        </TableRow>)}
      </TableBody></Table></TableContainer>
      <Box sx={{ '& > .MuiBox-root': { flexWrap: 'wrap', columnGap: { xs: 1, sm: 2 }, px: { xs: 0, sm: 2 } } }}><DataTablePagination total={data.count} page={(data.page || 1) - 1} pageSize={data.pageSize || 25} pageSizeOptions={[10, 25, 50, 100]} disabled={query.isFetching} onPageChange={(page) => onFilterChange?.({ ...filters, page: page + 1 })} onPageSizeChange={(pageSize) => change('pageSize', pageSize)} /></Box>
    </>}
    <Menu anchorEl={menu?.anchor} open={Boolean(menu)} onClose={() => setMenu(null)}><MenuItem disabled={!onOpen} onClick={() => { onOpen?.(menu.context); setMenu(null); }}><ListItemIcon><Iconify icon="solar:eye-linear" width={14} /></ListItemIcon>Open context</MenuItem></Menu>
    {!importActions && !denied && <CapabilityNotice title="Agent contexts aren't enabled for this workspace." description="You can still read the contexts you have access to." />}
    {importOpen && importActions && canWrite && <ContextImportDialog {...importActions} scopeKey={scopeKey} proposedLinkCount={Array.isArray(proposedLinks) ? proposedLinks.length : 0} open onClose={() => setImportOpen(false)} onCreated={(result) => { setImportOpen(false); importActions.onCreated?.(result); }} />}
  </Stack>;
}
Library.propTypes = { scopeKey: PropTypes.string.isRequired, query: PropTypes.object.isRequired, filters: PropTypes.object, onFilterChange: PropTypes.func, onOpen: PropTypes.func, onSkills: PropTypes.func, onArchived: PropTypes.func, importActions: PropTypes.object, state: PropTypes.string };
export default function ContextLibraryView(props) { return <Library key={props.scopeKey} {...props} />; }
ContextLibraryView.propTypes = Library.propTypes;
