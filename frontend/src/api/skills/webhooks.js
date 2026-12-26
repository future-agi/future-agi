import axios from 'src/utils/axios';
import { apiPath, getContractedApiMethods } from 'src/api/contracts/api-surface';
import { idempotencyHeaders, skillV11Result, useSkillV11Mutation, useSkillV11Query } from './testing';

// Workspace-admin webhook settings. Nothing renders until the generated contract
// lists every route and method this page uses.
const COLLECTION = '/model-hub/skills/webhooks/';
const ITEM = '/model-hub/skills/webhooks/{endpoint_id}/';
const DELIVERIES = '/model-hub/skills/webhooks/{endpoint_id}/deliveries/';
const has = (template, methods) => methods.every((method) => getContractedApiMethods(template).includes(method));
export const webhooksReady = () => has(COLLECTION, ['get', 'post']) && has(ITEM, ['patch']) && has(DELIVERIES, ['get']);

export const mapWebhookEndpoint = (value) => ({
  id: value.id, urlDisplay: value.url_display, urlRedacted: value.url_redacted, description: value.description,
  eventTypes: value.event_types, enabled: value.enabled, disabledAt: value.disabled_at, revision: value.revision,
  secretHint: value.secret_hint, createdAt: value.created_at, updatedAt: value.updated_at,
});
export const mapWebhookDelivery = (value) => ({
  id: value.id, eventId: value.event_id, eventType: value.event_type, skillId: value.skill_id, label: value.label,
  status: value.status, attempts: value.attempts, lastStatusCode: value.last_status_code,
  lastErrorCode: value.last_error_code, nextAttemptAt: value.next_attempt_at, lastAttemptAt: value.last_attempt_at,
  deliveredAt: value.delivered_at, createdAt: value.created_at,
});
const mapPage = (mapper) => (value) => ({
  results: value.results.map(mapper), count: value.count, page: value.page, pageSize: value.page_size, totalPages: value.total_pages,
});
// Enabled endpoints are listed first, so every endpoint that still sends is on page 1.
export const WEBHOOKS_PAGE_SIZE = 25;

export function useSkillWebhooks({ page = 1, pageSize = WEBHOOKS_PAGE_SIZE } = {}) {
  return useSkillV11Query({
    parts: ['webhooks', page, pageSize], url: () => apiPath('/model-hub/skills/webhooks/'),
    params: { page, page_size: pageSize }, mapper: mapPage(mapWebhookEndpoint), enabled: webhooksReady(),
  });
}

export function useSkillWebhookDeliveries(endpointId, { page = 1, pageSize = 10 } = {}) {
  return useSkillV11Query({
    parts: ['webhooks', endpointId, 'deliveries', page, pageSize], url: () => apiPath('/model-hub/skills/webhooks/{endpoint_id}/deliveries/', { endpoint_id: endpointId }),
    params: { page, page_size: pageSize }, mapper: mapPage(mapWebhookDelivery), enabled: webhooksReady() && Boolean(endpointId),
  });
}

// The secret is returned once (201). A replay of the same key returns 200 with no secret.
// The result holds that secret and the variables hold the full destination URL,
// so the mutation is dropped from the shared cache as soon as it is reset.
export function useCreateSkillWebhook() {
  return useSkillV11Mutation({
    send: async ({ idempotencyKey, ...input }, config) => {
      const result = skillV11Result(await axios.post(apiPath('/model-hub/skills/webhooks/'), webhookInput(input), { ...config, headers: { ...config.headers, ...idempotencyHeaders(idempotencyKey) } }));
      return { endpoint: mapWebhookEndpoint(result.endpoint), secret: result.secret, secretAvailable: result.secret_available };
    },
    invalidate: () => [['webhooks']], refreshOnError: () => [['webhooks']],
    gcTime: 0,
  });
}

export function useUpdateSkillWebhook() {
  return useSkillV11Mutation({
    send: async ({ id, enabled, revision }, config) => mapWebhookEndpoint(skillV11Result(await axios.patch(apiPath('/model-hub/skills/webhooks/{endpoint_id}/', { endpoint_id: id }), { enabled, revision }, config))),
    invalidate: () => [['webhooks']], refreshOnError: () => [['webhooks']],
  });
}

export function webhookInput(value) {
  const body = { url: value.url };
  if (value.description) body.description = value.description;
  if (value.eventTypes) body.event_types = value.eventTypes;
  return body;
}
