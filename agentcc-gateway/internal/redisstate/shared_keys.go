package redisstate

import (
	"context"
	"encoding/json"
	"errors"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/auth"
)

// DefaultSharedCreatedKeyTTL bounds how long a newly created API key without
// an explicit expiry is kept in Redis for cross-replica lookup before periodic
// control-plane sync takes over.
const DefaultSharedCreatedKeyTTL = auth.SharedKeyCopyLife

// MaxEphemeralSharedKeyTTL caps how long an ephemeral key's shared Redis record
// can live, since ephemeral keys are never listed by control-plane key sync.
const MaxEphemeralSharedKeyTTL = 24 * time.Hour

type sharedKeyRecord struct {
	ID                  string            `json:"id"`
	KeyHash             string            `json:"key_hash"`
	KeyPrefix           string            `json:"key_prefix"`
	Name                string            `json:"name"`
	Owner               string            `json:"owner,omitempty"`
	Status              string            `json:"status"`
	KeyType             string            `json:"key_type,omitempty"`
	Source              string            `json:"source,omitempty"`
	AllowedModels       []string          `json:"allowed_models,omitempty"`
	AllowedProviders    []string          `json:"allowed_providers,omitempty"`
	AllowedIPs          []string          `json:"allowed_ips,omitempty"`
	AllowedTools        []string          `json:"allowed_tools,omitempty"`
	DeniedTools         []string          `json:"denied_tools,omitempty"`
	MCPAllowedTools     []string          `json:"mcp_allowed_tools,omitempty"`
	MCPDeniedTools      []string          `json:"mcp_denied_tools,omitempty"`
	RateLimitRPM        int               `json:"rate_limit_rpm,omitempty"`
	RateLimitTPM        int               `json:"rate_limit_tpm,omitempty"`
	Metadata            map[string]string `json:"metadata,omitempty"`
	MetadataEnforcement string            `json:"metadata_enforcement,omitempty"`
	CreatedAt           time.Time         `json:"created_at"`
	UpdatedAt           time.Time         `json:"updated_at"`
	ExpiresAt           *time.Time        `json:"expires_at,omitempty"`
}

// SharedKeyStore replicates non-secret metadata for newly minted keys across
// gateway replicas via Redis, keyed by SHA-256 hash. Raw API keys are never
// stored.
type SharedKeyStore struct {
	client *Client
	prefix string
	ttl    time.Duration
}

// NewSharedKeyStore stores created key records under prefix with
// DefaultSharedCreatedKeyTTL for keys without an explicit expiry.
func NewSharedKeyStore(client *Client, prefix string) *SharedKeyStore {
	return &SharedKeyStore{
		client: client,
		prefix: prefix,
		ttl:    DefaultSharedCreatedKeyTTL,
	}
}

func (s *SharedKeyStore) key(hash string) string { return s.prefix + hash }

func (s *SharedKeyStore) saveTTL(key *auth.APIKey, now time.Time) (time.Duration, bool) {
	if key.ExpiresAt == nil {
		return s.ttl, true
	}
	remaining := key.ExpiresAt.Sub(now)
	if remaining <= 0 {
		return 0, false
	}
	if key.Source == "ephemeral" {
		if remaining > MaxEphemeralSharedKeyTTL {
			return MaxEphemeralSharedKeyTTL, true
		}
		return remaining, true
	}
	if remaining < s.ttl {
		return remaining, true
	}
	return s.ttl, true
}

