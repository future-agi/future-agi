import type { LiveRunCounts, LiveRunSnapshot } from './helpers';

export function validateLiveCountsInvariant(counts: LiveRunCounts, sampleLabel?: string): void;
export function validateSnapshotInvariants(snapshot: LiveRunSnapshot, sampleLabel?: string): void;
export function validateNoListenUrlLeaked(
  payload: unknown,
  label?: string,
  forbiddenSentinels?: string[],
): void;

export interface SnapshotMonitorController {
  samples: LiveRunSnapshot[];
  failures: Error[];
  handleResponse: (response: {
    request: () => { method: () => string };
    status: () => number;
    url: () => string;
    json: () => Promise<unknown>;
  }) => void;
  flush: () => Promise<void>;
  assertClean: (options?: { minSamples?: number }) => Promise<LiveRunSnapshot[]>;
}

export function createSnapshotMonitorController(expectedPath: string): SnapshotMonitorController;
