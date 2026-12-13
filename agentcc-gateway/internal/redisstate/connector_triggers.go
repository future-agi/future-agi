package redisstate

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"time"

	"github.com/redis/go-redis/v9"
)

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
		n, err := triggerSnapshotCAS.Run(ctx, r, []string{s.key(org)}, string(old), string(next)).Int()
		changed = err == nil && n == 1
		return err
	})
	return changed, err
}
