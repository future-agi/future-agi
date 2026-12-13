package server

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/netip"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// KeyRevocationPublisher can broadcast key revocations to other replicas.
type KeyRevocationPublisher interface {
	Publish(ctx context.Context, keyID string)
}

// keyRevocationErrorPublisher adds failure reporting without breaking existing
// log-only publishers. The Redis broadcaster implements both interfaces.
type keyRevocationErrorPublisher interface {
	PublishWithError(ctx context.Context, keyID string) error
}

// keyRevocationCredentialPublisher persists the captured credential identity,
// not the potentially reusable administrative/configuration slot ID.
type keyRevocationCredentialPublisher interface {
	PublishCredentialWithError(ctx context.Context, keyID, keyHash string) error
}

// keyRevocationUnheldPublisher records, durably and by ID, the revocation of a
// key this replica does not hold (redisstate TombstoneUnheldKeyID).
type keyRevocationUnheldPublisher interface {
	TombstoneUnheldKeyID(ctx context.Context, keyID string) error
}

// KeyHandlers provides admin CRUD for API keys.
type KeyHandlers struct {
	keyStore            *auth.KeyStore
	adminToken          string
	adminAuth           adminBearerCheck
	revocationPublisher KeyRevocationPublisher // nil = single-instance mode
}

// NewKeyHandlers creates key admin handlers.
func NewKeyHandlers(keyStore *auth.KeyStore, adminToken string) *KeyHandlers {
	return &KeyHandlers{
		keyStore:   keyStore,
		adminToken: adminToken,
	}
}

// SetAdminAuth configures a live admin bearer check (supporting token rotation and config reloads).
func (h *KeyHandlers) SetAdminAuth(check adminBearerCheck) {
	h.adminAuth = check
}

// SetRevocationPublisher attaches a pub/sub broadcaster for multi-replica revocation.
func (h *KeyHandlers) SetRevocationPublisher(pub KeyRevocationPublisher) {
	h.revocationPublisher = pub
}

func (h *KeyHandlers) requireAdmin(w http.ResponseWriter, r *http.Request) bool {
	if h.adminAuth != nil {
		configured, ok := h.adminAuth(r.Header.Get("Authorization"))
		if !configured {
			slog.Warn("admin request denied: no admin token configured")
			http.Error(w, `{"error":"admin token not configured"}`, http.StatusForbidden)
			return false
		}
		if !ok {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			w.Write([]byte(`{"error":"unauthorized - admin token required"}`))
			return false
		}
		return true
	}
	if h.adminToken == "" {
		slog.Warn("admin request denied: no admin token configured")
		http.Error(w, `{"error":"admin token not configured"}`, http.StatusForbidden)
		return false
	}
	token := r.Header.Get("Authorization")
	expected := "Bearer " + h.adminToken
	if subtle.ConstantTimeCompare([]byte(token), []byte(expected)) != 1 {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnauthorized)
		w.Write([]byte(`{"error":"unauthorized - admin token required"}`))
		return false
	}
	return true
}

// ListKeys handles GET /-/keys.
func (h *KeyHandlers) ListKeys(w http.ResponseWriter, r *http.Request) {
	if !h.requireAdmin(w, r) {
		return
	}

	keys := h.keyStore.List()
	for i, key := range keys {
		keys[i] = h.keyStore.Snapshot(key)
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"object": "list",
		"data":   keys,
	})
}

// validateAllowedIPs checks that every entry is a valid IPv4/IPv6 address or CIDR.
func validateAllowedIPs(raw []string) ([]string, *models.APIError) {
	if len(raw) == 0 {
		return nil, nil
	}
	out := make([]string, 0, len(raw))
	for _, entry := range raw {
		s := strings.TrimSpace(entry)
		if s == "" {
			return nil, models.ErrBadRequest("invalid_allowed_ips", "allowed_ips entries must be non-empty IP addresses or CIDRs")
		}
		if strings.Contains(s, "/") {
			if _, err := netip.ParsePrefix(s); err != nil {
				return nil, models.ErrBadRequest("invalid_allowed_ips", fmt.Sprintf("invalid CIDR in allowed_ips: %q", s))
			}
		} else {
			if _, err := netip.ParseAddr(s); err != nil {
				return nil, models.ErrBadRequest("invalid_allowed_ips", fmt.Sprintf("invalid IP address in allowed_ips: %q", s))
			}
		}
		out = append(out, s)
	}
	return out, nil
}

