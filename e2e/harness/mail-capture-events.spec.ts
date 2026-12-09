// The invite cells' mail capture events carry fixed words and counts only.
import { test, expect } from '@playwright/test';
import { mailCaptureEvent, mailCaptureReason, mailCaptureRecorder } from '../lib/mail-capture-events';

function captured(run: () => void): string[] {
  const lines: string[] = [], log = console.log;
  console.log = (...args: unknown[]) => { lines.push(args.map(String).join(' ')); };
  try { run(); } finally { console.log = log; }
  return lines;
}

test('mail capture events: fixed fields pass, anything else is replaced', () => {
  const [ok, poison, bad, path] = captured(() => {
    mailCaptureEvent('received bytes=1834');
    mailCaptureEvent('poison reason=socket_idle');
    mailCaptureEvent('setup_refused reason=e2e-x@example.invalid');
    mailCaptureEvent('received /tmp/e2e-mail-x/mail.sock');
  });
  expect(ok).toMatch(/^MAIL_CAPTURE_EVENT received bytes=1834 pid=\d+ t=\d+$/);
  expect(poison).toMatch(/^MAIL_CAPTURE_EVENT poison reason=socket_idle pid=\d+ t=\d+$/);
  expect(bad).toMatch(/^MAIL_CAPTURE_EVENT invalid_event pid=\d+ t=\d+$/);
  expect(path).toMatch(/^MAIL_CAPTURE_EVENT invalid_event pid=\d+ t=\d+$/);
});

test('mail capture reason: only constant refusal suffixes survive', () => {
  expect(mailCaptureReason(new Error('mail capture refused: timeout'))).toBe('mail_timeout');
  expect(mailCaptureReason(new Error('pending landing invite refused: issuer status'))).toBe('fixture_issuer_status');
  expect(mailCaptureReason(new Error('pending landing invite refused: public/delivered link equality'))).toBe('fixture_public_delivered_link_equality');
  expect(mailCaptureReason(new Error('pending landing invite refused: snapshot needs idle delivered pending identity'))).toBe('fixture_snapshot_needs_idle_delivered_pending_identity');
  expect(mailCaptureReason(new Error('landing fixture command failed (ValueError)'))).toBe('landing_fixture_valueerror');
  expect(mailCaptureReason(new Error('landing fixture command failed'))).toBe('landing_fixture_command');
  expect(mailCaptureReason(Object.assign(new Error('x'), { name: 'TimeoutError' }))).toBe('fetch_timeout');
  expect(mailCaptureReason(new Error('landing fixture produced no receipt'))).toBe('landing_fixture_no_receipt');
  expect(mailCaptureReason(new Error('mail capture refused: e2e-x@example.invalid'))).toBe('other_error');
  expect(mailCaptureReason(new TypeError('https://localhost:3100/auth/jwt/invitation/accept/a/b'))).toBe('other_typeerror');
  expect(mailCaptureReason(undefined)).toBe('other');
});

test('mail capture recorder: prints nothing until flushed, then each stamped event once', () => {
  const recorder = mailCaptureRecorder();
  expect(captured(() => { recorder.record('accepted'); recorder.record('received bytes=12'); recorder.record('bad value=A'); })).toEqual([]);
  const lines = captured(() => recorder.flush());
  expect(lines.map(line => line.split(' ')[1])).toEqual(['accepted', 'received', 'invalid_event']);
  expect(captured(() => recorder.flush())).toEqual([]);
});
