package auth

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
)

// keySyncHTTPClient is a shared, reusable HTTP client for key sync.
const (
	defaultKeySyncPageSize = 2000
	maxKeySyncPages        = 1000
)

var keySyncHTTPClient = &http.Client{
	Timeout: 30 * time.Second,
	CheckRedirect: func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	},
}

// MigrationsPendingCode is the error code of the control plane's 503 answer to
// a key sync while its database has no key table: a new install whose
// bootstrap job has not migrated the database yet (futureagi
// agentcc/views/api_key_bulk.py).
const MigrationsPendingCode = "migrations_pending"

// ErrAppNotMigrated is SyncKeysFromControlPlane's error when the control plane
// answers 503 MigrationsPendingCode. See KeyStore.AppHasNoKeyTable.
var ErrAppNotMigrated = errors.New("the app's database has no key table yet: its migrations have not run, so it has made no key")

// isMigrationsPending reports whether a key sync answer is 503 with the
// error code MigrationsPendingCode.
func isMigrationsPending(status int, body []byte) bool {
	if status != http.StatusServiceUnavailable {
		return false
	}
	var answer struct {
		Code string `json:"code"`
	}
	return json.Unmarshal(body, &answer) == nil && answer.Code == MigrationsPendingCode
}

// SyncKeysFromControlPlane fetches all active API key hashes from the Django
// control plane and loads them into the KeyStore. A failure leaves the store
// as it was (config.yaml seed keys only, on a fresh start) and is returned for
// the caller to log. A 503 migrations_pending answer is ErrAppNotMigrated,
// recorded in the store as its latest answer (AppHasNoKeyTable) until another
// one comes.
func SyncKeysFromControlPlane(ctx context.Context, baseURL, adminToken string, ks *KeyStore) error {
	if baseURL == "" {
		slog.Info("key sync skipped: no control plane URL configured")
		return nil
	}

	endpoint := strings.TrimRight(baseURL, "/") + "/agentcc/api-keys/bulk/"
	noKeyTable := false
	defer func() { ks.appHasNoKeyTable.Store(noKeyTable) }()

	fetchedAt := ks.now()
	pull := ks.BeginKeySyncPull()

	var (
		allKeys       []SyncedKey
		totalReceived int
		rejected      int
		allComplete   = true
		afterID       string
		lastState     KeySyncState
		lastDeleg     *DelegationSnapshot
		hasState      bool
	)

	for page := 0; ; page++ {
		if page >= maxKeySyncPages {
			return newKeySyncError(keySyncResponseInvalid, http.StatusOK)
		}

		pageURL := endpoint + "?limit=" + strconv.Itoa(defaultKeySyncPageSize)
		if afterID != "" {
			pageURL += "&after_id=" + url.QueryEscape(afterID)
		}

		req, err := http.NewRequestWithContext(ctx, http.MethodGet, pageURL, nil)
		if err != nil {
			return newKeySyncError(keySyncRequestInvalid, 0)
		}
		if adminToken != "" {
			req.Header.Set("Authorization", "Bearer "+adminToken)
		}
		if hashes := ks.ConfigKeyHashes(); len(hashes) > 0 {
			req.Header.Set("X-Agentcc-Config-Key-Hashes", strings.Join(hashes, ","))
		}

		resp, err := keySyncHTTPClient.Do(req)
		if err != nil {
			return keySyncTransportError(err)
		}

		if resp.StatusCode != http.StatusOK {
			body, _ := io.ReadAll(io.LimitReader(resp.Body, 1024))
			resp.Body.Close()
			if isMigrationsPending(resp.StatusCode, body) {
				noKeyTable = true
				return newKeySyncError(keySyncMigrationsPending, resp.StatusCode)
			}
			return newKeySyncError(keySyncHTTPStatus, resp.StatusCode)
		}

		var envelope struct {
			KeySyncState
			Status      bool                       `json:"status"`
			Result      *[]*gatewayadmin.SyncedKey `json:"result"`
			Delegation  *DelegationSnapshot        `json:"delegation"`
			Complete    *bool                      `json:"complete"`
			NextAfterID *string                    `json:"next_after_id"`
		}
		decodeErr := json.NewDecoder(io.LimitReader(resp.Body, 10<<20)).Decode(&envelope)
		resp.Body.Close()
		if decodeErr != nil {
			return newKeySyncError(keySyncResponseInvalid, resp.StatusCode)
		}

		if !envelope.Status {
			return newKeySyncError(keySyncStatusFalse, resp.StatusCode)
		}

		if envelope.Result == nil {
			if page == 0 {
				slog.Warn("key sync: response has no result list, keeping current keys")
				return nil
			}
			return newKeySyncError(keySyncResponseInvalid, resp.StatusCode)
		}

		lastState = envelope.KeySyncState
		hasState = true
		if envelope.Delegation != nil {
			lastDeleg = envelope.Delegation
		}

		result := *envelope.Result
		totalReceived += len(result)

		for i, k := range result {
			key, err := SyncedKeyFromContract(k)
			if err != nil {
				slog.Warn("key sync: leaving out a malformed key", "index", i,
					"error", newKeySyncError(keySyncKeyInvalid, resp.StatusCode))
				rejected++
				continue
			}
			allKeys = append(allKeys, key)
		}

		if envelope.Complete == nil || !*envelope.Complete {
			allComplete = false
		}

		nextAfter := ""
		if envelope.NextAfterID != nil {
			nextAfter = strings.TrimSpace(*envelope.NextAfterID)
		}
		if nextAfter == "" {
			break
		}
		if nextAfter == afterID {
			return newKeySyncError(keySyncResponseInvalid, resp.StatusCode)
		}
		afterID = nextAfter
	}

	if len(allKeys) == 0 && rejected > 0 {
		slog.Warn("key sync: every key in the response was malformed, keeping current keys",
			"keys_received", totalReceived,
		)
		return nil
	}

	if lastDeleg != nil || hasState {
		ks.syncDelegations(lastDeleg, fetchedAt, ks.now())
	}

	if allComplete && totalReceived == 0 && !lastState.authoritative() {
		removed, kept, ok := ks.ApplyCompleteEmptyPull(pull)
		if !ok {
			slog.Info("key sync: a later key sync was applied first, leaving this response out")
			return nil
		}
		slog.Info("key sync from control plane completed: control plane holds no keys",
			"keys_removed", removed,
			"new_keys_kept", kept,
		)
		return nil
	}

	if totalReceived == 0 {
		slog.Debug("key sync: control plane returned empty key set")
	}

	loaded, ok := ks.applyPulledKeysWithState(pull, allKeys, fetchedAt, false, lastState)
	if !ok {
		slog.Info("key sync: a later key sync was applied first, leaving this response out",
			"keys_received", totalReceived,
		)
		return nil
	}
	slog.Info("key sync from control plane completed",
		"keys_received", totalReceived,
		"keys_synced", loaded,
	)
	return nil
}