// CreateKey handles POST /-/keys.
func (h *KeyHandlers) CreateKey(w http.ResponseWriter, r *http.Request) {
	if !h.requireAdmin(w, r) {
		return
	}

	var req gatewayadmin.CreateKeyRequest
	if tooLarge, err := decodeBoundedJSON(w, r, maxAdminKeyBodyBytes, &req, true); err != nil {
		if tooLarge {
			models.WriteError(w, errRequestTooLarge(maxAdminKeyBodyBytes))
			return
		}
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON: "+models.DescribeJSONError(err)))
		return
	}

	if req.Name == "" {
		models.WriteError(w, models.ErrBadRequest("missing_name", "name is required"))
		return
	}

	// A key's authority is set once, when it is created, by the platform:
	// org_id, and allow_policy_override on its playground key. The other
	// reserved names never come through this API (PUT refuses a change to
	// any of them), so a create that sends one is refused whole.
	if names := auth.NotPlatformSetMetadata(req.Metadata); len(names) > 0 {
		models.WriteError(w, models.ErrBadRequest("reserved_metadata", fmt.Sprintf(
			"metadata %s cannot be set when a key is created here: org_id and allow_policy_override are the only reserved names this API takes",
			strings.Join(names, ", "))))
		return
	}

	owner := ""
	if req.Owner != nil {
		owner = *req.Owner
	}
	mode := "off"
	if req.MetadataEnforcement != nil {
		mode = *req.MetadataEnforcement
	}
	if mode == "" || !config.ValidMetadataEnforcement(mode) {
		models.WriteError(w, models.ErrBadRequest("invalid_metadata_enforcement", "metadata_enforcement must be off, log_only or reject"))
		return
	}
	expiresAt, apiErr := parseKeyExpiry(req.ExpiresAt)
	if apiErr != nil {
		models.WriteError(w, apiErr)
		return
	}
	allowedIPs, apiErr := validateAllowedIPs(req.AllowedIps)
	if apiErr != nil {
		models.WriteError(w, apiErr)
		return
	}
	key, rawKey := h.keyStore.CreateExpiring(req.Name, owner, req.Models, req.Providers, req.Metadata, mode, expiresAt)
	if key == nil {
		models.WriteError(w, models.ErrBadRequest("person_required", "org_id and user_id are required"))
		return
	}
	if len(allowedIPs) > 0 {
		if updated, err := h.keyStore.SetAllowedIPs(key.ID, allowedIPs); err == nil {
			key = updated
		}
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusCreated)
	key = h.keyStore.Snapshot(key)
	resp := map[string]interface{}{
		"id":                   key.ID,
		"key":                  rawKey, // Full key shown only on creation.
		"key_prefix":           key.KeyPrefix,
		"metadata_enforcement": key.MetadataEnforcement,
		"name":                 key.Name,
		"owner":                key.Owner,
		"status":               key.Status,
		"models":               key.AllowedModels,
		"providers":            key.AllowedProviders,
		"allowed_ips":          key.AllowedIPs,
		"created_at":           key.CreatedAt,
	}
	if key.ExpiresAt != nil {
		resp["expires_at"] = key.ExpiresAt
	}
	json.NewEncoder(w).Encode(resp)
}

// parseKeyExpiry reads a create request's expires_at: nil when it is absent,
// else an RFC 3339 time that must be in the future. A key past its expiry
// authenticates nothing, so a create with one already past is refused rather
// than minting a key that never works.
func parseKeyExpiry(raw *string) (*time.Time, *models.APIError) {
	if raw == nil {
		return nil, nil
	}
	t, err := time.Parse(time.RFC3339, strings.TrimSpace(*raw))
	if err != nil {
		return nil, models.ErrBadRequest("invalid_expires_at",
			"expires_at must be an RFC 3339 timestamp, such as 2030-01-02T15:04:05Z")
	}
	if !t.After(time.Now()) {
		return nil, models.ErrBadRequest("invalid_expires_at", "expires_at must be in the future")
	}
	// Stored and shown in UTC, whatever offset the caller wrote.
	t = t.UTC()
	return &t, nil
}

// ImportKeys handles POST /-/keys/sync: the control plane pushes keys it holds
// that this gateway lacks, such as after a restart without startup sync. Keys
// travel by hash; the raw key never leaves the control plane. Additive: a key
// whose hash is already loaded is left as it is, revoked or not.
func (h *KeyHandlers) ImportKeys(w http.ResponseWriter, r *http.Request) {
	if !h.requireAdmin(w, r) {
		return
	}

	var req gatewayadmin.ImportKeysRequest
	decoder := json.NewDecoder(io.LimitReader(r.Body, 10<<20))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON: "+models.DescribeJSONError(err)))
		return
	}
	keys := make([]auth.SyncedKey, len(req.Keys))
	for i, k := range req.Keys {
		key, err := auth.SyncedKeyFromContract(k)
		if err != nil {
			models.WriteError(w, models.ErrBadRequest("invalid_key", fmt.Sprintf("keys[%d]: %v", i, err)))
			return
		}
		keys[i] = key
	}

	loaded := h.keyStore.LoadFromHashes(keys)
	slog.Info("keys imported from control plane", "received", len(keys), "loaded", loaded)

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(gatewayadmin.ImportKeysResponse{Received: len(keys), Loaded: loaded})
}

