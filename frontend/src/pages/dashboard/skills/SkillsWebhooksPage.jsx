import PropTypes from 'prop-types';
import { useEffect, useRef, useState } from 'react';
import { Helmet } from 'react-helmet-async';
import { Link as RouterLink } from 'react-router-dom';
import {
  Alert, Box, Button, Checkbox, Chip, DialogActions, DialogContent, DialogTitle, FormControlLabel, FormGroup, Pagination, Stack, Switch,
  Table, TableBody, TableCell, TableHead, TableRow, TextField, Typography,
} from '@mui/material';
import { visuallyHidden } from '@mui/utils';
import ClosableDialog from 'src/components/custom-dialog/closable-dialog';
import { useSkillV11Scope } from 'src/api/skills/testing';
import { getSkillErrorCode, operationStatus } from 'src/api/skills/operation-errors';
import {
  useCreateSkillWebhook, useSkillWebhookDeliveries, useSkillWebhooks, useUpdateSkillWebhook, webhooksReady,
  WEBHOOKS_PAGE_SIZE,
} from 'src/api/skills/webhooks';
import { useSkillsAccess } from 'src/sections/skills/utils/access';
import { paths } from 'src/routes/paths';
import ObjectHeader from 'src/sections/skills/components/ObjectHeader';
import CapabilityNotice from 'src/sections/skills/components/CapabilityNotice';
import { skillsRouteSx } from 'src/sections/skills/components/routeGutter';
import { AUTH_REPLAY_MASK_CLASS } from 'src/utils/sessionReplayPolicy';

const LABEL_MOVED = 'skill.label.moved';
const WEBHOOK_EVENTS = [
  [LABEL_MOVED, 'Label moved'],
  ['skill.version.created', 'Version created'],
  ['skill.version.restored', 'Version restored'],
  ['skill.release_request.submitted', 'Release request submitted'],
  ['skill.release_request.decided', 'Release request reviewed'],
  ['skill.release_request.executed', 'Release request executed'],
  ['skill.release_request.renewed', 'Release request renewed'],
  ['skill.release_request.superseded', 'Release request superseded'],
  ['skill.archived', 'Skill archived'],
  ['skill.restored', 'Skill unarchived'],
];

const ERRORS = {
  invalid_webhook_url: 'Use a public HTTPS URL without a user name, password or #fragment.',
  invalid_webhook_events: 'Choose at least one supported event.',
  webhook_limit_reached: 'This workspace already has the maximum number of enabled webhooks. Turn one off first.',
  webhook_conflict: 'This webhook changed since you loaded it. Reload and try again.',
  webhook_secret_unavailable: "Webhook signing isn't configured on this installation. Ask your operator.",
  webhook_operation_forbidden: 'Only workspace or organization admins can manage webhooks.',
};
// eslint-disable-next-line react-refresh/only-export-components -- tested directly
export function webhookErrorMessage(error) {
  const code = getSkillErrorCode(error);
  if (ERRORS[code]) return ERRORS[code];
  if (operationStatus(error) === 503) return ERRORS.webhook_secret_unavailable;
  return "Couldn't save the webhook. Nothing was changed.";
}
const DELIVERY_ERRORS = {
  destination_blocked: 'Destination not allowed', http_error: 'Rejected by receiver', timeout: 'Timed out',
  network_error: 'Network error', secret_unavailable: 'Signing secret unavailable', interrupted: 'Send interrupted',
};
const when = (value) => (value ? new Date(value).toLocaleString() : '—');
// Sentry Replay records an element with this attribute as an empty box, and
// nothing inside it; the page root and the portalled dialog carry it.
const SENTRY_BLOCK = { 'data-sentry-block': '' };
// PostHog replay is paused on this route (sessionReplayPolicy.js). The URL and
// secret inputs also carry its mask class, so their values are masked if it
// records them.
const MASKED_INPUT = AUTH_REPLAY_MASK_CLASS;

