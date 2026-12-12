// Types for journey-transition.mjs (imported by harness/journey-continuity.spec.ts and the journeys spec).
export const PHASES: readonly ['baseline', 'restart', 'replace'];
export const TRANSITION_SERVICES: { restart: string[]; replace: string[] };
export interface Plan { phase: string; services: string[]; argv: string[] | null }
export interface ServiceReceipt { service: string; before: string | null; after: string | null; recreated: boolean }
export interface Receipt {
  schema: 'journey-phase-receipt/v1'; phase: string; project: string; startedAt: string; finishedAt: string;
  sourceDigest: string; contractDigest: string; services: ServiceReceipt[];
}
export function requireDisposableStack(env: Record<string, string | undefined>): void;
export function planTransition(phase: string): Plan;
export function buildReceipt(input: Record<string, any>): Receipt;
export function validateReceiptChain(receipts: Receipt[]): { ok: boolean; problems: string[] };
export function runTransition(phase: string, env: Record<string, string | undefined>,
  deps: { run: (argv: string[]) => string; now?: () => string; write: (name: string, text: string) => void }): Receipt;