// GetKey handles GET /-/keys/{key_id}.
func (h *KeyHandlers) GetKey(w http.ResponseWriter, r *http.Request) {
	if !h.requireAdmin(w, r) {
		return
	}

	keyID := r.URL.Query().Get("key_id")
	if keyID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_key_id", "key_id is required"))
		return
	}

	key := h.keyStore.Snapshot(h.keyStore.Get(keyID))
	if key == nil {
		models.WriteError(w, models.ErrNotFound("key_not_found", "Key not found: "+keyID))
		return
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	resp := map[string]interface{}{
		"id":                   key.ID,
		"key_prefix":           key.KeyPrefix,
		"metadata_enforcement": key.MetadataEnforcement,
		"name":                 key.Name,
		"owner":                key.Owner,
		"status":               key.Status,
		"key_type":             key.KeyType,
		"created_at":           key.CreatedAt,
		"updated_at":           key.UpdatedAt,
	}
	if lastUsed := key.GetLastUsedAt(); lastUsed != nil {
		resp["last_used_at"] = lastUsed
	}
	if key.IsManaged() {
		resp["credit_balance"] = key.BalanceUSD()
	}
	if key.ExpiresAt != nil {
		resp["expires_at"] = key.ExpiresAt
	}
	if len(key.AllowedModels) > 0 {
		resp["allowed_models"] = key.AllowedModels
	}
	if len(key.AllowedProviders) > 0 {
		resp["allowed_providers"] = key.AllowedProviders
	}
	if len(key.Metadata) > 0 {
		resp["metadata"] = key.Metadata
	}
	json.NewEncoder(w).Encode(resp)
}

// RevokeKey handles DELETE /-/keys/{key_id}.
func (h *KeyHandlers) RevokeKey(w http.ResponseWriter, r *http.Request) {
	if !h.requireAdmin(w, r) {
		return
	}

	keyID := r.URL.Query().Get("key_id")
	if keyID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_key_id", "key_id is required"))
		return
	}

	if h.keyStore.ConfigKeyNotRevocable(keyID) {
		models.WriteError(w, &models.APIError{Status: http.StatusConflict, Type: models.ErrTypeInvalidRequest,
			Code: "config_key_not_revocable", Message: "Remove deployment keys from operator configuration"})
		return
	}
	revoked, keyHash := h.keyStore.RevokeWithIdentity(keyID)

	// A replica that does not hold the key has no credential identity to persist.
	// It writes the key ID to the durable ID tombstone set every replica reads at
	// admission (only for IDs of the minted random form), then sends it by ID. Only
	// when that write succeeded does it answer key_not_held_tombstoned; otherwise
	// it answers as for any revocation not broadcast, below. The answer stays 503,
	// so a caller that does not know the code keeps treating it as a failure. A
	// replica that holds the key (revoked here, even on a retry) takes the path below.
	if !revoked {
		if pub, ok := h.revocationPublisher.(keyRevocationUnheldPublisher); ok &&
			pub.TombstoneUnheldKeyID(r.Context(), keyID) == nil {
			models.WriteError(w, &models.APIError{Status: http.StatusServiceUnavailable, Type: models.ErrTypeServer,
				Code: "key_not_held_tombstoned", Message: "key not held here; revocation recorded for every replica"})
			return
		}
	}

	// Broadcast revocation to all other replicas via Redis pub/sub, even when
	// this replica does not hold the key: the replica that created it may be
	// the only one that does until the next sync. Unknown IDs are a no-op there.
	var publishErr error
	if pub, ok := h.revocationPublisher.(keyRevocationCredentialPublisher); ok {
		publishErr = pub.PublishCredentialWithError(r.Context(), keyID, keyHash)
	} else if pub, ok := h.revocationPublisher.(keyRevocationErrorPublisher); ok {
		publishErr = pub.PublishWithError(r.Context(), keyID)
	} else if h.revocationPublisher != nil {
		h.revocationPublisher.Publish(r.Context(), keyID)
	}
	if publishErr != nil {
		// Local revocation already took effect. Unknown identity or publication
		// failure cannot claim durable success; never expose transport details.
		models.WriteError(w, &models.APIError{Status: http.StatusServiceUnavailable, Type: models.ErrTypeServer,
			Code: "revocation_not_broadcast", Message: "revocation not broadcast"})
		return
	}

	if !revoked {
		models.WriteError(w, models.ErrNotFound("key_not_found", "Key not found: "+keyID))
		return
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	w.Write([]byte(`{"status":"revoked"}`))
}

