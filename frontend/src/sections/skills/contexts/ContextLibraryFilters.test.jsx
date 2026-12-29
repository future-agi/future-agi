import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'react';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { enqueueSnackbar } from 'notistack';
import { render } from 'src/utils/test-utils';
import ContextLibraryView from './ContextLibraryView';
import ContextAuthoringController from './ContextAuthoringController';
import { FILTER_CATEGORY_ICONS, FILTER_CATEGORY_LABELS, filterChips, filterFields, filterLists, filtersToRows, readSavedFilters, removeSavedFilters, rowsToFilters, savedFiltersKey, writeSavedFilters } from './contextFilters';
import { LIMITS } from '../constants';

// Presentation-only role signal; an author in the Skills scope (the server stays the authority).
vi.mock('../utils/access', () => ({ useSkillsAccess: () => ({ ready: true, sameScope: true, isViewer: false, canWrite: true, canAdmin: false }) }));
// Only the toast is replaced, as on the Skills library.
vi.mock('notistack', async (importOriginal) => ({ ...(await importOriginal()), enqueueSnackbar: vi.fn() }));
// Ask AI's answer, and the field list the panel last gave it.
const ai = vi.hoisted(() => ({ parse: vi.fn(), schema: [] }));
vi.mock('src/hooks/use-ai-filter', () => ({ useAIFilter: (schema) => { ai.schema = schema; return { parseQuery: ai.parse, loading: false, error: null }; } }));
// The controller over a ready Skills scope and a context list double that keeps the filters it was asked for.
const controller = vi.hoisted(() => ({ filters: null, rows: [] }));
vi.mock('src/api/skills/testing', async (importOriginal) => ({ ...(await importOriginal()), useSkillV11Scope: () => ({ scope: {}, identity: 'org:workspace:author', current: { current: 'org:workspace:author' }, queryIdentity: { current: 'org:workspace:author' }, enabled: true, headers: {} }) }));
vi.mock('src/api/skills/context-authoring', async (importOriginal) => ({
  ...(await importOriginal()),
  contextAuthoringReady: () => true,
  useContexts: (filters) => { controller.filters = filters; return { data: { count: controller.rows.length, page: 1, pageSize: 25, results: controller.rows }, isFetching: false }; },
  useCreateContext: () => ({ mutateAsync: vi.fn() }),
}));
// The editor side of the controller never renders here.
vi.mock('../editor/SkillEditorSession', () => ({ default: () => null }));
vi.mock('./ContextTestsPanel', () => ({ default: () => null }));
vi.mock('./ContextDraftSwitch', () => ({ default: () => null }));
// Filters saved from the chips row would come back in every later test.
beforeEach(() => { vi.clearAllMocks(); localStorage.clear(); controller.filters = null; controller.rows = []; });
// The real Filter panel behind a double that keeps the props it got last, so a test can read which element the panel
// opens next to (as library/library.test.jsx does).
const panelProps = vi.hoisted(() => ({ last: null }));
vi.mock('src/components/filter/FilterPanel', async (importOriginal) => {
  const actual = await importOriginal();
  const Panel = actual.default;
  return { ...actual, default: function RecordedFilterPanel(props) { panelProps.last = props; return <Panel {...props} />; } };
});

const scopeKey = 'scope';
const contextRow = (extra = {}) => ({ id: 'ctx', name: 'support-agent', description: 'Customer support.', tags: ['support'], latestVersion: 2, labels: [{ name: 'production', version: 1 }], hasDraft: false, updatedAt: '2026-11-10T00:00:00Z', updatedBy: { name: 'Sam Rivera' }, ...extra });
// What the controller starts with, on a later page so every change can be seen to return to page 1.
const START = { page: 2, pageSize: 25, sort: 'updated', order: 'desc' };
// `onFilterChange` is a spy, so `filters` never changes after the first render: each test starts from the filters it needs.
// test-utils' render brings the QueryClient the Filter panel's hooks need, as on the Skills library.
function renderLibrary(filters = START, rows = [contextRow()]) {
  const change = vi.fn();
  render(<ContextLibraryView scopeKey={scopeKey} query={{ scopeKey, data: { count: rows.length, page: 1, pageSize: 25, results: rows } }} filters={filters} onFilterChange={change} importActions={{ onCreate: vi.fn() }} />);
  return change;
}

