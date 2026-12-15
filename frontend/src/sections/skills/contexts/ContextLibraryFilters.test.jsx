import { afterEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'react';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { render } from 'src/utils/test-utils';
import ContextLibraryView from './ContextLibraryView';
import { filterChips, filterFields, filtersToRows, rowsToFilters } from './contextFilters';

// Presentation-only role signal; an author in the Skills scope (the server stays the authority).
vi.mock('../utils/access', () => ({ useSkillsAccess: () => ({ ready: true, sameScope: true, isViewer: false, canWrite: true, canAdmin: false }) }));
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
    expect(filterButton()).toHaveTextContent(/^Filter$/);
    // Tag and Label are rows in the Filter panel and the headers sort, so no other control sits beside the box.
    for (const name of ['Tag', 'Label', 'Sort', 'Sort by']) expect(screen.queryByRole('combobox', { name })).toBeNull();
    // No chips row while nothing is set.
    expect(document.querySelector('[data-filter-chip-column]')).toBeNull();
  });

  it('opens the panel on Basic | Query from the Filter button, without Ask AI, offering Tag and Label only', () => {
    renderLibrary();
    fireEvent.click(filterButton());
    expect(filterButton()).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByRole('tab', { name: 'Basic' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tab', { name: 'Query' })).toBeInTheDocument();
    // No Skills backend turns a sentence into these filters.
    expect(screen.queryByPlaceholderText(/Ask AI/)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Property' }));
    expect([...document.querySelectorAll('[data-filter-property-option]')].map((option) => option.getAttribute('data-filter-property-option'))).toEqual(['tag', 'label']);
  });

  it('suggests the rows\' tags, one tag at a time', () => {
    renderLibrary();
    fireEvent.click(filterButton());
    pickProperty('tag');
    fireEvent.click(valueTrigger('tag'));
    expect(valueOption('support')).not.toBeNull();
    // The list API takes one exact tag.
    expect(valueOption('support')).toHaveAttribute('role', 'radio');
  });

  it('filters by a typed tag from the Tag row, from page 1', async () => {
    const change = renderLibrary();
    fireEvent.click(filterButton());
    pickProperty('tag');
    // "+ Specify" takes a tag no loaded row has.
    pickValue('tag', 'finance', { typed: true });
    // The panel has no Apply button: a picked value applies at once.
    await waitFor(() => expect(change).toHaveBeenLastCalledWith(expect.objectContaining({ tag: 'finance', label: '', page: 1 })));
    expect(change.mock.lastCall[0]).toMatchObject({ pageSize: 25, sort: 'updated', order: 'desc' });
  });

  it('filters by a label from the Label row, from page 1', async () => {
    const change = renderLibrary();
    fireEvent.click(filterButton());
    pickProperty('label');
    fireEvent.click(valueTrigger('label'));
    expect(valueOption('production')).not.toBeNull();
    expect(valueOption('staging')).toHaveAttribute('role', 'radio');
    fireEvent.click(valueOption('staging'));
    await waitFor(() => expect(change).toHaveBeenLastCalledWith(expect.objectContaining({ label: 'staging', tag: '', page: 1 })));
  });

  it('shows a chip for an active tag and label, and × removes one from page 1, keeping the rest', () => {
    const filters = { ...START, search: 'support', tag: 'support', label: 'staging' };
    const change = renderLibrary(filters);
    expect(chip('tag')).toHaveTextContent(/Tag\s*=\s*support/);
    expect(chip('label')).toHaveTextContent(/Label\s*=\s*staging/);
    expect(filterButton()).toHaveTextContent('Filter2');
    removeChip('tag');
    expect(change).toHaveBeenLastCalledWith({ ...filters, tag: '', page: 1 });
    removeChip('label');
    expect(change).toHaveBeenLastCalledWith({ ...filters, label: '', page: 1 });
  });

  it('clears the tag and the label from the chips row and keeps the search text', () => {
    const filters = { ...START, search: 'support', tag: 'support', label: 'production' };
    const change = renderLibrary(filters);
    fireEvent.click(document.querySelector('[data-filter-chips-action="clear"]'));
    expect(change).toHaveBeenLastCalledWith({ ...filters, tag: '', label: '', page: 1 });
    expect(change.mock.lastCall[0].search).toBe('support');
    expect(searchBox()).toHaveValue('support');
  });

  it('opens the Filter panel from a chip, holding the chip\'s value, and from +', async () => {
    renderLibrary({ ...START, tag: 'support' });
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
    renderLibrary({ ...START, tag: 'support', label: 'staging' });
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
      const [filters, setFilters] = useState({ ...START, tag: 'support', label: 'staging' });
      return <ContextLibraryView scopeKey={scopeKey} query={{ scopeKey, data: { count: 1, page: 1, pageSize: 25, results: [contextRow()] } }} filters={filters} onFilterChange={setFilters} importActions={{ onCreate: vi.fn() }} />;
    }
    render(<StatefulLibrary />);
    fireEvent.click(chip('label'));
    expect(panelProps.last.anchorEl).toBe(chip('label'));
    // Clicking the picked label again clears the Label row.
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
  it('offers Tag and Label, each with one equals-only value', () => {
    const [tag, label] = filterFields({ tags: ['support', 'billing', 'support', '', undefined], label: 'canary' });
    expect(tag).toMatchObject({ id: 'tag', label: 'Tag', type: 'enum', operators: ['equals'], multiple: false, allowCustomValue: true, caseSensitive: true, rowGroup: 'tag' });
    expect(tag.options.map((option) => option.value)).toEqual(['billing', 'support']);
    expect(label).toMatchObject({ id: 'label', label: 'Label', type: 'enum', operators: ['equals'], multiple: false, rowGroup: 'label' });
    // production and staging, plus the current label when it is neither.
    expect(label.options.map((option) => option.value)).toEqual(['production', 'staging', 'canary']);
    expect(filterFields().map((field) => field.id)).toEqual(['tag', 'label']);
    expect(filterFields({ label: 'staging' })[1].options.map((option) => option.value)).toEqual(['production', 'staging']);
  });

  it('turns filters into panel rows and chips, and panel rows back into one tag and one label', () => {
    expect(filtersToRows({ tag: 'support', label: '' })).toEqual([{ field: 'tag', fieldType: 'categorical', operator: 'equals', value: ['support'] }]);
    expect(filterChips({ tag: '', label: 'production' })).toEqual([{ key: 'label', column_id: 'label', display_name: 'Label', filter_config: { filter_type: 'text', filter_op: 'in', filter_value: ['production'] } }]);
    // The panel's own clear sends null.
    expect(rowsToFilters(null)).toEqual({ tag: '', label: '' });
    expect(rowsToFilters([{ field: 'tag', value: [' Finance '] }, { field: 'label', value: 'staging' }, { field: 'search', value: ['x'] }])).toEqual({ tag: 'Finance', label: 'staging' });
  });
});