// UpdateKey handles PUT /-/keys/{key_id}.
func (h *KeyHandlers) UpdateKey(w http.ResponseWriter, r *http.Request) {
	if !h.requireAdmin(w, r) {
		return
	}

	keyID := r.URL.Query().Get("key_id")
	if keyID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_key_id", "key_id is required"))
		return
	}

	var req gatewayadmin.UpdateKeyRequest
	if tooLarge, err := decodeBoundedJSON(w, r, maxAdminKeyBodyBytes, &req, true); err != nil {
		if tooLarge {
			models.WriteError(w, errRequestTooLarge(maxAdminKeyBodyBytes))
			return
		}
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON: "+models.DescribeJSONError(err)))
		return
	}

	var mode string
	if req.MetadataEnforcement != nil {
		if *req.MetadataEnforcement == "" || !config.ValidMetadataEnforcement(*req.MetadataEnforcement) {
			models.WriteError(w, models.ErrBadRequest("invalid_metadata_enforcement", "metadata_enforcement must be off, log_only or reject"))
			return
		}
		mode = *req.MetadataEnforcement
	}
	var validatedAllowedIPs []string
	if req.AllowedIps != nil {
		var ipErr *models.APIError
		validatedAllowedIPs, ipErr = validateAllowedIPs(req.AllowedIps)
		if ipErr != nil {
			models.WriteError(w, ipErr)
			return
		}
	}
	key, err := h.keyStore.Update(keyID, req.Name, req.Owner, req.Models, req.Providers, req.Metadata, mode)
	var reserved *auth.ReservedMetadataError
	switch {
	case errors.As(err, &reserved):
		models.WriteError(w, &models.APIError{
			Status:  http.StatusConflict,
			Type:    models.ErrTypeInvalidRequest,
			Code:    "reserved_metadata",
			Message: reserved.Error(),
		})
		return
	case err != nil:
		models.WriteError(w, models.ErrNotFound("key_not_found", "Key not found: "+keyID))
		return
	}
	if req.AllowedIps != nil {
		if updated, ipSetErr := h.keyStore.SetAllowedIPs(keyID, validatedAllowedIPs); ipSetErr == nil {
			key = updated
		}
	}
	key = h.keyStore.Snapshot(key)

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	resp := map[string]interface{}{
		"id":                   key.ID,
		"allowed_ips":          key.AllowedIPs,
		"key_prefix":           key.KeyPrefix,
		"metadata_enforcement": key.MetadataEnforcement,
		"name":                 key.Name,
		"owner":                key.Owner,
		"status":               key.Status,
		"key_type":             key.KeyType,
		"created_at":           key.CreatedAt,
		"updated_at":           key.UpdatedAt,
	}
	if lastUsed := key.GetLastUsedAt(); lastUsed != nil {
		resp["last_used_at"] = lastUsed
	}
	if key.ExpiresAt != nil {
		resp["expires_at"] = key.ExpiresAt
	}
	if len(key.AllowedModels) > 0 {
		resp["allowed_models"] = key.AllowedModels
	}
	if len(key.AllowedProviders) > 0 {
		resp["allowed_providers"] = key.AllowedProviders
	}
	if len(key.Metadata) > 0 {
		resp["metadata"] = key.Metadata
	}
	json.NewEncoder(w).Encode(resp)
}

// AddCredits handles POST /-/keys/{key_id}/credits.
func (h *KeyHandlers) AddCredits(w http.ResponseWriter, r *http.Request) {
	if !h.requireAdmin(w, r) {
		return
	}

	keyID := r.URL.Query().Get("key_id")
	if keyID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_key_id", "key_id is required"))
		return
	}

	var req struct {
		Amount float64 `json:"amount"` // USD
	}
	if tooLarge, err := decodeBoundedJSON(w, r, maxAdminSmallBodyBytes, &req, false); err != nil {
		if tooLarge {
			models.WriteError(w, errRequestTooLarge(maxAdminSmallBodyBytes))
			return
		}
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON: "+models.DescribeJSONError(err)))
		return
	}
	if req.Amount <= 0 {
		models.WriteError(w, models.ErrBadRequest("invalid_amount", "amount must be positive"))
		return
	}

	newBalance, ok := h.keyStore.AddCredits(keyID, req.Amount)
	if !ok {
		key := h.keyStore.Get(keyID)
		if key == nil {
			models.WriteError(w, models.ErrNotFound("key_not_found", "Key not found: "+keyID))
		} else {
			models.WriteError(w, models.ErrBadRequest("not_managed", "Key is not a managed key"))
		}
		return
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"key_id":         keyID,
		"added":          req.Amount,
		"credit_balance": newBalance,
	})
}