// Save persists key's hash and non-secret metadata in Redis so another replica
// can immediately authenticate requests carrying it. A key that has expired leaves none.
func (s *SharedKeyStore) Save(ctx context.Context, key *auth.APIKey) error {
	if s == nil || s.client == nil || key == nil || key.KeyHash == "" || key.ID == "" {
		return nil
	}
	ttl, ok := s.saveTTL(key, time.Now())
	if !ok {
		return s.Delete(ctx, key.KeyHash)
	}
	rec := sharedKeyRecord{
		ID:                  key.ID,
		KeyHash:             key.KeyHash,
		KeyPrefix:           key.KeyPrefix,
		Name:                key.Name,
		Owner:               key.Owner,
		Status:              key.Status,
		KeyType:             key.KeyType,
		Source:              key.Source,
		AllowedModels:       key.AllowedModels,
		AllowedProviders:    key.AllowedProviders,
		AllowedIPs:          key.AllowedIPs,
		AllowedTools:        key.AllowedTools,
		DeniedTools:         key.DeniedTools,
		MCPAllowedTools:     key.MCPAllowedTools,
		MCPDeniedTools:      key.MCPDeniedTools,
		RateLimitRPM:        key.RateLimitRPM,
		RateLimitTPM:        key.RateLimitTPM,
		Metadata:            key.Metadata,
		MetadataEnforcement: key.MetadataEnforcement,
		CreatedAt:           key.CreatedAt,
		UpdatedAt:           key.UpdatedAt,
		ExpiresAt:           key.ExpiresAt,
	}
	if key.LimitsOnlyTighten() {
		// They are in the metadata too, and a gateway takes them from there. One of an
		// older version would put them above the organization's.
		rec.RateLimitRPM, rec.RateLimitTPM = 0, 0
	}
	raw, err := json.Marshal(rec)
	if err != nil {
		return err
	}
	return s.client.Do(func(rdb redis.UniversalClient) error {
		return rdb.Set(ctx, s.key(key.KeyHash), raw, ttl).Err()
	})
}

// Lookup fetches a created key record by its SHA-256 hash. A missing key
// returns (nil, nil) and does not count against the circuit breaker.
func (s *SharedKeyStore) Lookup(ctx context.Context, hash string) (*auth.APIKey, error) {
	if s == nil || s.client == nil || hash == "" {
		return nil, nil
	}
	var raw []byte
	found := false
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		val, err := rdb.Get(ctx, s.key(hash)).Bytes()
		if errors.Is(err, redis.Nil) {
			return nil
		}
		if err != nil {
			return err
		}
		raw = val
		found = true
		return nil
	})
	if err != nil || !found {
		return nil, err
	}
	var rec sharedKeyRecord
	if err := json.Unmarshal(raw, &rec); err != nil {
		return nil, err
	}
	if rec.ID == "" || rec.KeyHash != hash {
		return nil, nil
	}
	key := &auth.APIKey{
		ID:                  rec.ID,
		KeyHash:             rec.KeyHash,
		KeyPrefix:           rec.KeyPrefix,
		Name:                rec.Name,
		Owner:               rec.Owner,
		Status:              rec.Status,
		KeyType:             rec.KeyType,
		Source:              rec.Source,
		AllowedModels:       rec.AllowedModels,
		AllowedProviders:    rec.AllowedProviders,
		AllowedIPs:          rec.AllowedIPs,
		AllowedTools:        rec.AllowedTools,
		DeniedTools:         rec.DeniedTools,
		MCPAllowedTools:     rec.MCPAllowedTools,
		MCPDeniedTools:      rec.MCPDeniedTools,
		RateLimitRPM:        rec.RateLimitRPM,
		RateLimitTPM:        rec.RateLimitTPM,
		Metadata:            rec.Metadata,
		MetadataEnforcement: rec.MetadataEnforcement,
		CreatedAt:           rec.CreatedAt,
		UpdatedAt:           rec.UpdatedAt,
		ExpiresAt:           rec.ExpiresAt,
	}
	return key, nil
}

// Delete removes a revoked key's shared record from Redis.
func (s *SharedKeyStore) Delete(ctx context.Context, keyHash string) error {
	if s == nil || s.client == nil || keyHash == "" {
		return nil
	}
	return s.client.Do(func(rdb redis.UniversalClient) error {
		return rdb.Del(ctx, s.key(keyHash)).Err()
	})
}