function CreateWebhookDialog({ open, onClose }) {
  const create = useCreateSkillWebhook();
  const [url, setUrl] = useState('');
  const [eventTypes, setEventTypes] = useState([LABEL_MOVED]);
  const [description, setDescription] = useState('');
  // One key per submission, kept across retries of that same submission.
  const [key, setKey] = useState(() => crypto.randomUUID());
  const [created, setCreated] = useState(null);
  const [error, setError] = useState(null);
  const [copied, setCopied] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  // Each opening of the dialog is its own session: a response that settles
  // after its session ended never reaches the next one.
  const session = useRef(0);
  useEffect(() => () => { session.current += 1; }, []);
  const close = () => {
    // A pending create would otherwise return its secret to a closed dialog.
    if (submitting) return;
    session.current += 1;
    // The secret is never kept after the dialog closes.
    setEventTypes([LABEL_MOVED]);
    setCreated(null); setUrl(''); setDescription(''); setError(null); setCopied(false); setKey(crypto.randomUUID());
    create.reset();
    onClose();
  };
  const submit = async () => {
    const mine = session.current;
    setError(null);
    setSubmitting(true);
    try {
      const result = await create.mutateAsync({ url: url.trim(), description: description.trim(), eventTypes, idempotencyKey: key });
      if (session.current === mine) setCreated(result);
    } catch (failure) {
      if (session.current === mine) setError(webhookErrorMessage(failure));
    } finally {
      if (session.current === mine) setSubmitting(false);
    }
  };
  const copy = async () => {
    try { await navigator.clipboard.writeText(created.secret); setCopied(true); } catch { setCopied(false); }
  };
  return <ClosableDialog open={open} onClose={close} disableEscapeKeyDown={submitting} {...SENTRY_BLOCK} fullWidth maxWidth="sm" aria-labelledby="skills-webhook-create">
    <DialogTitle id="skills-webhook-create">{created ? 'Webhook added' : 'Add webhook'}</DialogTitle>
    <DialogContent>
      {created ? <Stack spacing={1.5}>
        {created.secretAvailable ? <>
          <Typography variant="body2">Copy this signing secret now. It won&apos;t be shown again.</Typography>
          <TextField label="Signing secret" value={created.secret} InputProps={{ readOnly: true }} inputProps={{ className: MASKED_INPUT }} size="small" fullWidth />
          <Button variant="outlined" size="small" onClick={copy} sx={{ alignSelf: 'flex-start' }}>{copied ? 'Copied' : 'Copy secret'}</Button>
        </> : <Typography variant="body2">This webhook was already added. Its secret was shown when it was first created.</Typography>}
        <Typography variant="body2" color="text.secondary">
          Each request carries X-FutureAGI-Signature: v1=HMAC-SHA256(secret, timestamp + &quot;.&quot; + raw body). Verify it first, then deduplicate on the id inside the signed body. The X-FutureAGI-Event-Id and X-FutureAGI-Event-Type headers are not signed: reject a request whose headers differ from the body&apos;s id and type.
        </Typography>
      </Stack> : <Stack spacing={1.5} sx={{ pt: 1 }}>
        <TextField label="Endpoint URL" value={url} onChange={(event) => setUrl(event.target.value)} size="small" fullWidth required disabled={submitting} inputProps={{ maxLength: 2048, className: MASKED_INPUT }} helperText="A public HTTPS URL that receives selected events. Stored encrypted; only its origin is shown afterwards." />
        <TextField label="Description" value={description} onChange={(event) => setDescription(event.target.value)} size="small" fullWidth disabled={submitting} inputProps={{ maxLength: 200 }} />
        <Box component="fieldset" sx={{ border: 0, m: 0, p: 0 }}>
          <Typography component="legend" variant="subtitle2">Events</Typography>
          <FormGroup sx={{ display: 'grid', gridTemplateColumns: { sm: '1fr 1fr' } }}>
            {WEBHOOK_EVENTS.map(([type, label]) => (
              <FormControlLabel key={type} label={label} control={
                <Checkbox size="small" checked={eventTypes.includes(type)} disabled={submitting}
                  onChange={(_, checked) => setEventTypes((current) => checked
                    ? [...current, type] : current.filter((item) => item !== type))} />
              } />
            ))}
          </FormGroup>
          <Typography variant="caption" color="text.secondary">Restoring a version also creates a new version. Selecting both sends two events.</Typography>
        </Box>
        {error && <Alert severity="error">{error}</Alert>}
      </Stack>}
    </DialogContent>
    <DialogActions>
      {created ? <Button variant="contained" onClick={close}>Done</Button> : <>
        <Button onClick={close} disabled={submitting}>Cancel</Button>
        <Button variant="contained" onClick={submit} disabled={!url.trim() || !eventTypes.length || submitting || create.isPending}>Add webhook</Button>
      </>}
    </DialogActions>
  </ClosableDialog>;
}
CreateWebhookDialog.propTypes = { open: PropTypes.bool.isRequired, onClose: PropTypes.func.isRequired };

