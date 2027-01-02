package redisstate

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// OSSRoutingModeRedisKey stores the fleet-wide OSS routing mode in the
// {bundle_global} Redis Cluster hash slot so POST /-/oss-routing/mode flips
// every gateway replica together without restart or CROSSSLOT errors.
const OSSRoutingModeRedisKey = "{bundle_global}:oss_routing_mode"

// OSSRoutingModeStore implements routing.OSSRoutingModeStore backed by durable
// shared Redis.
type OSSRoutingModeStore struct {
	client *Client
	prefix string
}

// NewOSSRoutingModeStore creates a Redis-backed fleet OSS routing mode store.
func NewOSSRoutingModeStore(client *Client, prefix string) *OSSRoutingModeStore {
	return &OSSRoutingModeStore{
		client: client,
		prefix: prefix,
	}
}

func (s *OSSRoutingModeStore) key() string {
	return s.prefix + OSSRoutingModeRedisKey
}

// GetMode reads the shared fleet-wide OSS routing mode from Redis.
func (s *OSSRoutingModeStore) GetMode(ctx context.Context) (routing.OSSRoutingModeState, bool, error) {
	if s == nil || s.client == nil || s.client.closed.Load() || !s.client.Available() {
		return routing.OSSRoutingModeState{}, false, ErrBundleQuotaUnavailable
	}
	if ctx == nil {
		ctx = context.Background()
	}
	opCtx, cancel := context.WithTimeout(ctx, 500*time.Millisecond)
	defer cancel()

	var raw string
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		v, err := rdb.Get(opCtx, s.key()).Result()
		if errors.Is(err, redis.Nil) {
			raw = ""
			return nil
		}
		raw = v
		return err
	})
	if err != nil {
		return routing.OSSRoutingModeState{}, false, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	if raw == "" {
		return routing.OSSRoutingModeState{}, false, nil
	}
	var st routing.OSSRoutingModeState
	if err := json.Unmarshal([]byte(raw), &st); err != nil {
		return routing.OSSRoutingModeState{}, false, fmt.Errorf("%w: malformed routing mode payload", ErrBundleQuotaUnavailable)
	}
	return st, true, nil
}

// SetMode persists the new fleet-wide OSS routing mode to Redis so every
// replica observes the mode flip immediately.
func (s *OSSRoutingModeStore) SetMode(ctx context.Context, state routing.OSSRoutingModeState) error {
	if s == nil || s.client == nil || s.client.closed.Load() || !s.client.Available() {
		return ErrBundleQuotaUnavailable
	}
	if ctx == nil {
		ctx = context.Background()
	}
	raw, err := json.Marshal(state)
	if err != nil {
		return err
	}
	opCtx, cancel := context.WithTimeout(ctx, managedOpTimeout)
	defer cancel()
	err = s.client.Do(func(rdb redis.UniversalClient) error {
		return rdb.Set(opCtx, s.key(), string(raw), 0).Err()
	})
	if err != nil {
		return fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	return nil
}
