package auth

import (
	"context"
	"encoding/json"
	"fmt"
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
	// keySyncPageMaxBytes is the most of one page's response that is read; a
	// longer page fails the sync.
	keySyncPageMaxBytes = 10 << 20
	// syncedKeyMaxBytes is the most one key may take in a page. The control
	// plane leaves out a larger key, and so does the gateway.
	syncedKeyMaxBytes = 32 << 10
)

// Limits on one whole sync: a cursor that never reaches a last page, or a key
// set larger than a sync may keep in memory, fails it. Variables so tests can
// lower them.
var (
	maxKeySyncPages = 200
	keySyncMaxPages = 4096
	keySyncMaxBytes = 256 << 20
)

// Time limits on one sync. Each page has keySyncPageTimeout; the whole walk
// has keySyncTimeout. Variables so tests can lower them.
var (
	keySyncPageTimeout = 15 * time.Second
	keySyncTimeout     = 2 * time.Minute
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

// keySyncPage is one page of the control plane's key set:
// {"status": true, "result": [...], "complete": true, "next_after_id": "...", "versioned": true}.
type keySyncPage struct {
	Status      bool               `json:"status"`
	Result      *[]json.RawMessage `json:"result"`
	Complete    *bool              `json:"complete"`
	NextAfterID *string            `json:"next_after_id"`
	// Versioned is true when every row of the page carries its sync_version.
	Versioned *bool `json:"versioned"`
}

// versioned reports whether the page says its rows are versioned.
func (p *keySyncPage) versioned() bool {
	return p.Versioned != nil && *p.Versioned
}

// syncedKeyRow is one key as a page carries it: the contract's SyncedKey, and
// sync_version, the control plane's version of the key.
type syncedKeyRow struct {
	gatewayadmin.SyncedKey
	SyncVersion json.RawMessage `json:"sync_version"`
}

// rowVersion reads the sync_version of a versioned row. It reports false when
// the row has none, or one that is not a whole number of 1 or more.
func (r *syncedKeyRow) rowVersion() (int64, bool) {
	if len(r.SyncVersion) == 0 {
		return 0, false
	}
	var v *int64
	if err := json.Unmarshal(r.SyncVersion, &v); err != nil || v == nil || *v < 1 {
		return 0, false
	}
	return *v, true
}

// SyncKeysFromControlPlane fetches all active API key hashes from the Django
// control plane using limit/after_id keyset pagination and loads them into the
// KeyStore. A failure leaves the store as it was (config.yaml seed keys only,
// on a fresh start) and is returned for the caller to log. Pulls may overlap:
// a response is applied only if no pull that started after it has been applied
// already. When every page carries "versioned": true, rows are applied with
// per-key sync_version ordering; otherwise the pull applies as a legacy set.
func SyncKeysFromControlPlane(ctx context.Context, baseURL, adminToken string, ks *KeyStore) error {
	if baseURL == "" {
		slog.Info("key sync skipped: no control plane URL configured")
		return nil
	}

	endpoint := baseURL + "/agentcc/api-keys/bulk/"
	walkCtx, endWalk := context.WithTimeout(ctx, keySyncTimeout)
	defer endWalk()

	// Recorded before the first request is sent and never after: a key added
	// or noticed while the pull is out is tracked against this snapshot.
	pull := ks.BeginKeySyncPull()

	pageLimitCap := min(maxKeySyncPages, keySyncMaxPages)
	var (
		allKeys       []SyncedKey
		totalReceived int
		rejected      int
		setBytes      int
		allComplete   = true
		versioned     = false
		afterID       string
	)

	for page := 0; ; page++ {
		if page >= pageLimitCap {
			return fmt.Errorf("key sync exceeded max page limit (%d)", pageLimitCap)
		}

		pageURL := endpoint + "?limit=" + strconv.Itoa(keySyncPageLimit)
		if afterID != "" {
			pageURL += "&after_id=" + url.QueryEscape(afterID)
		}

		pageCtx, endPage := context.WithTimeout(walkCtx, keySyncPageTimeout)
		req, err := http.NewRequestWithContext(pageCtx, http.MethodGet, pageURL, nil)
		if err != nil {
			endPage()
			return fmt.Errorf("building key sync request: %w", err)
		}
		if adminToken != "" {
			req.Header.Set("Authorization", "Bearer "+adminToken)
		}

		resp, err := keySyncHTTPClient.Do(req)
		if err != nil {
			endPage()
			if ctx.Err() == nil && walkCtx.Err() != nil {
				return fmt.Errorf("key sync: %s did not send its last page within %s (%d pages read): %w",
					endpoint, keySyncTimeout, page, err)
			}
			return fmt.Errorf("key sync unreachable: %w", err)
		}

		if resp.StatusCode != http.StatusOK {
			body, _ := io.ReadAll(io.LimitReader(resp.Body, 1024))
			resp.Body.Close()
			endPage()
			return fmt.Errorf("key sync returned status %d from %s: %s", resp.StatusCode, endpoint, body)
		}

		var envelope keySyncPage
		decodeErr := json.NewDecoder(io.LimitReader(resp.Body, keySyncPageMaxBytes)).Decode(&envelope)
		resp.Body.Close()
		endPage()
		if decodeErr != nil {
			return fmt.Errorf("parsing key sync response: %w", decodeErr)
		}

		if !envelope.Status {
			return fmt.Errorf("key sync: status=false")
		}

		// A null or missing result is not a key set: the store is left as it is.
		if envelope.Result == nil {
			if page == 0 {
				slog.Warn("key sync: response has no result list, keeping current keys", "url", endpoint)
				return nil
			}
			return fmt.Errorf("key sync: page %d response has no result list", page)
		}

		if page == 0 {
			versioned = envelope.versioned()
		} else if envelope.versioned() != versioned {
			return fmt.Errorf("key sync: the pages from %s disagree on whether the key set is versioned (page %d)",
				endpoint, page+1)
		}

		result := *envelope.Result
		for _, raw := range result {
			setBytes += len(raw)
		}
		if setBytes > keySyncMaxBytes {
			return fmt.Errorf("key sync: the key set from %s is over %d bytes", endpoint, keySyncMaxBytes)
		}

		var pageRejected int
		allKeys, pageRejected = appendSyncedKeys(allKeys, result, totalReceived, versioned)
		rejected += pageRejected
		totalReceived += len(result)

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
			return fmt.Errorf("key sync: non-advancing cursor %q", nextAfter)
		}
		afterID = nextAfter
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

	// No keys is normal until the first one is created, and every periodic
	// sync sees it. Without complete, the guard keeps keys synced earlier.
	if totalReceived == 0 {
		slog.Debug("key sync: control plane returned empty key set",
			"url", endpoint,
		)
	}

	loaded, ok := ks.ApplyPulledKeysVersioned(pull, allKeys, versioned)
	if !ok {
		slog.Info("key sync: a later key sync was applied first, leaving this response out",
			"keys_received", totalReceived,
		)
		return nil
	}
	slog.Info("key sync from control plane completed",
		"keys_received", totalReceived,
		"keys_synced", loaded,
		"versioned", versioned,
	)
	return nil
}

// appendSyncedKeys appends the keys of one page that the store can load. A key
// over syncedKeyMaxBytes or a malformed one is left out rather than failing
// the sync. In a versioned pull each key takes the sync_version its row
// carries, and a row without one, or with one below 1, is malformed.
func appendSyncedKeys(keys []SyncedKey, page []json.RawMessage, first int, versioned bool) ([]SyncedKey, int) {
	rejected := 0
	for i, raw := range page {
		if len(raw) > syncedKeyMaxBytes {
			slog.Warn("key sync: leaving out a key over the size limit",
				"index", first+i, "bytes", len(raw), "limit", syncedKeyMaxBytes)
			rejected++
			continue
		}
		var row syncedKeyRow
		if err := json.Unmarshal(raw, &row); err != nil {
			slog.Warn("key sync: leaving out a malformed key", "index", first+i, "error", err)
			rejected++
			continue
		}
		key, err := SyncedKeyFromContract(&row.SyncedKey)
		if err != nil {
			slog.Warn("key sync: leaving out a malformed key", "index", first+i, "error", err)
			rejected++
			continue
		}
		if versioned {
			v, ok := row.rowVersion()
			if !ok {
				slog.Warn("key sync: leaving out a key without a sync_version of 1 or more", "index", first+i)
				rejected++
				continue
			}
			key.Version = v
		}
		keys = append(keys, key)
	}
	return keys, rejected
}
