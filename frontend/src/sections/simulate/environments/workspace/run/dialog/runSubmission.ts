import type {
  Piece,
  Split,
  Version,
  VersionPicks,
  Versions,
} from "./runDialog.types";

// A release-backed default is never pinned (the server refuses it); unlike an agent version, only an explicit
// `pickable: false` rules one out.
const pinnable = (version?: Version | null) =>
  Boolean(version) && version?.pickable !== false;

/**
 * What the run starts with, as onSubmit takes it: picks, scenario ids, resolved version ids, seed or null, split or
 * null and left-out ids, then, only as far as there is something to send, trials, credit limit and persona.
 */
export default function runSubmission({
  picks,
  selected,
  defaults,
  scenarioIds,
  leftOut,
  seed,
  split,
  benchmarkTrials,
  maxCredits,
  personaId,
}: {
  picks: VersionPicks;
  selected: Record<Piece, string | null>;
  defaults?: Versions["defaults"];
  scenarioIds?: string[];
  leftOut?: string[];
  seed: string | null;
  split: Split | null;
  // A benchmark release's locked repeats override the trials the run plan holds.
  benchmarkTrials: number | null;
  maxCredits: number | null;
  personaId: string;
}) {
  // Until the environment and suite defaults exist, send only the user's explicit picks.
  const canPinRuns =
    pinnable(defaults?.environment) && pinnable(defaults?.suite);
  const submitted = [
    picks,
    scenarioIds,
    canPinRuns ? selected : picks,
    seed,
    split,
    leftOut,
  ] as const;
  const trials = benchmarkTrials ?? undefined;
  if (personaId) return [...submitted, trials, maxCredits, personaId];
  if (maxCredits != null) return [...submitted, trials, maxCredits];
  if (benchmarkTrials != null) return [...submitted, trials];
  return submitted;
}
