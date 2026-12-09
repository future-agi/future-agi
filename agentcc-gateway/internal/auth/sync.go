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
// {"status": true, "result": [...], "next_cursor": "...", "versioned": true}.
// Fields the gateway does not know are ignored: refusing them would leave an
// older gateway with no synced keys behind a newer control plane. A control
// plane that predates paging ignores the page parameters and sends every key
// with no next_cursor, which reads as a single, last page.
type keySyncPage struct {
	Status     bool              `json:"status"`
	Result     []json.RawMessage `json:"result"`
	NextCursor *string           `json:"next_cursor"`
	// Versioned is true when every row of the page carries its sync_version.
	// It is the only sign of a versioned walk: a control plane that predates
	// versions sends no flag, and the values of the rows never decide it.
	Versioned *bool `json:"versioned"`
}

// versioned reports whether the page says its rows are versioned.
func (p *keySyncPage) versioned() bool {
	return p.Versioned != nil && *p.Versioned
}

// syncedKeyRow is one key as a page carries it: the contract's SyncedKey, and
// sync_version, the control plane's version of the key. A versioned page
// carries it on every row, a whole number of 1 or more; in a page that is not
// versioned it is not read (see rowVersion).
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
// control plane, a page at a time, and loads them into the KeyStore once the
// last page has arrived, as one set (see KeyStore.loadWalk). The walk is
// versioned when every page says so ("versioned": true): each key comes with
// the control plane's version of it, and a row loads only at the version the
// store keeps for the key or above, and never for a key disabled at its
// version or above. A walk whose pages all lack the flag is a legacy walk,
// from a control plane that predates versions, and loads as before versions
// existed; pages that disagree on the flag fail the walk, and nothing loads.
// Either way, a revoke or an update applied while the pages are read is
// never undone by the load, and a key created meanwhile is never dropped (see
// KeyStore.applyWalkLocked). Walks that overlap, as the startup, periodic and
// after-subscribe walks can, load in the order they began: when a walk that
// began after this one has already loaded its set, this walk's set does not
// load, and it returns nil, since that later walk read the control plane
// after this one began. It times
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

	// Recorded before the first page is read. A page can be read before the
	// control plane stores a change that reaches this gateway as a notice
	// while the walk goes on; the load tells by it which keys such a notice
	// reached after this point, and whether a walk that began after this one
	// has loaded first.
	start := ks.beginWalk()

	// Every page is read before any key is loaded: the load drops the synced
	// keys the set leaves out, so loading part of the set would drop the keys
	// on the pages that did not arrive.
	var keys []SyncedKey
	received, setBytes, pages := 0, 0, 0
	versioned := false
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
		if pages == 0 {
			versioned = page.versioned()
		} else if page.versioned() != versioned {
			// Pages from control planes of different releases, as during a
			// rolling deploy. The next walk reads the set again.
			return fmt.Errorf("key sync: the pages from %s disagree on whether the key set is versioned (page %d)",
				endpoint, pages+1)
		}
		pages++

		for _, raw := range page.Result {
			setBytes += len(raw)
		}
		if setBytes > keySyncMaxBytes {
			return fmt.Errorf("key sync: the key set from %s is over %d bytes", endpoint, keySyncMaxBytes)
		}
		keys = appendSyncedKeys(keys, page.Result, received, versioned)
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
	// sync sees it. An empty set changes no key and no record (a versioned
	// one still orders the walks, see applyWalkLocked); the load warns if
	// synced keys are held.
	if received == 0 {
		slog.Debug("key sync: control plane returned empty key set",
			"url", endpoint,
		)
	}

	loaded := ks.loadWalk(keys, start, versioned)
	slog.Info("key sync from control plane completed",
		"keys_received", received,
		"keys_synced", loaded,
		"pages", pages,
		"versioned", versioned,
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
// with it. In a versioned walk each key takes the sync_version its row
// carries, and a row without one, or with one below 1, is malformed; in a
// legacy walk the field is not read. first is the position of the page's
// first key in the whole set.
func appendSyncedKeys(keys []SyncedKey, page []json.RawMessage, first int, versioned bool) []SyncedKey {
	for i, raw := range page {
		if len(raw) > syncedKeyMaxBytes {
			slog.Warn("key sync: leaving out a key over the size limit",
				"index", first+i, "bytes", len(raw), "limit", syncedKeyMaxBytes)
			continue
		}
		var row syncedKeyRow
		if err := json.Unmarshal(raw, &row); err != nil {
			slog.Warn("key sync: leaving out a malformed key", "index", first+i, "error", err)
			continue
		}
		key, err := SyncedKeyFromContract(&row.SyncedKey)
		if err != nil {
			slog.Warn("key sync: leaving out a malformed key", "index", first+i, "error", err)
			continue
		}
		if versioned {
			v, ok := row.rowVersion()
			if !ok {
				slog.Warn("key sync: leaving out a key without a sync_version of 1 or more", "index", first+i)
				continue
			}
			key.Version = v
		}
		keys = append(keys, key)
	}
	return keys
}
