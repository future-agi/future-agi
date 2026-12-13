import { test } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { voiceFlow } from './catalog-voice-values.parts';

// The journey is split across five specs so its independent stages run on separate
// workers and shards (catalog-voice-values-{status,fields,routes,scope}.spec.ts).
test('OBS-E2E-008: native and custom voice filters select only the current project calls', {
  tag: ['@flow'],
  annotation: flowAnnotation({ id: 'OBS-E2E-008', area: 'observe',
    userGoal: 'Discover voice-call properties and use their native and custom filters to find exactly the calls belonging to the selected project',
    steps: ['ingest two distinct synthetic calls and scoped non-call/sibling controls',
      "open the project's call table and discover native and custom filter properties",
      'choose call status, identity and numeric filters and read exact matching calls',
      'choose root and child custom suggestions, including multiple and zero matches',
      'clear the filter, inspect the sibling project and refresh the primary call table'],
    backendChecks: [
      'authoritative conversation roots, child spans and non-call controls retain their exact project and actor scope',
      'voice definitions and scoped native/custom values preserve their canonical identities, types and metric eligibility',
      'actual voice UI requests and complete call-list pages return exactly the independently expected calls for positive, multiple, zero and refreshed scopes',
    ],
  }),
}, ({ page, actor, probe }, testInfo) => voiceFlow('discovery', { page, actor, probe }, testInfo));