function Deliveries({ endpointId }) {
  const query = useSkillWebhookDeliveries(endpointId);
  if (query.isLoading) return <Typography variant="body2" color="text.secondary">Loading deliveries…</Typography>;
  if (query.isError) return <Alert severity="error" action={<Button size="small" onClick={() => query.refetch()}>Retry</Button>}>Couldn&apos;t load deliveries.</Alert>;
  const rows = query.data?.results ?? [];
  if (!rows.length) return <Typography variant="body2" color="text.secondary">No deliveries yet.</Typography>;
  return <Table size="small" aria-label="Recent deliveries">
    <TableHead><TableRow><TableCell>Event</TableCell><TableCell>Label</TableCell><TableCell>Status</TableCell><TableCell>Attempts</TableCell><TableCell>Last result</TableCell><TableCell>Created</TableCell></TableRow></TableHead>
    <TableBody>{rows.map((row) => <TableRow key={row.id}>
      <TableCell>{row.eventType}</TableCell>
      <TableCell>{row.label ?? '—'}</TableCell>
      <TableCell>{row.status.replace('_', ' ')}</TableCell>
      <TableCell>{row.attempts}</TableCell>
      <TableCell>{row.lastErrorCode ? `${DELIVERY_ERRORS[row.lastErrorCode] ?? row.lastErrorCode}${row.lastStatusCode ? ` (${row.lastStatusCode})` : ''}` : row.lastStatusCode ?? '—'}</TableCell>
      <TableCell>{when(row.createdAt)}</TableCell>
    </TableRow>)}</TableBody>
  </Table>;
}
Deliveries.propTypes = { endpointId: PropTypes.string.isRequired };

function EndpointRow({ endpoint }) {
  const update = useUpdateSkillWebhook();
  const [error, setError] = useState(null);
  const [showDeliveries, setShowDeliveries] = useState(false);
  const switchLabelId = `skills-webhook-${endpoint.id}-switch-label`;
  const toggle = async (enabled) => {
    setError(null);
    try { await update.mutateAsync({ id: endpoint.id, enabled, revision: endpoint.revision }); } catch (failure) { setError(webhookErrorMessage(failure)); }
  };
  return <Stack spacing={1} sx={{ p: 1.5, border: 1, borderColor: 'divider', borderRadius: 1, minWidth: 0 }}>
    <Stack direction={{ xs: 'column', sm: 'row' }} spacing={1} alignItems={{ sm: 'center' }} justifyContent="space-between">
      <Stack spacing={0.5} sx={{ minWidth: 0 }}>
        <Typography variant="subtitle2" sx={{ wordBreak: 'break-all' }}>{endpoint.urlDisplay}{endpoint.urlRedacted ? '/…' : ''}</Typography>
        {endpoint.description && <Typography variant="body2" color="text.secondary">{endpoint.description}</Typography>}
        <Stack direction="row" spacing={0.5} flexWrap="wrap">
          {endpoint.eventTypes.map((type) => <Chip key={type} size="small" label={type} />)}
          <Chip size="small" variant="outlined" label={`Secret ends ${endpoint.secretHint}`} />
        </Stack>
      </Stack>
      <Stack direction="row" spacing={1} alignItems="center">
        {/* Named by id so the input's own attributes never hold the receiver origin. */}
        <Box component="span" id={switchLabelId} sx={visuallyHidden}>{`Send events to ${endpoint.urlDisplay}`}</Box>
        <FormControlLabel control={<Switch checked={endpoint.enabled} disabled={update.isPending} onChange={(event) => toggle(event.target.checked)} inputProps={{ 'aria-labelledby': switchLabelId }} />} label={endpoint.enabled ? 'On' : 'Off'} />
        <Button size="small" variant="outlined" aria-expanded={showDeliveries} onClick={() => setShowDeliveries((value) => !value)}>Recent deliveries</Button>
      </Stack>
    </Stack>
    {error && <Alert severity="error">{error}</Alert>}
    {showDeliveries && <Deliveries endpointId={endpoint.id} />}
  </Stack>;
}
EndpointRow.propTypes = {
  endpoint: PropTypes.shape({
    id: PropTypes.string.isRequired, urlDisplay: PropTypes.string.isRequired, urlRedacted: PropTypes.bool,
    description: PropTypes.string, eventTypes: PropTypes.arrayOf(PropTypes.string).isRequired,
    enabled: PropTypes.bool.isRequired, revision: PropTypes.number.isRequired, secretHint: PropTypes.string,
  }).isRequired,
};

