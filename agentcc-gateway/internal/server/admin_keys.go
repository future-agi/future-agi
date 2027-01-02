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
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
	"github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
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

// keyRevocationVersionedPublisher adds optional sync-version propagation to
// ID-only revocation broadcasts without breaking existing mocks.
type keyRevocationVersionedPublisher interface {
	PublishVersionedWithError(ctx context.Context, keyID string, version int64) error
}

// keyRevocationCredentialPublisher persists the captured credential identity,
// not the potentially reusable administrative/configuration slot ID.
type keyRevocationCredentialPublisher interface {
	PublishCredentialWithError(ctx context.Context, keyID, keyHash string) error
}

// keyRevocationVersionedCredentialPublisher adds optional sync-version
// propagation to durable credential revocation broadcasts.
type keyRevocationVersionedCredentialPublisher interface {
	PublishCredentialVersionedWithError(ctx context.Context, keyID, keyHash string, version int64) error
}

// keyRevocationUnheldPublisher records, durably and by ID, the revocation of a
// key this replica does not hold (redisstate TombstoneUnheldKeyID).
type keyRevocationUnheldPublisher interface {
	TombstoneUnheldKeyID(ctx context.Context, keyID string) error
}

// keyRevocationVersionedUnheldPublisher adds optional sync-version propagation
// to unheld-key ID revocation broadcasts while keeping the raw ID tombstone.
type keyRevocationVersionedUnheldPublisher interface {
	TombstoneUnheldKeyIDVersioned(ctx context.Context, keyID string, version int64) error
}

// SharedCreatedKeyStore replicates newly created key metadata across replicas
// so a key minted on one replica can immediately authenticate on another.
type SharedCreatedKeyStore interface {
	Save(ctx context.Context, key *auth.APIKey) error
	Delete(ctx context.Context, keyHash string) error
}

// SharedKeyCreditStore persists prepaid managed-key top-ups in Redis so
// top-ups survive subsequent balance checks and are visible across replicas.
type SharedKeyCreditStore interface {
	// LookupBalance reads a key's shared balance and reports whether it exists.
	LookupBalance(keyID string) (int64, bool, error)
	// TopUpMicros adds amount once for each idempotencyKey (redisstate.CreditStore).
	TopUpMicros(ctx context.Context, keyID string, amount int64, idempotencyKey string) (int64, error)
}

// KeyHandlers provides admin CRUD for API keys.
type KeyHandlers struct {
	keyStore            *auth.KeyStore
	adminToken          string
	adminAuth           adminBearerCheck
	revocationPublisher KeyRevocationPublisher // nil = single-instance mode
	sharedCreatedKeys   SharedCreatedKeyStore  // nil = single-instance mode
	creditStore         SharedKeyCreditStore   // nil = single-instance mode
	spend               *keyscope.Spend        // the keyscope plugin's; nil = budgets not wired
	authoringMeterReady bool
}

// SetKeyScopeSpend attaches the spend store the keyscope plugin enforces key
// budgets with, so GetKey reports a budgeted key's spend.
func (h *KeyHandlers) SetKeyScopeSpend(spend *keyscope.Spend) {
	h.spend = spend
}