// Selectors copied from library/library.test.jsx, which drives the same panel.
// The open panel is modal and hides the rest of the page from the accessibility tree.
const filterButton = () => screen.getByRole('button', { name: /^Filter/, hidden: true });
// Tracing's red dot on the Filter pill, there while any filter is set.
const filterDot = () => filterButton().querySelector('.MuiBadge-dot:not(.MuiBadge-invisible)');
// Ask AI in the open panel: the page's own example, a sentence and Enter. The mocked answer comes at once.
const AI_PLACEHOLDER = "Ask AI — e.g. 'production contexts tagged support'";
const askAi = (text) => {
  const box = screen.getByPlaceholderText(AI_PLACEHOLDER);
  fireEvent.change(box, { target: { value: text } });
  fireEvent.keyDown(box, { key: 'Enter' });
};
const saveButton = () => screen.getByRole('button', { name: 'Save', hidden: true });
const searchBox = () => screen.getByRole('textbox', { name: 'Search agent contexts', hidden: true });
const chip = (column) => document.querySelector(`[data-filter-chip-column="${column}"]`);
const removeChip = (column) => fireEvent.click(chip(column).querySelector('.MuiChip-deleteIcon'));
// The chips row's "+" (the panel's own Add filter has no aria-label).
const chipsPlus = () => document.querySelector('button[aria-label="Add filter"]');
// Escape inside the panel closes it. While a row's value list is open, the first Escape closes only that list.
const closePanel = (inside) => fireEvent.keyDown(inside, { key: 'Escape' });
const pickProperty = (id) => {
  fireEvent.click(screen.getByRole('button', { name: 'Property' }));
  fireEvent.click(document.querySelector(`[data-filter-property-option="${id}"]`));
};
// A choice row's value box, which opens its value list.
const valueTrigger = (field) => document.querySelector(`[data-filter-value-trigger="${field}"]`);
const valueOption = (value) => document.querySelector(`[data-filter-value-option="${value}"]`);
// A choice row's value list: open it, optionally type to get "+ Specify", then pick.
const pickValue = (field, value, { typed = false } = {}) => {
  fireEvent.click(valueTrigger(field));
  if (typed) fireEvent.change(screen.getByPlaceholderText('Search values...'), { target: { value } });
  fireEvent.click(valueOption(value));
};
const columnHeader = (name) => screen.getByRole('columnheader', { name });
const sortButton = (name) => within(columnHeader(name)).getByRole('button');
// Below sm: every max-width media query matches, as on a phone.
const phoneScreen = () => vi.stubGlobal('matchMedia', (query) => ({ matches: /max-width/.test(query), media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} }));

