package redisstate

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"sort"
	"time"

	"github.com/redis/go-redis/v9"
)

const maxTriggerEndpointRecordBytes = 16 << 10

// ConnectorTriggerStore atomically replaces a bounded org snapshot. Replay
// reservations, subscriptions, jobs and receipts cannot commit independently.
// Redis must be persistent/no-eviction; there is no process-local fallback.
// A lost commit response is ambiguous: retry the same event, never a fresh ID.
type ConnectorTriggerStore struct {
	client *Client
	prefix string
}

func NewConnectorTriggerStore(client *Client, prefix string) *ConnectorTriggerStore {
	return &ConnectorTriggerStore{client: client, prefix: prefix}
}
func (s *ConnectorTriggerStore) key(org string) string {
	digest := sha256.Sum256([]byte(org))
	return "ctr:" + base64.RawURLEncoding.EncodeToString([]byte(s.prefix)) + ":{" + hex.EncodeToString(digest[:]) + "}:state"
}
func (s *ConnectorTriggerStore) orgsKey() string {
	return "ctr:" + base64.RawURLEncoding.EncodeToString([]byte(s.prefix)) + ":orgs"
}
func (s *ConnectorTriggerStore) endpointKey(endpointID string) string {
	digest := sha256.Sum256([]byte(endpointID))
	return "ctr:" + base64.RawURLEncoding.EncodeToString([]byte(s.prefix)) + ":ep:{" + hex.EncodeToString(digest[:]) + "}"
}
func (s *ConnectorTriggerStore) webhookSecretsKey(org string) string {
	digest := sha256.Sum256([]byte(org))
	return "ctr:" + base64.RawURLEncoding.EncodeToString([]byte(s.prefix)) + ":{" + hex.EncodeToString(digest[:]) + "}:secrets"
}
func (s *ConnectorTriggerStore) do(ctx context.Context, org string, fn func(context.Context, redis.UniversalClient) error) error {
	if s == nil || s.client == nil || org == "" || len(org) > 256 || len(s.prefix) > 1024 {
		return errors.New("trigger Redis unavailable")
	}
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	return s.client.Do(func(r redis.UniversalClient) error { return fn(ctx, r) })
}

// One SET, rather than a multi-key Lua write sequence (which cannot roll back
// runtime errors). STRLEN also refuses wrong types/oversize before reading.
var triggerSnapshotLoad = redis.NewScript(`
if redis.call('STRLEN', KEYS[1]) > 16777216 then return redis.error_reply('trigger state oversized') end
return redis.call('GET', KEYS[1])
`)
var triggerSnapshotCAS = redis.NewScript(`
if redis.call('STRLEN', KEYS[1]) > 16777216 then return redis.error_reply('trigger state oversized') end
local old = redis.call('GET', KEYS[1]) or ''
if old ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], ARGV[2])
return 1
`)
var triggerEndpointLoad = redis.NewScript(`
if redis.call('STRLEN', KEYS[1]) > 16384 then return redis.error_reply('trigger endpoint oversized') end
return redis.call('GET', KEYS[1])
`)

func (s *ConnectorTriggerStore) Load(ctx context.Context, org string) ([]byte, error) {
	var raw []byte
	err := s.do(ctx, org, func(ctx context.Context, r redis.UniversalClient) error {
		value, err := triggerSnapshotLoad.Run(ctx, r, []string{s.key(org)}).Text()
		if errors.Is(err, redis.Nil) {
			return nil
		}
		if err == nil {
			raw = []byte(value)
		}
		return err
	})
	return raw, err
}
func (s *ConnectorTriggerStore) CompareSwap(ctx context.Context, org string, old, next []byte) (bool, error) {
	if len(next) == 0 || len(next) > 16<<20 || len(old) > 16<<20 {
		return false, errors.New("trigger state size invalid")
	}
	var changed bool
	err := s.do(ctx, org, func(ctx context.Context, r redis.UniversalClient) error {
		// Record the org in the durable org index before committing state so
		// workers still visit orgs with queued jobs even after connection or
		// tenant-config revocation, while a state CAS error still commits no
		// snapshot change.
		if err := r.SAdd(ctx, s.orgsKey(), org).Err(); err != nil {
			return err
		}
		n, err := triggerSnapshotCAS.Run(ctx, r, []string{s.key(org)}, string(old), string(next)).Int()
		changed = err == nil && n == 1
		return err
	})
	return changed, err
}

