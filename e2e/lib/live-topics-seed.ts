import { fileURLToPath } from 'node:url';
import { resolveBackendContainer, runSeedScript, seedSuffix } from './simulate-seed';

/** How a session ended, as a reading of it says (tracer/models/topics.py FactOutcome). */
export type SessionOutcome = 'resolved' | 'partially_resolved' | 'escalated' | 'unresolved' | 'abandoned' | 'unclear';

/** A session stored in the project already, as Topics read it. */
export interface ReadSession {
  /** Its canonical id: `trace_session_id` in TrajectDB `curated_trace_sessions`. */
  id: string;
  /** When it started, ISO 8601. */
  startedAt: string;
  outcome: SessionOutcome;
  /** What it was about, in the reading's words. */
  summary: string;
  /** What went wrong in it, in the reading's words. */
  failure?: string;
}

export interface TopicSeed {
  name: string;
  /** The grouping: "want" (What users want) unless given. */
  lens?: 'want' | 'short' | 'feel';
  sessions: ReadSession[];
}

/**
 * Turns live Topics on for a project whose sessions are stored, each session read and sorted into the
 * topics given, as a finished setup leaves it: the stack's model only echoes, so it can neither tell
 * how a session ended nor name a topic. See e2e/lib/live_topics_seed.py. Everything after that is the
 * product's: the pages, their counts, and what is made from a topic's sessions, which are real ones.
 *
 * Send the sessions through the collector first and read their ids from TrajectDB. A session left out
 * here stays unsorted, as one sent after the setup does. The stack must run live Topics
 * (lib/topics-live.ts). Turn Topics off in the project when the flow is done
 * (flows/insights-hub/loop-steps.ts stopLoop): the sweep looks at every live project every 90 seconds.
 */
export function seedLiveTopics(opts: {
  organizationId: string;
  projectId: string;
  topics: TopicSeed[];
}): { topics: { id: string; name: string; sessions: number }[] } {
  return runSeedScript(
    resolveBackendContainer(),
    fileURLToPath(new URL('./live_topics_seed.py', import.meta.url)),
    `live-topics-seed-${seedSuffix()}.py`,
    {
      SEED_ORG_ID: opts.organizationId,
      SEED_PROJECT_ID: opts.projectId,
      SEED_TOPICS: JSON.stringify(opts.topics.map(({ name, lens = 'want', sessions }) => ({
        name, lens,
        sessions: sessions.map(({ id, startedAt, outcome, summary, failure }) =>
          ({ id, started_at: startedAt, outcome, summary, failure })),
      }))),
    },
  ) as { topics: { id: string; name: string; sessions: number }[] };
}
