// Value-free lifecycle events for the invite cells' mail capture: an event name,
// the process id, wall-clock milliseconds and whether the socket file exists.
// Kept apart from the transport itself, which writes nothing anywhere.
import { existsSync } from 'node:fs';

// Fields are fixed words or counts only (never a recipient, path, body or link):
// `received bytes=<n>`, `poison reason=<constant>`, `setup_refused reason=<constant>`.
const EVENT_SHAPE = /^[a-z][a-z0-9_]{0,60}(?: [a-z][a-z_]{0,20}=[a-z0-9_]{1,64}){0,4}$/;

function eventLine(event: string, socketPath?: string): string {
  const name = EVENT_SHAPE.test(event) ? event : 'invalid_event';
  const sock = socketPath === undefined ? '' : ` sock=${existsSync(socketPath) ? 'present' : 'absent'}`;
  return `MAIL_CAPTURE_EVENT ${name} pid=${process.pid} t=${Date.now()}${sock}`;
}

export function mailCaptureEvent(event: string, socketPath?: string): void {
  console.log(eventLine(event, socketPath));
}

// Per-connection events of one capture session, stamped when they happen and
// printed only when the session closes, so nothing reaches stdout while mail
// is in flight. Bounded: a runaway session keeps its first 256 events.
export function mailCaptureRecorder() {
  const lines: string[] = [];
  return {
    record(event: string, socketPath?: string) { if (lines.length < 256) lines.push(eventLine(event, socketPath)); },
    flush() { for (const line of lines.splice(0)) console.log(line); },
  };
}

// A fixed reason word from an error the fixture or transport raised, or 'other'.
// Only the constant suffixes of the known refusal messages survive.
export function mailCaptureReason(error: unknown): string {
  const text = String((error as { message?: unknown })?.message ?? '');
  const mail = /^mail capture refused: ([a-z_]{1,40})$/.exec(text);
  if (mail) return `mail_${mail[1]}`;
  const fixture = /^pending landing invite refused: ([a-z /]{1,56})$/.exec(text);
  if (fixture) return `fixture_${fixture[1].trim().replace(/[ /]+/g, '_')}`;
  const fixtureClass = /^landing fixture command failed \(([A-Za-z_][A-Za-z0-9_]{0,40})\)/.exec(text);
  if (fixtureClass) return `landing_fixture_${fixtureClass[1].toLowerCase()}`;
  if (/^landing fixture command failed/.test(text)) return 'landing_fixture_command';
  if (text === 'landing fixture produced no receipt') return 'landing_fixture_no_receipt';
  if ((error as { name?: unknown })?.name === 'TimeoutError') return 'fetch_timeout';
  // Otherwise the error's class name only (TypeError, SyntaxError), never its text.
  const name = String((error as { constructor?: { name?: unknown } })?.constructor?.name ?? '');
  return /^[A-Za-z]{1,40}$/.test(name) ? `other_${name.toLowerCase()}` : 'other';
}
