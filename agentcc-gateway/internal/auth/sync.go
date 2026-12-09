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
	"time"

	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
)

// keySyncHTTPClient is a shared, reusable HTTP client for key sync. Its
// timeout is one page's, as keySyncPageTimeout is.
var keySyncHTTPClient = &http.Client{Timeout: 15 * time.Second}

const (
	// keySyncPageSize is how many keys one page asks for. The control plane
	// sends at most this many, none over syncedKeyMaxBytes, so a page of the
	// largest keys (8 MiB) fits in keySyncPageMaxBytes.
	keySyncPageSize = 256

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
	keySyncMaxPages = 4096
	keySyncMaxBytes = 256 << 20
)

// Time limits on one sync, which sets its own instead of taking them from its
// caller. Each page has keySyncPageTimeout, the same as keySyncHTTPClient's,
// so a control plane that predates paging and sends every key in one response
// has as long as before. The whole walk has keySyncTimeout. A periodic walk
// runs in line with the periodic org sync, so a long walk delays the next one.
// Variables so tests can lower them.
var (
	keySyncPageTimeout = 15 * time.Second
	keySyncTimeout     = 2 * time.Minute
)

// keySyncPage is one page of the control plane's key set:
// {"status": true, "result": [...], "next_cursor": "..."}. Fields the gateway
// does not know are ignored: refusing them would leave an older gateway with
// no synced keys behind a newer control plane. A control plane that predates
// paging ignores the page parameters and sends every key with no next_cursor,
// which reads as a single, last page.
type keySyncPage struct {
	Status     bool              `json:"status"`
	Result     []json.RawMessage `json:"result"`
	NextCursor *string           `json:"next_cursor"`
}

// SyncKeysFromControlPlane fetches all active API key hashes from the Django
// control plane, a page at a time, and loads them into the KeyStore once the
// last page has arrived, as one set (see KeyStore.SyncFromHashes). It times
// each page and the whole walk itself (keySyncPageTimeout, keySyncTimeout), so
// ctx is for ending it early, as on shutdown: a short timeout on ctx would be
// spent across every page. A failure on any page leaves the store as it was
// (config.yaml seed keys only, on a fresh start) and is returned for the
// caller to log.
func SyncKeysFromControlPlane(ctx context.Context, baseURL, adminToken string, ks *KeyStore) error {
	if baseURL == "" {
		slog.Info("key sync skipped: no control plane URL configured")
		return nil
	}

	endpoint := baseURL + "/agentcc/api-keys/bulk/"
	walkCtx, endWalk := context.WithTimeout(ctx, keySyncTimeout)
	defer endWalk()

	// Every page is read before any key is loaded: SyncFromHashes replaces
	// the synced keys with the set it is given, so loading part of the set
	// would drop the keys on the pages that did not arrive.
	var keys []SyncedKey
	received, setBytes, pages := 0, 0, 0
	cursor := ""
	for {
		if pages == keySyncMaxPages {
			return fmt.Errorf("key sync: %s sent more than %d pages", endpoint, keySyncMaxPages)
		}
		page, err := fetchKeySyncPage(walkCtx, endpoint, adminToken, cursor)
		if err != nil {
			if ctx.Err() == nil && walkCtx.Err() != nil {
				return fmt.Errorf("key sync: %s did not send its last page within %s (%d pages read): %w",
					endpoint, keySyncTimeout, pages, err)
			}
			return err
		}
		pages++

		for _, raw := range page.Result {
			setBytes += len(raw)
		}
		if setBytes > keySyncMaxBytes {
			return fmt.Errorf("key sync: the key set from %s is over %d bytes", endpoint, keySyncMaxBytes)
		}
		keys = appendSyncedKeys(keys, page.Result, received)
		received += len(page.Result)

		if page.NextCursor == nil || *page.NextCursor == "" {
			break
		}
		if *page.NextCursor == cursor {
			return fmt.Errorf("key sync: the page cursor from %s did not advance", endpoint)
		}
		cursor = *page.NextCursor
	}

	// No keys is normal until the first one is created, and every periodic
	// sync sees it. SyncFromHashes warns if it would drop keys synced earlier.
	if received == 0 {
		slog.Debug("key sync: control plane returned empty key set",
			"url", endpoint,
		)
	}

	loaded := ks.SyncFromHashes(keys)
	slog.Info("key sync from control plane completed",
		"keys_received", received,
		"keys_synced", loaded,
		"pages", pages,
	)
	return nil
}

// fetchKeySyncPage reads the page after cursor ("" for the first page), at
// most keySyncPageMaxBytes of it, within keySyncPageTimeout.
func fetchKeySyncPage(ctx context.Context, endpoint, adminToken, cursor string) (*keySyncPage, error) {
	query := url.Values{}
	query.Set("page_size", strconv.Itoa(keySyncPageSize))
	if cursor != "" {
		query.Set("cursor", cursor)
	}

	// The body is read before this returns, so the page's deadline covers
	// reading it as well as the request.
	pageCtx, endPage := context.WithTimeout(ctx, keySyncPageTimeout)
	defer endPage()

	req, err := http.NewRequestWithContext(pageCtx, http.MethodGet, endpoint+"?"+query.Encode(), nil)
	if err != nil {
		return nil, fmt.Errorf("building key sync request: %w", err)
	}
	if adminToken != "" {
		req.Header.Set("Authorization", "Bearer "+adminToken)
	}

	resp, err := keySyncHTTPClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("key sync unreachable: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 1024))
		return nil, fmt.Errorf("key sync returned status %d from %s: %s", resp.StatusCode, endpoint, body)
	}

	var page keySyncPage
	if err := json.NewDecoder(io.LimitReader(resp.Body, keySyncPageMaxBytes)).Decode(&page); err != nil {
		return nil, fmt.Errorf("parsing key sync response: %w", err)
	}
	if !page.Status {
		return nil, fmt.Errorf("key sync: status=false")
	}
	return &page, nil
}

// appendSyncedKeys appends the keys of one page that the store can load. A key
// over syncedKeyMaxBytes or a malformed one is left out rather than failing
// the sync: it could not authenticate anyway, and every other key would go
// with it. first is the position of the page's first key in the whole set.
func appendSyncedKeys(keys []SyncedKey, page []json.RawMessage, first int) []SyncedKey {
	for i, raw := range page {
		if len(raw) > syncedKeyMaxBytes {
			slog.Warn("key sync: leaving out a key over the size limit",
				"index", first+i, "bytes", len(raw), "limit", syncedKeyMaxBytes)
			continue
		}
		var row gatewayadmin.SyncedKey
		if err := json.Unmarshal(raw, &row); err != nil {
			slog.Warn("key sync: leaving out a malformed key", "index", first+i, "error", err)
			continue
		}
		key, err := SyncedKeyFromContract(&row)
		if err != nil {
			slog.Warn("key sync: leaving out a malformed key", "index", first+i, "error", err)
			continue
		}
		keys = append(keys, key)
	}
	return keys
}
