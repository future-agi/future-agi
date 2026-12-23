import type { LiveRunCounts, LiveRunSnapshot } from './helpers';

export function validateLiveCountsInvariant(counts: LiveRunCounts, sampleLabel?: string): void;
export function validateSnapshotInvariants(snapshot: LiveRunSnapshot, sampleLabel?: string): void;
export function validateNoListenUrlLeaked(
  payload: unknown,
  label?: string,
  forbiddenSentinels?: string[],
): void;
export function validateNoCapabilityLeakInText(
  text: string,
  label?: string,
  forbiddenSentinels?: string[],
  options?: {
    checkJwt?: boolean;
    checkCapabilityKeys?: boolean;
    checkCapabilityUrls?: boolean;
    staticAssetSourceMode?: boolean;
    exemptJwtValues?: string[];
  },
): void;
export function auditBrowserT17Capture(
  capture: {
    domHtml: string;
    consoleMessages: string[];
    localStorage: Array<[string, string]>;
    sessionStorage: Array<[string, string]>;
    responses: Array<{
      url: string;
      pathname: string;
      contentType: string;
      cacheControl: string;
      bodyText: string;
    }>;
    wsFrames?: Array<{
      url: string;
      pathname: string;
      payloadText: string;
    }>;
  },
  options: {
    label?: string;
    executionId: string;
    sentinel: string;
    allowAuthorizedTrialPath?: boolean;
  },
): {
  domBytes: number;
  consoleMessagesChecked: number;
  localStorageKeysChecked: number;
  sessionStorageKeysChecked: number;
  responsesChecked: number;
  authorizedTrialResponsesChecked: number;
  wsFramesChecked: number;
};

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