describe('Agent contexts library filters', () => {
  it('has one toolbar row: the search box and Filter', () => {
    renderLibrary();
    expect(searchBox()).toHaveAttribute('placeholder', 'Search agent contexts');
    // Tracing's Filter pill: the word alone, and no dot while nothing is set.
    expect(filterButton()).toHaveAccessibleName('Filter');
    expect(filterButton()).toHaveTextContent(/^Filter$/);
    expect(filterButton()).toHaveAttribute('aria-expanded', 'false');
    expect(filterDot()).toBeNull();
    // The pill is the button's own look; the panel never gets it.
    expect(panelProps.last).not.toHaveProperty('appearance');
    // Tag and Label are rows in the Filter panel and the headers sort, so no other control sits beside the box.
    for (const name of ['Tag', 'Label', 'Sort', 'Sort by']) expect(screen.queryByRole('combobox', { name })).toBeNull();
    // No chips row while nothing is set.
    expect(document.querySelector('[data-filter-chip-column]')).toBeNull();
  });

  it('opens the panel on Ask AI and Basic | Query from the Filter button, offering Tag and Label in their categories', () => {
    renderLibrary();
    fireEvent.click(filterButton());
    expect(filterButton()).toHaveAttribute('aria-expanded', 'true');
    // Ask AI with an example from this page, working from the panel's own fields rather than Tracing's trace data.
    expect(screen.getByPlaceholderText(AI_PLACEHOLDER)).toBeInTheDocument();
    expect(panelProps.last).toMatchObject({ showAi: true, aiGrounding: 'schema', aiPlaceholder: AI_PLACEHOLDER, categoryLabels: FILTER_CATEGORY_LABELS, categoryIcons: FILTER_CATEGORY_ICONS });
    expect(screen.getByRole('tab', { name: 'Basic' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tab', { name: 'Query' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Property' }));
    expect([...document.querySelectorAll('[data-filter-property-option]')].map((option) => option.getAttribute('data-filter-property-option'))).toEqual(['tag', 'label']);
    // Tracing's category sidebar: Tag under Context, Label under Release, each with its count.
    expect(['All', 'Context', 'Release'].map((category) => screen.getByLabelText(`${category} property count`).textContent)).toEqual(['2', '1', '1']);
    expect(document.querySelector('[data-filter-property-option="tag"]')).toHaveAttribute('data-filter-property-category', 'context');
    expect(document.querySelector('[data-filter-property-option="label"]')).toHaveAttribute('data-filter-property-category', 'release');
  });

  it('turns an Ask AI answer into the Tag and Label rows, from page 1', async () => {
    ai.parse.mockResolvedValue([{ field: 'tag', operator: 'is', value: 'support' }, { field: 'label', operator: 'is', value: 'production' }]);
    const change = renderLibrary();
    fireEvent.click(filterButton());
    // Label's fixed values go to Ask AI as plain values; Tag's suggestions are only the loaded rows' tags, so none go.
    expect(ai.schema.find((field) => field.field === 'label').choices).toEqual(['production', 'staging']);
    expect(ai.schema.find((field) => field.field === 'tag')).not.toHaveProperty('choices');
    askAi('production contexts tagged support');
    await waitFor(() => expect(change).toHaveBeenLastCalledWith({ ...START, tag: ['support'], label: ['production'], page: 1 }));
    // One request with the sentence alone: no trace project and no trace-value lookup.
    expect(ai.parse).toHaveBeenCalledTimes(1);
    expect(ai.parse.mock.lastCall[0]).toBe('production contexts tagged support');
    expect(ai.parse.mock.lastCall[1]?.smart).toBeFalsy();
  });

  it('suggests the rows\' tags, several at a time', () => {
    renderLibrary();
    fireEvent.click(filterButton());
    pickProperty('tag');
    fireEvent.click(valueTrigger('tag'));
    expect(valueOption('support')).not.toBeNull();
    // The list API takes several exact tags, any of which matches.
    expect(valueOption('support')).toHaveAttribute('role', 'checkbox');
  });

  it('filters by a typed tag from the Tag row, from page 1', async () => {
    const change = renderLibrary();
    fireEvent.click(filterButton());
    pickProperty('tag');
    // "+ Specify" takes a tag no loaded row has.
    pickValue('tag', 'finance', { typed: true });
    // The panel has no Apply button: a picked value applies at once.
    await waitFor(() => expect(change).toHaveBeenLastCalledWith(expect.objectContaining({ tag: ['finance'], label: [], page: 1 })));
    expect(change.mock.lastCall[0]).toMatchObject({ pageSize: 25, sort: 'updated', order: 'desc' });
  });

  it('filters by two tags on the one Tag row, any of which matches, from page 1', async () => {
    const change = renderLibrary(START, [contextRow({ tags: ['support', 'billing'] })]);
    fireEvent.click(filterButton());
    pickProperty('tag');
    // The value list stays open after a pick, so a second pick adds to the first.
    pickValue('tag', 'support');
    fireEvent.click(valueOption('billing'));
    await waitFor(() => expect(change).toHaveBeenLastCalledWith(expect.objectContaining({ tag: ['support', 'billing'], label: [], page: 1 })));
    expect(valueOption('support')).toHaveAttribute('aria-checked', 'true');
    expect(valueOption('billing')).toHaveAttribute('aria-checked', 'true');
    // Still one Tag row: the property list offers Tag no second time.
    closePanel(valueTrigger('tag'));
    fireEvent.click(screen.getByRole('button', { name: 'Add filter' }));
    fireEvent.click(screen.getByRole('button', { name: 'Property' }));
    expect(document.querySelector('[data-filter-property-option="tag"]')).toBeNull();
    expect(document.querySelector('[data-filter-property-option="label"]')).not.toBeNull();
  });

  it('takes several typed tags on the Tag row while no loaded row has a tag to suggest', async () => {
    const change = renderLibrary(START, [contextRow({ tags: [] })]);
    fireEvent.click(filterButton());
    pickProperty('tag');
    // The value list, not a text box, so "+ Specify" takes one tag after another.
    expect(screen.queryByPlaceholderText('Enter text...')).toBeNull();
    pickValue('tag', 'finance', { typed: true });
    await waitFor(() => expect(change).toHaveBeenLastCalledWith(expect.objectContaining({ tag: ['finance'], page: 1 })));
    fireEvent.change(screen.getByPlaceholderText('Search values...'), { target: { value: 'billing' } });
    fireEvent.click(valueOption('billing'));
    await waitFor(() => expect(change).toHaveBeenLastCalledWith(expect.objectContaining({ tag: ['finance', 'billing'], label: [], page: 1 })));
  });

  it('adds a tag and a label from the Query tab to the Tag and Label tokens, one token each', async () => {
    const change = renderLibrary({ ...START, tag: ['support'], label: ['production'] });
    fireEvent.click(filterButton());
    fireEvent.click(screen.getByRole('tab', { name: 'Query' }));
    const input = () => screen.getByRole('combobox');
    // One step: type, take the highlighted option, wait for the next phase.
    const step = async (typed, nextPlaceholder) => {
      fireEvent.focus(input());
      fireEvent.change(input(), { target: { value: typed } });
      fireEvent.keyDown(input(), { key: 'ArrowDown' });
      fireEvent.keyDown(input(), { key: 'Enter' });
      await waitFor(() => expect(input()).toHaveAttribute('placeholder', nextPlaceholder));
    };
    await step('Tag', 'pick operator...');
    await step('equals', 'type or pick value...');
    fireEvent.change(input(), { target: { value: 'billing' } });
    fireEvent.keyDown(input(), { key: 'Enter' });
    await waitFor(() => expect(change).toHaveBeenLastCalledWith(expect.objectContaining({ tag: ['support', 'billing'], label: ['production'], page: 1 })));
    const tokens = () => [...document.querySelectorAll('.MuiAutocomplete-root .MuiChip-root')].map((token) => token.textContent);
    expect(tokens().filter((text) => text.startsWith('Tag '))).toEqual(['Tag equals support – billing']);
    // Label's values are fixed, and its token is a list too.
    await step('Label', 'pick operator...');
    await step('equals', 'pick value...');
    await step('staging', 'add filter...');
    await waitFor(() => expect(change).toHaveBeenLastCalledWith(expect.objectContaining({ tag: ['support', 'billing'], label: ['production', 'staging'], page: 1 })));
    expect(tokens().filter((text) => text.startsWith('Label '))).toEqual(['Label equals production – staging']);
    expect(screen.queryByText(/was not added/)).toBeNull();
  });

  it('filters by a label from the Label row, and by two, from page 1', async () => {
    const change = renderLibrary();
    fireEvent.click(filterButton());
    pickProperty('label');
    fireEvent.click(valueTrigger('label'));
    expect(valueOption('production')).not.toBeNull();
    expect(valueOption('staging')).toHaveAttribute('role', 'checkbox');
    fireEvent.click(valueOption('staging'));
    await waitFor(() => expect(change).toHaveBeenLastCalledWith(expect.objectContaining({ label: ['staging'], tag: [], page: 1 })));
    fireEvent.click(valueOption('production'));
    await waitFor(() => expect(change).toHaveBeenLastCalledWith(expect.objectContaining({ label: ['staging', 'production'], tag: [], page: 1 })));
  });

  it('shows a chip for an active tag and label, and × removes one from page 1, keeping the rest', () => {
    const filters = { ...START, search: 'support', tag: ['support'], label: ['staging'] };
    const change = renderLibrary(filters);
    expect(chip('tag')).toHaveTextContent(/Tag\s*=\s*support/);
    expect(chip('label')).toHaveTextContent(/Label\s*=\s*staging/);
    // As on Tracing the pill reads "Filter" alone with its dot; its name keeps the count.
    expect(filterButton()).toHaveTextContent(/^Filter$/);
    expect(filterButton()).toHaveAccessibleName('Filter, 2 active');
    expect(filterDot()).not.toBeNull();
    removeChip('tag');
    expect(change).toHaveBeenLastCalledWith({ ...filters, tag: [], page: 1 });
    removeChip('label');
    expect(change).toHaveBeenLastCalledWith({ ...filters, label: [], page: 1 });
  });

  it('shows two tags and two labels as one chip each, "is one of" the list, and × takes the whole list', () => {
    const filters = { ...START, tag: ['support', 'billing'], label: ['production', 'staging'] };
    const change = renderLibrary(filters);
    expect(chip('tag')).toHaveTextContent(/Tag\s*is one of\s*support, billing/);
    expect(chip('label')).toHaveTextContent(/Label\s*is one of\s*production, staging/);
    // One row per field, so the pill counts two.
    expect(filterButton()).toHaveAccessibleName('Filter, 2 active');
    removeChip('tag');
    expect(change).toHaveBeenLastCalledWith({ ...filters, tag: [], page: 1 });
  });

  it('opens the panel from a two-tag chip with both tags on the Tag row', async () => {
    renderLibrary({ ...START, tag: ['support', 'billing'] }, [contextRow({ tags: ['support', 'billing'] })]);
    fireEvent.click(chip('tag'));
    await waitFor(() => expect(valueTrigger('tag')).toHaveTextContent(/support/));
    expect(valueTrigger('tag')).toHaveTextContent(/billing/);
    fireEvent.click(valueTrigger('tag'));
    expect(valueOption('support')).toHaveAttribute('aria-checked', 'true');
    expect(valueOption('billing')).toHaveAttribute('aria-checked', 'true');
  });

  it('clears the tag and the label from the chips row and keeps the search text', () => {
    const filters = { ...START, search: 'support', tag: ['support'], label: ['production'] };
    const change = renderLibrary(filters);
    fireEvent.click(document.querySelector('[data-filter-chips-action="clear"]'));
    expect(change).toHaveBeenLastCalledWith({ ...filters, tag: [], label: [], page: 1 });
    expect(change.mock.lastCall[0].search).toBe('support');
    expect(searchBox()).toHaveValue('support');
  });

  it('opens the Filter panel from a chip, holding the chip\'s value, and from +', async () => {
    renderLibrary({ ...START, tag: ['support'] });
    fireEvent.click(chip('tag'));
    expect(filterButton()).toHaveAttribute('aria-expanded', 'true');
    // The panel's Tag row holds the current tag.
    await waitFor(() => expect(valueTrigger('tag')).toHaveTextContent('support'));
    closePanel(valueTrigger('tag'));
    await waitFor(() => expect(filterButton()).toHaveAttribute('aria-expanded', 'false'));
    fireEvent.click(chipsPlus());
    expect(filterButton()).toHaveAttribute('aria-expanded', 'true');
  });

  it('anchors the panel at the chip or + that opened it, and under Filter otherwise', async () => {
    renderLibrary({ ...START, tag: ['support'], label: ['staging'] });
    const anchor = () => panelProps.last.anchorEl;
    const close = async () => {
      closePanel(screen.getByRole('tab', { name: 'Basic' }));
      await waitFor(() => expect(filterButton()).toHaveAttribute('aria-expanded', 'false'));
    };
    fireEvent.click(chip('tag'));
    expect(panelProps.last.open).toBe(true);
    expect(anchor()).toBe(chip('tag'));
    await close();
    const plus = chipsPlus();
    fireEvent.click(plus);
    expect(panelProps.last.open).toBe(true);
    expect(anchor()).toBe(plus);
    await close();
    // The Filter button passes no anchor, so the panel opens under it.
    fireEvent.click(filterButton());
    expect(panelProps.last.open).toBe(true);
    expect(anchor()).toBe(filterButton());
    await close();
    // Removing a chip forgets the chip the panel last opened at.
    fireEvent.click(chip('label'));
    expect(anchor()).toBe(chip('label'));
    await close();
    removeChip('label');
    expect(anchor()).toBe(filterButton());
  });

  it('moves the open panel under Filter when a value cleared in it takes away the chip it opened at', async () => {
    // Real state this time, so the cleared label's chip leaves the page.
    function StatefulLibrary() {
      const [filters, setFilters] = useState({ ...START, tag: ['support'], label: ['staging'] });
      return <ContextLibraryView scopeKey={scopeKey} query={{ scopeKey, data: { count: 1, page: 1, pageSize: 25, results: [contextRow()] } }} filters={filters} onFilterChange={setFilters} importActions={{ onCreate: vi.fn() }} />;
    }
    render(<StatefulLibrary />);
    fireEvent.click(chip('label'));
    expect(panelProps.last.anchorEl).toBe(chip('label'));
    // Clicking the picked label again takes it off the list, which leaves the Label row empty.
    fireEvent.click(valueTrigger('label'));
    fireEvent.click(valueOption('staging'));
    await waitFor(() => expect(chip('label')).toBeNull());
    expect(chip('tag')).not.toBeNull();
    expect(panelProps.last.open).toBe(true);
    expect(panelProps.last.anchorEl).toBe(filterButton());
  });

  it('keeps the toolbar and a loader, never the first-run page, while an empty earlier answer stands in', () => {
    render(<ContextLibraryView scopeKey={scopeKey} query={{ scopeKey, isPlaceholderData: true, isFetching: true, data: { count: 0, page: 1, pageSize: 25, results: [] } }} filters={START} onFilterChange={vi.fn()} importActions={{ onCreate: vi.fn() }} />);
    expect(screen.queryByText('Create your first agent context')).toBeNull();
    expect(screen.queryByText('No contexts match these filters')).toBeNull();
    expect(searchBox()).toBeInTheDocument();
    expect(document.querySelector('[aria-busy="true"]')).not.toBeNull();
    // One loader per wait: no "Updating…" badge over the skeleton.
    expect(screen.queryByText('Updating…')).toBeNull();
  });

  it('sorts from the Name and Updated headers, from page 1', () => {
    const change = renderLibrary();
    // The controller's newest-update-first order marks the Updated header; Production and Latest do not sort.
    expect(columnHeader('Updated')).toHaveAttribute('aria-sort', 'descending');
    expect(columnHeader('Name')).not.toHaveAttribute('aria-sort');
    for (const name of ['Production', 'Latest']) expect(within(columnHeader(name)).queryByRole('button')).toBeNull();
    fireEvent.click(sortButton('Name'));
    expect(change).toHaveBeenLastCalledWith({ ...START, sort: 'name', order: 'asc', page: 1 });
    // The sorted header flips its order: oldest update first.
    fireEvent.click(sortButton('Updated'));
    expect(change).toHaveBeenLastCalledWith({ ...START, sort: 'updated', order: 'asc', page: 1 });
  });

  it('flips the order of the sorted Name header', () => {
    const change = renderLibrary({ ...START, sort: 'name', order: 'asc' });
    expect(columnHeader('Name')).toHaveAttribute('aria-sort', 'ascending');
    expect(columnHeader('Updated')).not.toHaveAttribute('aria-sort');
    fireEvent.click(sortButton('Name'));
    expect(change).toHaveBeenLastCalledWith({ ...START, sort: 'name', order: 'desc', page: 1 });
  });

  describe('Save on the chips row', () => {
    const key = savedFiltersKey(scopeKey);
    const saved = () => JSON.parse(localStorage.getItem(key));
    // Real state, so a saved and then changed filter shows on screen.
    const renderStateful = (initial) => {
      function StatefulLibrary() {
        const [filters, setFilters] = useState(initial);
        return <ContextLibraryView scopeKey={scopeKey} query={{ scopeKey, data: { count: 1, page: 1, pageSize: 25, results: [contextRow()] } }} filters={filters} onFilterChange={setFilters} importActions={{ onCreate: vi.fn() }} />;
      }
      render(<StatefulLibrary />);
    };

    it('saves the tag and label for this scope, hides the chips until they change, and Clear forgets them', async () => {
      renderStateful({ ...START, search: 'refund', tag: ['support'], label: ['staging'] });
      fireEvent.click(saveButton());
      expect(enqueueSnackbar).toHaveBeenCalledWith('Filters saved', { variant: 'success' });
      // The tag and label lists only: never the search text, sort or page.
      expect(saved()).toEqual({ tag: ['support'], label: ['staging'] });
      // As on Tracing the chips row hides, and the pill still marks the filters.
      expect(chip('tag')).toBeNull();
      expect(filterButton()).toHaveAccessibleName('Filter, 2 active');
      // The hidden row took the focused Save with it, so the Filter pill has the focus.
      expect(filterButton()).toHaveFocus();
      // Their first change brings the chips row back: a second label joins the first.
      fireEvent.click(filterButton());
      fireEvent.click(valueTrigger('label'));
      fireEvent.click(valueOption('production'));
      await waitFor(() => expect(chip('label')).toHaveTextContent(/Label\s*is one of\s*staging, production/));
      expect(chip('tag')).not.toBeNull();
      closePanel(valueTrigger('label'));
      closePanel(valueTrigger('label'));
      await waitFor(() => expect(filterButton()).toHaveAttribute('aria-expanded', 'false'));
      // The chips row's Clear forgets the saved ones, as on Tracing.
      fireEvent.click(document.querySelector('[data-filter-chips-action="clear"]'));
      expect(localStorage.getItem(key)).toBeNull();
      expect(chip('tag')).toBeNull();
    });

    it('opens with the chips row hidden while the filters on screen are the saved ones', () => {
      // An entry saved before tag and label took lists holds one string each; it reads as lists of one.
      localStorage.setItem(key, JSON.stringify({ tag: 'support', label: '' }));
      renderStateful({ ...START, tag: ['support'], label: [] });
      expect(chip('tag')).toBeNull();
      expect(filterButton()).toHaveAccessibleName('Filter, 1 active');
    });

    it('saves two tags and two labels, and opens with the chips row hidden while they are on screen', () => {
      const filters = { ...START, tag: ['support', 'billing'], label: ['production', 'staging'] };
      const view = render(<ContextLibraryView scopeKey={scopeKey} query={{ scopeKey, data: { count: 1, page: 1, pageSize: 25, results: [contextRow()] } }} filters={filters} onFilterChange={vi.fn()} importActions={{ onCreate: vi.fn() }} />);
      fireEvent.click(saveButton());
      expect(saved()).toEqual({ tag: ['support', 'billing'], label: ['production', 'staging'] });
      expect(readSavedFilters(key)).toEqual({ tag: ['support', 'billing'], label: ['production', 'staging'] });
      view.unmount();
      renderStateful(filters);
      expect(chip('tag')).toBeNull();
      expect(filterButton()).toHaveAccessibleName('Filter, 2 active');
    });

    it('forgets the saved filters with the empty list\'s Clear filters, since the chips row is hidden', () => {
      localStorage.setItem(key, JSON.stringify({ tag: ['missing'] }));
      const change = renderLibrary({ ...START, tag: ['missing'], label: [] }, []);
      expect(chip('tag')).toBeNull();
      fireEvent.click(screen.getByRole('button', { name: 'Clear filters' }));
      expect(localStorage.getItem(key)).toBeNull();
      expect(change).toHaveBeenLastCalledWith({ ...START, search: '', tag: [], label: [], page: 1 });
    });

    it('says so, and keeps the chips row, when the browser won\'t store the filters', () => {
      renderLibrary({ ...START, tag: ['support'] });
      const setItem = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('QuotaExceededError'); });
      try {
        fireEvent.click(saveButton());
        expect(enqueueSnackbar).toHaveBeenCalledWith("Couldn't save filters in this browser.", { variant: 'error' });
        expect(enqueueSnackbar).not.toHaveBeenCalledWith('Filters saved', expect.anything());
        expect(chip('tag')).not.toBeNull();
      } finally {
        setItem.mockRestore();
      }
    });

    it('starts the controller\'s library from the filters saved for its scope, and nothing else', async () => {
      controller.rows = [contextRow()];
      // The controller's scope key: the Skills identity, the screen and the library.
      localStorage.setItem(savedFiltersKey('org:workspace:author:agent_context:library'), JSON.stringify({ tag: ['support', 'billing'], label: ['production'], search: 'refund', page: 3 }));
      render(<ContextAuthoringController mode="library" />);
      // The first request already carries them, as lists; the search, sort and paging start fresh.
      expect(controller.filters).toEqual({ page: 1, pageSize: 25, sort: 'updated', order: 'desc', tag: ['support', 'billing'], label: ['production'] });
      expect(chip('tag')).toBeNull();
      expect(filterButton()).toHaveAccessibleName('Filter, 2 active');
      // A change brings the chips row back: a second label joins the first.
      fireEvent.click(filterButton());
      fireEvent.click(valueTrigger('label'));
      fireEvent.click(valueOption('staging'));
      await waitFor(() => expect(controller.filters).toMatchObject({ tag: ['support', 'billing'], label: ['production', 'staging'], page: 1 }));
      await waitFor(() => expect(chip('label')).toHaveTextContent(/Label\s*is one of\s*production, staging/));
      expect(chip('tag')).toHaveTextContent(/Tag\s*is one of\s*support, billing/);
    });

    it('starts the controller\'s library from a tag and label saved before they took lists', () => {
      localStorage.setItem(savedFiltersKey('org:workspace:author:agent_context:library'), JSON.stringify({ tag: 'support', label: 'production' }));
      render(<ContextAuthoringController mode="library" />);
      expect(controller.filters).toEqual({ page: 1, pageSize: 25, sort: 'updated', order: 'desc', tag: ['support'], label: ['production'] });
    });

    it('forgets the saved filters when the panel\'s Clear all empties it, so the controller\'s next library starts with none', async () => {
      // The view under the controller's own scope key, with real state.
      const controllerScope = 'org:workspace:author:agent_context:library';
      const controllerKey = savedFiltersKey(controllerScope);
      function StatefulLibrary() {
        const [filters, setFilters] = useState({ ...START, tag: ['support'], label: ['staging'] });
        return <ContextLibraryView scopeKey={controllerScope} query={{ scopeKey: controllerScope, data: { count: 1, page: 1, pageSize: 25, results: [contextRow()] } }} filters={filters} onFilterChange={setFilters} importActions={{ onCreate: vi.fn() }} />;
      }
      const view = render(<StatefulLibrary />);
      fireEvent.click(saveButton());
      expect(JSON.parse(localStorage.getItem(controllerKey))).toEqual({ tag: ['support'], label: ['staging'] });
      expect(chip('tag')).toBeNull();
      // The chips row is hidden, so the panel's own Clear all is the way to clear them.
      fireEvent.click(filterButton());
      fireEvent.click(document.querySelector('[data-filter-panel-action="clear"]'));
      expect(localStorage.getItem(controllerKey)).toBeNull();
      await waitFor(() => expect(filterButton()).toHaveAccessibleName('Filter'));
      view.unmount();
      controller.rows = [contextRow()];
      render(<ContextAuthoringController mode="library" />);
      expect(controller.filters).toEqual({ page: 1, pageSize: 25, sort: 'updated', order: 'desc', tag: [], label: [] });
      expect(filterButton()).toHaveAccessibleName('Filter');
    });

    it('starts the controller\'s library with no filters when another scope saved them', () => {
      localStorage.setItem(savedFiltersKey('org:workspace:someone-else:agent_context:library'), JSON.stringify({ tag: ['support'] }));
      render(<ContextAuthoringController mode="library" />);
      expect(controller.filters).toEqual({ page: 1, pageSize: 25, sort: 'updated', order: 'desc', tag: [], label: [] });
    });
  });

  describe('on a phone', () => {
    afterEach(() => vi.unstubAllGlobals());

    it('sorts the stacked rows from a Sort by select with the orders the headers offer', () => {
      phoneScreen();
      const change = renderLibrary();
      const sortBy = () => screen.getByRole('combobox', { name: 'Sort by' });
      // The stacked rows hide the headers, and their sort buttons with them; the select names the current order.
      expect(sortBy()).toHaveTextContent('Recently updated');
      expect(screen.queryByRole('button', { name: 'Name' })).toBeNull();
      fireEvent.mouseDown(sortBy());
      expect(screen.getAllByRole('option').map((option) => option.textContent)).toEqual(['Recently updated', 'Least recently updated', 'Name A to Z', 'Name Z to A']);
      fireEvent.click(screen.getByRole('option', { name: 'Name Z to A' }));
      expect(change).toHaveBeenLastCalledWith({ ...START, sort: 'name', order: 'desc', page: 1 });
    });
  });
});