func (s *ConnectorTriggerStore) bodyKey(org, id string) string {
	digest := sha256.Sum256([]byte(org))
	return "ctr:" + base64.RawURLEncoding.EncodeToString([]byte(s.prefix)) + ":{" + hex.EncodeToString(digest[:]) + "}:body:" + id
}

// PutBody keeps the sealed body of an event that waits, for at most ttl.
func (s *ConnectorTriggerStore) PutBody(ctx context.Context, org, id, sealed string, ttl time.Duration) error {
	if id == "" || len(id) > 256 || sealed == "" || ttl <= 0 {
		return errors.New("trigger body invalid")
	}
	return s.do(ctx, org, func(ctx context.Context, r redis.UniversalClient) error {
		return r.Set(ctx, s.bodyKey(org, id), sealed, ttl).Err()
	})
}

// GetBody returns the body kept under id, or "" when there is none.
func (s *ConnectorTriggerStore) GetBody(ctx context.Context, org, id string) (string, error) {
	var sealed string
	err := s.do(ctx, org, func(ctx context.Context, r redis.UniversalClient) error {
		value, err := r.Get(ctx, s.bodyKey(org, id)).Result()
		if errors.Is(err, redis.Nil) {
			return nil
		}
		sealed = value
		return err
	})
	return sealed, err
}

// DeleteBodies forgets the bodies of events that no longer wait.
func (s *ConnectorTriggerStore) DeleteBodies(ctx context.Context, org string, ids ...string) error {
	if len(ids) == 0 {
		return nil
	}
	keys := make([]string, len(ids))
	for i, id := range ids {
		keys[i] = s.bodyKey(org, id)
	}
	return s.do(ctx, org, func(ctx context.Context, r redis.UniversalClient) error {
		return r.Unlink(ctx, keys...).Err()
	})
}

var triggerSnapshotRemove = redis.NewScript(`
if (redis.call('GET', KEYS[1]) or '') ~= ARGV[1] then return 0 end
for _, key in ipairs(KEYS) do redis.call('UNLINK', key) end
return 1
`)

// RemoveOrg removes all that is kept for org: the records of its endpoints and
// their webhook secrets, its snapshot together with the bodies of its events, and its entry in the org
// index. The snapshot names the others, so it goes after the endpoints, and
// only if nothing was added to it meanwhile: a call that failed can be repeated.
func (s *ConnectorTriggerStore) RemoveOrg(ctx context.Context, org string, ids func(snapshot []byte) (jobs, endpoints []string, err error)) error {
	if s == nil || s.client == nil {
		return nil // Without Redis nothing is kept.
	}
	for range 128 {
		snapshot, err := s.Load(ctx, org)
		if err != nil {
			return err
		}
		jobs, endpoints, err := ids(snapshot)
		if err != nil {
			return err
		}
		secrets, err := s.ListWebhookSecrets(ctx, org)
		if err != nil {
			return err
		}
		for id := range secrets {
			endpoints = append(endpoints, id)
		}
		for _, id := range endpoints {
			if err := s.DeleteEndpoint(ctx, id); err != nil {
				return err
			}
		}
		keys := []string{s.key(org), s.webhookSecretsKey(org)}
		for _, id := range jobs {
			keys = append(keys, s.bodyKey(org, id))
		}
		removed := false
		if err := s.do(ctx, org, func(ctx context.Context, r redis.UniversalClient) error {
			n, err := triggerSnapshotRemove.Run(ctx, r, keys, string(snapshot)).Int()
			removed = err == nil && n == 1
			return err
		}); err != nil {
			return err
		}
		if removed {
			return s.do(ctx, org, func(ctx context.Context, r redis.UniversalClient) error {
				return r.SRem(ctx, s.orgsKey(), org).Err()
			})
		}
	}
	return errors.New("trigger state changes all the time")
}

// RecordOrg adds org to the durable connector-trigger org index so delivery
// workers visit it across restarts and after connection revocation.
func (s *ConnectorTriggerStore) RecordOrg(ctx context.Context, org string) error {
	return s.do(ctx, org, func(ctx context.Context, r redis.UniversalClient) error {
		return r.SAdd(ctx, s.orgsKey(), org).Err()
	})
}