// budgetReport is a budgeted key's budget and its spend this period.
// State is "ok" with SpentUSD, "unreadable" when the spend store cannot be
// read, or "invalid" when the key's budget entries do not parse.
func (h *KeyHandlers) budgetReport(key *auth.APIKey) (gatewayadmin.KeyBudgetReport, bool) {
	b, ok := keyscope.ParseBudget(key.Metadata)
	if !ok {
		return gatewayadmin.KeyBudgetReport{}, false
	}
	report := gatewayadmin.KeyBudgetReport{Period: b.Period, State: "invalid"}
	if !b.Valid() {
		return report, true
	}
	limit := float64(b.LimitMicros) / 1_000_000
	report.LimitUSD, report.State = &limit, "unreadable"
	if h.spend == nil {
		return report, true
	}
	if spent := h.spend.Spent(key.Metadata["org_id"], key.ID, b, time.Now()); spent != keyscope.SpentUnreadable {
		usd := float64(spent) / 1_000_000
		report.SpentUSD, report.State = &usd, "ok"
	}
	return report, true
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

// SetSharedCreatedKeyStore attaches a shared store for newly minted keys so
// every replica can authenticate them immediately.
func (h *KeyHandlers) SetSharedCreatedKeyStore(store SharedCreatedKeyStore) {
	h.sharedCreatedKeys = store
}

// SetCreditStore attaches a shared Redis credit store so prepaid managed-key
// top-ups update Redis atomically and are visible across all replicas.
func (h *KeyHandlers) SetCreditStore(store SharedKeyCreditStore) {
	h.creditStore = store
}

// balanceMicros returns the current balance for a managed key. A shared store
// is authoritative when configured, while an unavailable or empty store makes
// the balance unknown. Without a shared store, the local key mirror is used.
func (h *KeyHandlers) balanceMicros(key *auth.APIKey) (int64, bool) {
	if h.creditStore == nil {
		return key.BalanceMicros(), true
	}
	balance, exists, err := h.creditStore.LookupBalance(key.ID)
	if err != nil || !exists {
		return 0, false
	}
	return balance, true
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

// validateAllowedIPs checks that every entry in raw is a valid IPv4, IPv6,
// or CIDR address string.
func validateAllowedIPs(raw []string) ([]string, *models.APIError) {
	cleaned, err := auth.ValidateAllowedIPs(raw)
	if err != nil {
		return nil, models.ErrBadRequest("invalid_allowed_ips", err.Error())
	}
	return cleaned, nil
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
	// org_id, and allow_policy_override on its playground key. Bundle entitlement
	// (bundle_*) and billing_mode may NEVER be supplied on key creation (only via
	// control-plane key sync), and PUT refuses any change to reserved names.
	if names := auth.NotCreateSettableMetadata(req.Metadata); len(names) > 0 {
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
	validatedAllowedIPs, ipErr := validateAllowedIPs(req.AllowedIps)
	if ipErr != nil {
		models.WriteError(w, ipErr)
		return
	}
	var key *auth.APIKey
	var rawKey string
	switch {
	case req.KeyType == nil:
		key, rawKey = h.keyStore.CreateExpiring(req.Name, owner, req.Models, req.Providers, req.Metadata, mode, expiresAt)
	case *req.KeyType == auth.KeyTypePlatformSandbox:
		var err error
		if key, rawKey, err = h.keyStore.CreatePlatformSandbox(req.Name, owner, req.Models, req.Providers, req.Metadata, mode, expiresAt); err != nil {
			models.WriteError(w, models.ErrBadRequest("invalid_key_type", err.Error()))
			return
		}
	default:
		models.WriteError(w, models.ErrBadRequest("invalid_key_type", "key_type, when set, must be platform_sandbox"))
		return
	}
	if key == nil {
		models.WriteError(w, models.ErrBadRequest("person_required", "org_id and user_id are required"))
		return
	}
	if len(validatedAllowedIPs) > 0 {
		if updated, err := h.keyStore.SetAllowedIPs(key.ID, validatedAllowedIPs); err == nil {
			key = updated
		}
	}

	key = h.keyStore.Snapshot(key)
	if h.sharedCreatedKeys != nil {
		if err := h.sharedCreatedKeys.Save(r.Context(), key); err != nil {
			slog.Warn("shared created key save failed", "key_id", key.ID, "error", err)
		}
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusCreated)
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
		if key.KeyType == "internal" && !h.authoringMeterReady {
			models.WriteError(w, models.ErrBadRequest("authoring_meter_unavailable", "Authoring keys require authenticated request-log delivery"))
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
		if balance, known := h.balanceMicros(key); known {
			resp["credit_balance"] = auth.MicrosToUSD(balance)
		}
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
	if len(key.AllowedIPs) > 0 {
		resp["allowed_ips"] = key.AllowedIPs
	}
	if len(key.Metadata) > 0 {
		resp["metadata"] = key.Metadata
	}
	if budget, ok := h.budgetReport(key); ok {
		resp["budget"] = budget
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
	version, ok := syncVersion(r)
	if !ok {
		models.WriteError(w, models.ErrBadRequest("invalid_sync_version", "sync_version must be a whole number of 1 or more"))
		return
	}

	if h.keyStore.ConfigKeyNotRevocable(keyID) {
		models.WriteError(w, &models.APIError{Status: http.StatusConflict, Type: models.ErrTypeInvalidRequest,
			Code: "config_key_not_revocable", Message: "Remove deployment keys from operator configuration"})
		return
	}
	revoked, keyHash, prevHash := h.keyStore.RevokeVersionedWithIdentities(keyID, version)
	if h.sharedCreatedKeys != nil {
		if keyHash != "" {
			_ = h.sharedCreatedKeys.Delete(r.Context(), keyHash)
		}
		if prevHash != "" {
			_ = h.sharedCreatedKeys.Delete(r.Context(), prevHash)
		}
	}

	// A replica that does not hold the key has no credential identity to persist.
	// It writes the key ID to the durable ID tombstone set every replica reads at
	// admission (only for IDs of the minted random form), then sends it by ID. Only
	// when that write succeeded does it answer key_not_held_tombstoned; otherwise
	// it answers as for any revocation not broadcast, below. The answer stays 503,
	// so a caller that does not know the code keeps treating it as a failure. A
	// replica that holds the key (revoked here, even on a retry) takes the path below.
	if !revoked {
		var unheldErr error
		hasUnheld := false
		if version > 0 {
			if pub, ok := h.revocationPublisher.(keyRevocationVersionedUnheldPublisher); ok {
				hasUnheld = true
				unheldErr = pub.TombstoneUnheldKeyIDVersioned(r.Context(), keyID, version)
			}
		}
		if !hasUnheld {
			if pub, ok := h.revocationPublisher.(keyRevocationUnheldPublisher); ok {
				hasUnheld = true
				unheldErr = pub.TombstoneUnheldKeyID(r.Context(), keyID)
			}
		}
		if hasUnheld && unheldErr == nil {
			models.WriteError(w, &models.APIError{Status: http.StatusServiceUnavailable, Type: models.ErrTypeServer,
				Code: "key_not_held_tombstoned", Message: "key not held here; revocation recorded for every replica"})
			return
		}
	}

	// Broadcast revocation to all other replicas via Redis pub/sub, even when
	// this replica does not hold the key: the replica that created it may be
	// the only one that does until the next sync. Unknown IDs are a no-op there.
	var publishErr error
	if pub, ok := h.revocationPublisher.(keyRevocationVersionedCredentialPublisher); ok && version > 0 {
		publishErr = pub.PublishCredentialVersionedWithError(r.Context(), keyID, keyHash, version)
		if publishErr == nil && prevHash != "" {
			publishErr = pub.PublishCredentialVersionedWithError(r.Context(), keyID, prevHash, version)
		}
	} else if pub, ok := h.revocationPublisher.(keyRevocationCredentialPublisher); ok {
		publishErr = pub.PublishCredentialWithError(r.Context(), keyID, keyHash)
		// A rotated key's previous secret is tombstoned too, so a replica that
		// has not pulled the rotation stops accepting it now (TH-14033).
		if publishErr == nil && prevHash != "" {
			publishErr = pub.PublishCredentialWithError(r.Context(), keyID, prevHash)
		}
	} else if pub, ok := h.revocationPublisher.(keyRevocationVersionedPublisher); ok && version > 0 {
		publishErr = pub.PublishVersionedWithError(r.Context(), keyID, version)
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

// syncVersion reads the control plane's version of the key an update is for,
// from the request's sync_version query parameter. It travels as a parameter,
// not in the body: a gateway that predates versions refuses an unknown body
// field but ignores an unknown parameter. With none, as from a control plane
// that predates versions, the update is unversioned (0). One that is present
// must be a single whole number of 1 or more.
func syncVersion(r *http.Request) (int64, bool) {
	values, ok := r.URL.Query()["sync_version"]
	if !ok {
		return 0, true
	}
	if len(values) != 1 {
		return 0, false
	}
	v, err := strconv.ParseInt(values[0], 10, 64)
	if err != nil || v < 1 {
		return 0, false
	}
	return v, true
}

// updatedExpiry reads the key's expiry from an update's expires_at query parameter, for
// the reason that syncVersion gives: an RFC 3339 time, or empty for none. nil without
// the parameter. A time that has passed is taken: the key has expired.
func updatedExpiry(r *http.Request) (*auth.KeyExpiry, *models.APIError) {
	values, ok := r.URL.Query()["expires_at"]
	if !ok {
		return nil, nil
	}
	if len(values) == 1 && values[0] == "" {
		return &auth.KeyExpiry{}, nil
	}
	at, err := time.Parse(time.RFC3339, values[0])
	if err != nil || len(values) != 1 {
		return nil, models.ErrBadRequest("invalid_expires_at",
			"expires_at must be an RFC 3339 timestamp, such as 2030-01-02T15:04:05Z, or empty")
	}
	at = at.UTC()
	return &auth.KeyExpiry{At: &at}, nil
}

// UpdateKey handles PUT /-/keys/{key_id}, with sync_version, the control
// plane's version of the key, and expires_at as optional query parameters. A versioned
// update applies only when it is newer than the version this gateway holds
// for the key, and answers with the key as kept either way (see
// auth.KeyStore.UpdateVersioned).
func (h *KeyHandlers) UpdateKey(w http.ResponseWriter, r *http.Request) {
	if !h.requireAdmin(w, r) {
		return
	}

	keyID := r.URL.Query().Get("key_id")
	if keyID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_key_id", "key_id is required"))
		return
	}
	version, ok := syncVersion(r)
	if !ok {
		models.WriteError(w, models.ErrBadRequest("invalid_sync_version", "sync_version must be a whole number of 1 or more"))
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
	var allowedIPsUpdate []string
	if req.AllowedIps != nil {
		validatedAllowedIPs, ipErr := validateAllowedIPs(req.AllowedIps)
		if ipErr != nil {
			models.WriteError(w, ipErr)
			return
		}
		if len(validatedAllowedIPs) == 0 {
			// Non-nil empty slice signals explicit clear to UpdateVersionedWithAllowedIPs.
			allowedIPsUpdate = []string{}
		} else {
			allowedIPsUpdate = validatedAllowedIPs
		}
	}
	expiry, apiErr := updatedExpiry(r)
	if apiErr != nil {
		models.WriteError(w, apiErr)
		return
	}
	key, err := h.keyStore.UpdateVersionedWithExpiry(keyID, version, req.Name, req.Owner, req.Models, req.Providers, req.Metadata, allowedIPsUpdate, expiry, mode)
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
	key = h.keyStore.Snapshot(key)
	if h.sharedCreatedKeys != nil && key.KeyHash != "" {
		if err := h.sharedCreatedKeys.Save(r.Context(), key); err != nil {
			_ = h.sharedCreatedKeys.Delete(r.Context(), key.KeyHash)
			slog.Warn("shared created key refresh failed", "key_id", key.ID, "error", err)
		}
	}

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
	if len(key.AllowedIPs) > 0 {
		resp["allowed_ips"] = key.AllowedIPs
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
		Amount         float64 `json:"amount"`          // USD
		IdempotencyKey string  `json:"idempotency_key"` // optional retry guard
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
	amountMicros := auth.USDToMicros(req.Amount)
	if amountMicros <= 0 {
		models.WriteError(w, models.ErrBadRequest("invalid_amount", "amount must be positive"))
		return
	}

	key := h.keyStore.Get(keyID)
	if key == nil {
		models.WriteError(w, models.ErrNotFound("key_not_found", "Key not found: "+keyID))
		return
	}
	if key.KeyType != "managed" {
		models.WriteError(w, models.ErrBadRequest("not_managed", "Key is not a managed key"))
		return
	}

	var newBalance float64
	if h.creditStore != nil {
		idemKey := strings.TrimSpace(r.Header.Get("Idempotency-Key"))
		if idemKey == "" {
			idemKey = strings.TrimSpace(req.IdempotencyKey)
		}
		again := "Send it again with the same Idempotency-Key."
		if idemKey == "" {
			// The Redis client sends a command again after a lost connection.
			idemKey = middleware.NewID()
			again = "Send it again with Idempotency-Key " + idemKey + "."
		}
		newMicros, err := h.creditStore.TopUpMicros(r.Context(), keyID, amountMicros, idemKey)
		if err != nil {
			switch {
			case errors.Is(err, redisstate.ErrBalanceAbsent):
				models.WriteError(w, models.ErrServiceUnavailable("Key credit balance is absent in Redis; top-up refused"))
			case errors.Is(err, redisstate.ErrTopUpKeyReused):
				models.WriteError(w, models.ErrIdempotencyReused("Idempotency-Key was used for a top-up with another amount"))
			case errors.Is(err, redisstate.ErrCreditStoreUnavailable):
				models.WriteError(w, models.ErrServiceUnavailable("Redis credit store is unavailable; top-up was not applied"))
			default:
				models.WriteError(w, models.ErrServiceUnavailable("Redis did not confirm the top-up. It may have been applied. "+again))
			}
			return
		}
		key.SetBalanceMicros(newMicros)
		newBalance = auth.MicrosToUSD(newMicros)
	} else {
		var ok bool
		newBalance, ok = h.keyStore.AddCredits(keyID, req.Amount)
		if !ok {
			models.WriteError(w, models.ErrBadRequest("not_managed", "Key is not a managed key"))
			return
		}
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"key_id":         keyID,
		"added":          req.Amount,
		"credit_balance": newBalance,
	})
}