describe('contextFilters', () => {
  it('offers Tag and Label, each on one row with several values and "is one of" only', () => {
    const [tag, label] = filterFields({ tags: ['support', 'billing', 'support', '', undefined], label: 'canary' });
    expect(tag).toMatchObject({ id: 'tag', label: 'Tag', type: 'enum', operators: ['in'], multiple: true, allowCustomValue: true, caseSensitive: true, rowGroup: 'tag' });
    expect(tag.options.map((option) => option.value)).toEqual(['billing', 'support']);
    expect(label).toMatchObject({ id: 'label', label: 'Label', type: 'enum', operators: ['in'], multiple: true, rowGroup: 'label' });
    // production and staging, plus the current label when it is neither.
    expect(label.options.map((option) => option.value)).toEqual(['production', 'staging', 'canary']);
    expect(filterFields().map((field) => field.id)).toEqual(['tag', 'label']);
    expect(filterFields({ label: 'staging' })[1].options.map((option) => option.value)).toEqual(['production', 'staging']);
    // Every current label gets its option, once.
    expect(filterFields({ label: ['canary', 'staging', 'beta', 'canary'] })[1].options.map((option) => option.value)).toEqual(['production', 'staging', 'canary', 'beta']);
  });

  it('puts Tag under Context and Label under Release in the picker\'s sidebar, each with a Solar icon', () => {
    expect(filterFields().map((field) => field.category)).toEqual(['context', 'release']);
    expect(FILTER_CATEGORY_LABELS).toEqual({ context: 'Context', release: 'Release' });
    for (const key of Object.keys(FILTER_CATEGORY_LABELS)) expect(FILTER_CATEGORY_ICONS[key]).toMatch(/^solar:[a-z0-9-]+-linear$/);
  });

  describe('saved filters', () => {
    const KEY = savedFiltersKey('org:workspace:author:agent_context:library');
    // A browser's localStorage, as far as these helpers use it, and one that refuses storage.
    const memoryStorage = (entries = {}) => {
      const data = new Map(Object.entries(entries));
      return { data, getItem: (name) => (data.has(name) ? data.get(name) : null), setItem: (name, value) => data.set(name, String(value)), removeItem: (name) => data.delete(name) };
    };
    const refusing = { getItem() { throw new Error('SecurityError'); }, setItem() { throw new Error('QuotaExceededError'); }, removeItem() { throw new Error('SecurityError'); } };

    it('names this screen and the scope', () => {
      expect(KEY).toBe('skills.contexts.filters:org:workspace:author:agent_context:library');
      expect(savedFiltersKey('')).toBeNull();
    });

    it('stores the tag and label lists alone and reads them back checked as panel rows are', () => {
      const storage = memoryStorage();
      expect(writeSavedFilters(KEY, { page: 3, search: 'refund', sort: 'name', tag: [' support '], label: ['staging'] }, { storage })).toBe(true);
      expect(JSON.parse(storage.data.get(KEY))).toEqual({ tag: ['support'], label: ['staging'] });
      expect(readSavedFilters(KEY, { storage })).toEqual({ tag: ['support'], label: ['staging'] });
      removeSavedFilters(KEY, { storage });
      expect(storage.data.has(KEY)).toBe(false);
      // An edited entry gives back only string tags and labels.
      storage.data.set(KEY, JSON.stringify({ tag: { name: 'support' }, label: ' production ', search: 'refund' }));
      expect(readSavedFilters(KEY, { storage })).toEqual({ tag: [], label: ['production'] });
    });

    it('stores two tags and two labels, and reads an entry saved before they took lists', () => {
      const storage = memoryStorage();
      writeSavedFilters(KEY, { tag: ['support', 'billing', 'support'], label: ['production', 'staging'] }, { storage });
      expect(JSON.parse(storage.data.get(KEY))).toEqual({ tag: ['support', 'billing'], label: ['production', 'staging'] });
      expect(readSavedFilters(KEY, { storage })).toEqual({ tag: ['support', 'billing'], label: ['production', 'staging'] });
      // A list keeps its strings with text; an older entry's one string is a list of one.
      storage.data.set(KEY, JSON.stringify({ tag: ['support', 3, ' ', null, ' billing '], label: 'staging' }));
      expect(readSavedFilters(KEY, { storage })).toEqual({ tag: ['support', 'billing'], label: ['staging'] });
    });

    it.each([
      ['nothing', null],
      ['not JSON', '{tag'],
      ['a list', JSON.stringify(['support'])],
      ['no tag or label', JSON.stringify({ tag: ' ', label: '' })],
      ['empty lists', JSON.stringify({ tag: [], label: [' ', 3] })],
    ])('brings back nothing from %s', (_name, stored) => {
      expect(readSavedFilters(KEY, { storage: memoryStorage(stored === null ? {} : { [KEY]: stored }) })).toBeNull();
    });

    it('does nothing, and says so, where the browser refuses storage', () => {
      expect(writeSavedFilters(KEY, { tag: ['support'] }, { storage: refusing })).toBe(false);
      expect(readSavedFilters(KEY, { storage: refusing })).toBeNull();
      expect(() => removeSavedFilters(KEY, { storage: refusing })).not.toThrow();
      expect(writeSavedFilters(null, { tag: ['support'] }, { storage: memoryStorage() })).toBe(false);
    });
  });

  it('turns filters into panel rows and chips, and panel rows back into tag and label lists', () => {
    // A pick-several string row with the list operator; one value, or the older single string, is a list of one.
    expect(filtersToRows({ tag: ['support'], label: [] })).toEqual([{ field: 'tag', fieldType: 'string', operator: 'in', value: ['support'] }]);
    expect(filtersToRows({ tag: 'support', label: '' })).toEqual(filtersToRows({ tag: ['support'] }));
    expect(filterChips({ tag: [], label: ['production'] })).toEqual([{ key: 'label', column_id: 'label', display_name: 'Label', filter_config: { filter_type: 'text', filter_op: 'in', filter_value: ['production'] } }]);
    // The panel's own clear sends null.
    expect(rowsToFilters(null)).toEqual({ tag: [], label: [] });
    // A row from the value list holds a list; a typed Tag row (no tag to suggest) holds one string.
    expect(rowsToFilters([{ field: 'tag', value: [' Finance '] }, { field: 'label', value: 'staging' }, { field: 'search', value: ['x'] }])).toEqual({ tag: ['Finance'], label: ['staging'] });
  });

  it('keeps every tag and label on one row and one chip each, trimmed, once each and within the server\'s limit', () => {
    const filters = { tag: ['support', ' billing ', 'support', ''], label: ['production', 'staging'] };
    expect(filtersToRows(filters)).toEqual([
      { field: 'tag', fieldType: 'string', operator: 'in', value: ['support', 'billing'] },
      { field: 'label', fieldType: 'string', operator: 'in', value: ['production', 'staging'] },
    ]);
    expect(filterChips(filters).map((item) => [item.key, item.filter_config.filter_op, item.filter_config.filter_value])).toEqual([['tag', 'in', ['support', 'billing']], ['label', 'in', ['production', 'staging']]]);
    expect(rowsToFilters(filtersToRows(filters))).toEqual({ tag: ['support', 'billing'], label: ['production', 'staging'] });
    expect(filterLists({ tag: 'support' })).toEqual({ tag: ['support'], label: [] });
    const many = Array.from({ length: LIMITS.MAX_TAGS + 2 }, (_, index) => `t${index}`);
    expect(rowsToFilters([{ field: 'tag', value: many }]).tag).toEqual(many.slice(0, LIMITS.MAX_TAGS));
  });
});
