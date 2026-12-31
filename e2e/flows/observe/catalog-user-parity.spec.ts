import { test } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';
import { runUsersParity } from './catalog-user-parity.parts';

// The journey is split over five specs so its slices run on separate workers
// and shards; the companions (catalog-user-parity-{api,native,scalar,structured}
// .spec.ts) run the same seed and checks. All of the journey's checks run once:
// this spec holds the empty Users page, the user detail journey, the foreign
// scope and cursor checks, and the real workspace switch.
test('OBS-E2E-007: Users discovery selects only authorized user activity', {
  tag: ['@flow'],
  annotation: flowAnnotation({ id: 'OBS-E2E-007', area: 'observe',
    userGoal: 'Find a user through supported system/custom filters and navigate to exactly their authorized sessions and traces after changing workspace',
    steps: ['inspect empty Users then ingest an isolated multi-scope cohort',
      'choose native identity and metric filters in project Users',
      'discover typed custom values and select positive, multiple and zero matches',
      'inspect structured, missing and colliding attributes in workspace Users',
      'open the user with the Past 7D window of the list for their sessions and select it for their traces',
      'switch workspace, reopen the same spelling and refresh'],
    backendChecks: [
      'curated user and session identities and authoritative spans equal the independent fixture IDs in each organization, workspace and project',
      'native and custom discovery retain exact identities and typed scoped values, with supported value adapters and explicit unsupported contracts',
      'Users filters and paging return exactly the independently expected user IDs for supported native and custom predicates',
      'the selected user opens exactly its authorized sessions and traces across sibling projects',
      'workspace changes, fresh reads and cursor validation preserve exact destination scope without foreign identities',
    ],
  }),
}, async ({ browser, scopeActors, scopeProbe }, testInfo) =>
  runUsersParity({ browser, scopeActors, scopeProbe }, testInfo, 'journey'));