function AdminOnlyNotice() {
  return <CapabilityNotice title="Only workspace or organization admins can manage webhooks" description="Ask an admin to add or change webhooks for this workspace." />;
}

function ScopedWebhooks() {
  const [page, setPage] = useState(1);
  const query = useSkillWebhooks({ page, pageSize: WEBHOOKS_PAGE_SIZE });
  const [adding, setAdding] = useState(false);
  const rows = query.data?.results ?? [];
  const totalPages = query.data?.totalPages ?? 0;
  // A page can empty out (endpoints are listed enabled first); step back.
  useEffect(() => {
    if (totalPages && page > totalPages) setPage(totalPages);
  }, [page, totalPages]);
  // The server refused this principal: show only the denial, with no control
  // or dialog that would invite a destination URL it cannot accept.
  if (query.isError && operationStatus(query.error) === 403) return <AdminOnlyNotice />;
  let body;
  if (query.isLoading) body = <Typography variant="body2" color="text.secondary">Loading webhooks…</Typography>;
  else if (query.isError) {
    body = <Alert severity="error" action={<Button size="small" onClick={() => query.refetch()}>Retry</Button>}>Couldn&apos;t load webhooks. Nothing was changed.</Alert>;
  } else if (!rows.length) body = <Typography variant="body2" color="text.secondary">No webhooks yet. Add one to receive skill events.</Typography>;
  else body = <Stack spacing={1}>{rows.map((endpoint) => <EndpointRow key={endpoint.id} endpoint={endpoint} />)}</Stack>;
  return <Stack spacing={1.5}>
    <Button variant="contained" size="small" onClick={() => setAdding(true)} sx={{ alignSelf: 'flex-start' }}>Add webhook</Button>
    {body}
    {totalPages > 1 && <Pagination count={totalPages} page={Math.min(page, totalPages)} onChange={(_, value) => setPage(value)} size="small" aria-label="Webhook pages" sx={{ alignSelf: 'flex-start' }} />}
    <CreateWebhookDialog open={adding} onClose={() => setAdding(false)} />
  </Stack>;
}

export default function SkillsWebhooksPage() {
  const access = useSkillV11Scope();
  // Presentation only; the server checks the admin level on every request.
  const { sameScope, ready, canAdmin } = useSkillsAccess();
  let content;
  if (!access.enabled || !sameScope || !webhooksReady()) {
    content = <CapabilityNotice title="Webhooks aren't available in this workspace yet" description="Nothing was changed." actions={<Button component={RouterLink} to={paths.dashboard.skills.root} variant="outlined">Back to skills</Button>} />;
  } else if (!ready) {
    // No settings control is mounted until the role is known.
    content = <Typography variant="body2" color="text.secondary">Checking your access…</Typography>;
  } else if (!canAdmin) {
    content = <AdminOnlyNotice />;
  } else {
    content = <ScopedWebhooks key={access.identity} />;
  }
  // Sentry Replay skips everything under this root, as it does for the
  // portalled create dialog.
  return <Stack sx={skillsRouteSx} spacing={1.5} {...SENTRY_BLOCK}>
    <Helmet><title>Webhooks · Skills</title></Helmet>
    <ObjectHeader crumbs={[{ label: 'Skills', to: paths.dashboard.skills.root }, { label: 'Webhooks' }]} title="Webhooks" purpose="Send signed notifications about skill versions, labels, release requests and archiving." />
    {content}
  </Stack>;
}