// ListOrgs returns the sorted set of org IDs recorded in durable trigger state.
func (s *ConnectorTriggerStore) ListOrgs(ctx context.Context) ([]string, error) {
	var orgs []string
	err := s.do(ctx, "_", func(ctx context.Context, r redis.UniversalClient) error {
		members, err := r.SMembers(ctx, s.orgsKey()).Result()
		if err != nil {
			return err
		}
		sort.Strings(members)
		orgs = members
		return nil
	})
	return orgs, err
}

// PutEndpoint stores the bounded non-secret reverse-lookup metadata for an
// active webhook trigger endpoint ID.
func (s *ConnectorTriggerStore) PutEndpoint(ctx context.Context, endpointID string, raw []byte) error {
	if len(raw) == 0 || len(raw) > maxTriggerEndpointRecordBytes {
		return errors.New("trigger endpoint record size invalid")
	}
	return s.do(ctx, endpointID, func(ctx context.Context, r redis.UniversalClient) error {
		return r.Set(ctx, s.endpointKey(endpointID), raw, 0).Err()
	})
}

// GetEndpoint returns the stored reverse-lookup metadata for endpointID, or
// (nil, nil) if no record exists.
func (s *ConnectorTriggerStore) GetEndpoint(ctx context.Context, endpointID string) ([]byte, error) {
	var raw []byte
	err := s.do(ctx, endpointID, func(ctx context.Context, r redis.UniversalClient) error {
		value, err := triggerEndpointLoad.Run(ctx, r, []string{s.endpointKey(endpointID)}).Text()
		if errors.Is(err, redis.Nil) {
			return nil
		}
		if err == nil {
			raw = []byte(value)
		}
		return err
	})
	return raw, err
}

// DeleteEndpoint removes endpointID from the reverse-lookup index.
func (s *ConnectorTriggerStore) DeleteEndpoint(ctx context.Context, endpointID string) error {
	return s.do(ctx, endpointID, func(ctx context.Context, r redis.UniversalClient) error {
		return r.Del(ctx, s.endpointKey(endpointID)).Err()
	})
}

const maxWebhookSecretBytes = 8 << 10

var webhookSecretCAS = redis.NewScript(`
if (redis.call('HGET', KEYS[1], ARGV[1]) or '') ~= ARGV[2] then return 0 end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
return 1
`)

// GetWebhookSecret returns the record of the secret of endpointID, or (nil,
// nil) if there is none.
func (s *ConnectorTriggerStore) GetWebhookSecret(ctx context.Context, org, endpointID string) ([]byte, error) {
	var raw []byte
	err := s.do(ctx, org, func(ctx context.Context, r redis.UniversalClient) error {
		value, err := r.HGet(ctx, s.webhookSecretsKey(org), endpointID).Bytes()
		if errors.Is(err, redis.Nil) {
			return nil
		}
		raw = value
		return err
	})
	return raw, err
}

// SwapWebhookSecret writes next if the record is still old (nil: none).
func (s *ConnectorTriggerStore) SwapWebhookSecret(ctx context.Context, org, endpointID string, old, next []byte) (bool, error) {
	if endpointID == "" || len(endpointID) > 256 || len(next) == 0 || len(next) > maxWebhookSecretBytes {
		return false, errors.New("webhook secret record invalid")
	}
	var changed bool
	err := s.do(ctx, org, func(ctx context.Context, r redis.UniversalClient) error {
		n, err := webhookSecretCAS.Run(ctx, r, []string{s.webhookSecretsKey(org)}, endpointID, string(old), string(next)).Int()
		changed = err == nil && n == 1
		return err
	})
	return changed, err
}

// ListWebhookSecrets returns the org's records by endpoint ID.
func (s *ConnectorTriggerStore) ListWebhookSecrets(ctx context.Context, org string) (map[string][]byte, error) {
	out := map[string][]byte{}
	err := s.do(ctx, org, func(ctx context.Context, r redis.UniversalClient) error {
		rows, err := r.HGetAll(ctx, s.webhookSecretsKey(org)).Result()
		for id, value := range rows {
			out[id] = []byte(value)
		}
		return err
	})
	return out, err
}
