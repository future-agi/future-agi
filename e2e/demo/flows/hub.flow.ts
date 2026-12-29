import { demoFlow } from '../recorder/define';
import { app, made } from '../recorder/target';

const BROWSE = 'sections/omega/hub/HubBrowsePage.jsx';
const FILTERS = 'sections/omega/hub/components/FiltersBar.jsx';
const CARD = 'sections/omega/hub/components/EntryCard.jsx';
const HEADER = 'sections/omega/hub/components/EntryHeader.jsx';
const ENTRY = 'sections/omega/hub/HubEntryPage.jsx';

demoFlow({
  id: 'hub',
  title: 'Omega Hub',
  subtitle: 'Find a reviewed agent, read what it does, and take it with one command.',
  viewports: ['desktop', 'phone'],
  account: 'signed-in',
  models: false,
  steps: [
    {
      name: 'Browse',
      caption: 'The Hub lists agents, teams, apps, workflows, MCP servers, skills and plugins.',
      expected: 'the list of entries with their publishers',
      async run(d) {
        await d.open('/dashboard/hub', app.testId(BROWSE, 'hub-list'));
        await d.see(app.testId(BROWSE, 'hub-list'));
        await d.click(app.testId(FILTERS, 'hub-filter-kind-agent', { source: 'testId={`hub-filter-kind-${kind.value}`}' }));
        await d.see(app.testId(FILTERS, 'hub-result-count'));
      },
    },
    {
      name: 'Search',
      caption: 'A search looks through names, descriptions and tags.',
      expected: 'the entry that was looked for',
      async run(d) {
        const entry = d.env('DEMO_HUB_ENTRY', 'title of a published entry');
        await d.fill(app.testId(BROWSE, 'hub-search'), entry);
        await d.see(app.testId(CARD, 'hub-entry-card-title'), entry);
      },
    },
    {
      name: 'Read the entry',
      caption: 'The page says what the entry does, who published it and what was reviewed.',
      expected: 'the description and the files of the reviewed version',
      async run(d) {
        await d.click(made(d.env('DEMO_HUB_ENTRY', 'title of a published entry')));
        await d.see(app.testId(HEADER, 'hub-entry-title'));
        await d.click(app.testId(ENTRY, 'hub-tab-files'));
        await d.see(app.testId(ENTRY, 'hub-tab-files'));
      },
    },
    {
      name: 'Take it',
      caption: 'One command runs the entry; another adds it to a project.',
      expected: 'the command to copy',
      async run(d) {
        await d.see(app.testId(HEADER, 'hub-cli-run'), 'omega');
      },
    },
  ],
});
