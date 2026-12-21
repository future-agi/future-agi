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

const (
	// keySyncPageLimit bounds each bulk sync HTTP response well under the
	// 10 MiB per-page decode limit while keeping page counts small.
	keySyncPageLimit = 5000
	// maxKeySyncPages caps total pages fetched in one pull so a misbehaving
	// cursor cannot loop indefinitely.
	maxKeySyncPages = 200
)

// keySyncHTTPClient is a shared, reusable HTTP client for key sync. It does
// not follow redirects: a redirect is not a key set, so it fails the sync as
// any status other than 200 does, and the request goes nowhere else.
var keySyncHTTPClient = &http.Client{
	Timeout: 15 * time.Second,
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
// one comes. Pulls may overlap (the startup and periodic syncs run side by
// side): a response is applied only if no pull that started after it has been
// applied already.
func SyncKeysFromControlPlane(ctx context.Context, baseURL, adminToken string, ks *KeyStore) error {
	if baseURL == "" {
		slog.Info("key sync skipped: no control plane URL configured")
		return nil
	}
	noKeyTable := false
	defer func() { ks.appHasNoKeyTable.Store(noKeyTable) }()

	endpoint := baseURL + "/agentcc/api-keys/bulk/"
	// The sync grace window counts back from here: a key created after this
	// may be missing from the list however fast the answer comes.
	fetchedAt := ks.now()
	// Recorded before the first request is sent and never after: a key added
	// while the pull is out is one the response may not list yet.
	pull := ks.BeginKeySyncPull()

	var (
		allKeys       []SyncedKey
		totalReceived int
		rejected      int
		allComplete   = true
		afterID       string
		syncState     KeySyncState
		delegation    *DelegationSnapshot
		// versions is each listed key's version by ID, from every page's
		// versions map; a control plane that predates versions sends none.
		versions = map[string]int64{}
	)
	configHashes := ks.ConfigKeyHashes()

	for page := 0; ; page++ {
		if page >= maxKeySyncPages {
			return newKeySyncError(keySyncResponseInvalid, 0)
		}

		pageURL := endpoint + "?limit=" + strconv.Itoa(keySyncPageLimit)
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
		if len(configHashes) > 0 {
			req.Header.Set("X-Agentcc-Config-Key-Hashes", strings.Join(configHashes, ","))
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

		// Django response format: {"status": true, "result": [...], "complete": true, "next_after_id": "..."}.
		// complete says every row in the slice had a stored hash; a control
		// plane that predates it omits it. Older control planes ignore limit
		// and omit next_after_id, completing in one request.
		var envelope struct {
			KeySyncState
			Status      bool                       `json:"status"`
			Result      *[]*gatewayadmin.SyncedKey `json:"result"`
			Complete    *bool                      `json:"complete"`
			NextAfterID *string                    `json:"next_after_id"`
			Delegation  *DelegationSnapshot        `json:"delegation"`
			Versions    map[string]int64           `json:"versions"`
		}
		decodeErr := json.NewDecoder(io.LimitReader(resp.Body, 10<<20)).Decode(&envelope)
		resp.Body.Close()
		if decodeErr != nil {
			return newKeySyncError(keySyncResponseInvalid, resp.StatusCode)
		}

		if !envelope.Status {
			return newKeySyncError(keySyncStatusFalse, resp.StatusCode)
		}

		// A null or missing result is not a key set: the store is left as it is.
		if envelope.Result == nil {
			if page == 0 {
				slog.Warn("key sync: response has no result list, keeping current keys")
				return nil
			}
			return newKeySyncError(keySyncResponseInvalid, resp.StatusCode)
		}
		result := *envelope.Result
		totalReceived += len(result)

		if envelope.Snapshot != nil {
			syncState.Snapshot = envelope.Snapshot
		}
		if len(envelope.Retired) > 0 {
			syncState.Retired = append(syncState.Retired, envelope.Retired...)
		}
		if envelope.ConfigConflicts != nil {
			syncState.ConfigConflicts = envelope.ConfigConflicts
		}
		if envelope.Delegation != nil {
			delegation = envelope.Delegation
		}
		for id, version := range envelope.Versions {
			if version > 0 {
				versions[id] = version
			}
		}

		// A malformed key is left out rather than failing the sync: it could not
		// authenticate anyway, and every other key would go with it.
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

	// Each key takes its version from the versions map; a key the map leaves
	// out loads unversioned, as from a control plane that predates versions.
	for i := range allKeys {
		allKeys[i].Version = versions[allKeys[i].ID]
	}

	// Keys were sent but none could be read: that is not an empty key set.
	if len(allKeys) == 0 && rejected > 0 {
		slog.Warn("key sync: every key in the response was malformed, keeping current keys",
			"keys_received", totalReceived,
		)
		return nil
	}

	// The control plane says it holds no keys at all: synced keys go, keys
	// from config.yaml stay, and so do keys added while the request was out
	// or shortly before it (see ApplyCompleteEmptyPull).
	if allComplete && totalReceived == 0 {
		removed, kept, ok := ks.applyCompleteEmptyPull(pull, fetchedAt, syncState)
		if !ok {
			slog.Info("key sync: a later key sync was applied first, leaving this response out")
			return nil
		}
		ks.syncDelegations(delegation, fetchedAt, ks.now())
		slog.Info("key sync from control plane completed: control plane holds no keys",
			"keys_removed", removed,
			"new_keys_kept", kept,
		)
		return nil
	}

	// No keys is normal until the first one is created, and every periodic
	// sync sees it. Without complete, the guard keeps keys synced earlier.
	if totalReceived == 0 {
		slog.Debug("key sync: control plane returned empty key set")
	}

	loaded, ok := ks.applyPulledList(pull, allKeys, fetchedAt, syncState)
	if !ok {
		slog.Info("key sync: a later key sync was applied first, leaving this response out",
			"keys_received", totalReceived,
		)
		return nil
	}
	// Freshness starts at application. Keep the fetch-start watermark only for
	// ordering concurrent startup/periodic responses and the key grace window.
	ks.syncDelegations(delegation, fetchedAt, ks.now())
	slog.Info("key sync from control plane completed",
		"keys_received", totalReceived,
		"keys_rejected", rejected,
		"keys_synced", loaded,
	)
	return nil
}
