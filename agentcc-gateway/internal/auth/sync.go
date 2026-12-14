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
	"github.com/futureagi/agentcc-gateway/internal/models"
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

// SyncKeysFromControlPlane fetches all active API key hashes from the Django
// control plane and loads them into the KeyStore. A failure leaves the store
// as it was (config.yaml seed keys only, on a fresh start) and is returned for
// the caller to log. Pulls may overlap (the startup and periodic syncs run
// side by side): a response is applied only if no pull that started after it
// has been applied already.
func SyncKeysFromControlPlane(ctx context.Context, baseURL, adminToken string, ks *KeyStore) error {
	if baseURL == "" {
		slog.Info("key sync skipped: no control plane URL configured")
		return nil
	}

	endpoint := baseURL + "/agentcc/api-keys/bulk/"

	// Recorded before the first request is sent and never after: a key added
	// while the pull is out is one the response may not list yet.
	pull := ks.BeginKeySyncPull()

	var (
		allKeys       []SyncedKey
		totalReceived int
		rejected      int
		allComplete   = true
		afterID       string
	)

	for page := 0; ; page++ {
		if page >= maxKeySyncPages {
			return fmt.Errorf("key sync exceeded max page limit (%d)", maxKeySyncPages)
		}

		pageURL := endpoint + "?limit=" + strconv.Itoa(keySyncPageLimit)
		if afterID != "" {
			pageURL += "&after_id=" + url.QueryEscape(afterID)
		}

		req, err := http.NewRequestWithContext(ctx, http.MethodGet, pageURL, nil)
		if err != nil {
			return fmt.Errorf("building key sync request: %w", err)
		}
		if adminToken != "" {
			req.Header.Set("Authorization", "Bearer "+adminToken)
		}

		resp, err := keySyncHTTPClient.Do(req)
		if err != nil {
			return fmt.Errorf("key sync unreachable: %w", err)
		}

		if resp.StatusCode != http.StatusOK {
			body, _ := io.ReadAll(io.LimitReader(resp.Body, 1024))
			resp.Body.Close()
			return fmt.Errorf("key sync returned status %d from %s: %s", resp.StatusCode, models.RedactCredentials(endpoint), models.RedactSecrets(string(body)))
		}

		// Django response format: {"status": true, "result": [...], "complete": true, "next_after_id": "..."}.
		// complete says every row in the slice had a stored hash; a control
		// plane that predates it omits it. Older control planes ignore limit
		// and omit next_after_id, completing in one request.
		var envelope struct {
			Status      bool                       `json:"status"`
			Result      *[]*gatewayadmin.SyncedKey `json:"result"`
			Complete    *bool                      `json:"complete"`
			NextAfterID *string                    `json:"next_after_id"`
		}
		decodeErr := json.NewDecoder(io.LimitReader(resp.Body, 10<<20)).Decode(&envelope)
		resp.Body.Close()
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
		result := *envelope.Result
		totalReceived += len(result)

		// A malformed key is left out rather than failing the sync: it could not
		// authenticate anyway, and every other key would go with it.
		for i, k := range result {
			key, err := SyncedKeyFromContract(k)
			if err != nil {
				slog.Warn("key sync: leaving out a malformed key", "index", i, "error", err)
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

	loaded, ok := ks.ApplyPulledKeys(pull, allKeys)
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
