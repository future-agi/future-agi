package tenant

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"strconv"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	// orgSyncPageLimit is the most orgs in one page. The control plane builds
	// an org's config in about 12 ms, so a page takes about 1.2 s: far inside
	// orgSyncPageTimeout, also on a control plane several times slower. The
	// control plane ends a page earlier when its configs are large.
	orgSyncPageLimit = 100
	// maxOrgSyncPages caps total pages fetched in one load so a misbehaving
	// cursor cannot loop indefinitely.
	maxOrgSyncPages = 500
	// orgSyncPageMaxBytes is the most bytes read of one page. The control
	// plane keeps its answers under it (futureagi agentcc/services/config_push.py
	// GATEWAY_BULK_READ_LIMIT).
	orgSyncPageMaxBytes = 10 << 20
	// orgSyncPageTimeout bounds one page. A control plane without pages sends
	// every org in one answer, which must fit in it too.
	orgSyncPageTimeout = 15 * time.Second
	// orgSyncPageRetries is how many times a page that failed in passing
	// (passingError) is asked for again before the load fails.
	orgSyncPageRetries = 3
	// usageStateHeader carries the mark that the control plane keeps in the
	// Redis it writes usage pauses to (futureagi agentcc/services/usage_state.py).
	// An older one, or one that counts no usage, does not send it.
	usageStateHeader = "X-Agentcc-Usage-State-Mark"
	// orgConfigsPath is the bulk endpoint, on the control plane's base URL.
	orgConfigsPath = "/agentcc/org-configs/bulk/"
)

// Variables so tests can shorten them.
var (
	// orgSyncLoadTimeout bounds one load, all of its pages: about 25,000 orgs
	// at 12 ms each.
	orgSyncLoadTimeout = 5 * time.Minute
	// orgSyncWarnBytes is the size of one load above which it logs a warning.
	// While a load is applied the gateway holds the new configs next to the
	// stored ones, so at 100 MB (1,000 orgs of 100 KB) configs alone take
	// hundreds of MB of its memory, and the control plane sends as much to
	// every replica at every sync.
	orgSyncWarnBytes = 100 << 20
	// orgSyncPageRetryWait is the wait before a failed page is asked for
	// again. It doubles each time: 7 s for all of orgSyncPageRetries.
	orgSyncPageRetryWait = time.Second
)

// syncHTTPClient is a shared, reusable HTTP client for control plane sync.
// This avoids creating a new client (and new TCP connections) on every sync tick.
var syncHTTPClient = &http.Client{Timeout: orgSyncPageTimeout}

// orgConfigPage is one answer of the bulk endpoint:
//
//	{"status": true, "result": {"org_id": {...}, ...},
//	 "unbuilt_org_ids": ["org_id", ...], "next_after_id": "org_id"}
//
// unbuilt_org_ids names orgs whose config the control plane could not build.
// next_after_id is sent only while more orgs remain. Older control planes
// ignore limit and never send it: their one answer holds every org.
type orgConfigPage struct {
	Status        bool                       `json:"status"`
	Result        map[string]json.RawMessage `json:"result"`
	UnbuiltOrgIDs []string                   `json:"unbuilt_org_ids"`
	NextAfterID   string                     `json:"next_after_id"`

	usageState string // usageStateHeader
}

// passingError is a failure of one page that may be gone at the next try: no
// answer, a timeout, a 5xx or a 429. A refusal (another 4xx) and an answer the
// gateway cannot use come back the same.
type passingError struct{ error }

func (e passingError) Unwrap() error { return e.error }

var (
	// errBadQuestion is a 400: the control plane does not take the query.
	errBadQuestion = errors.New("the control plane refused the query")
	// errPageTooLarge is an answer of more than orgSyncPageMaxBytes.
	errPageTooLarge = errors.New("sync response is larger")
)

// fetchOrgConfigPage fetches the page of up to limit orgs after afterID (the
// first page when empty) and returns it with its size in bytes.
func fetchOrgConfigPage(ctx context.Context, endpoint, adminToken, afterID string, limit int) (*orgConfigPage, int, error) {
	pageURL := endpoint + "?limit=" + strconv.Itoa(limit)
	if afterID != "" {
		pageURL += "&after_id=" + url.QueryEscape(afterID)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, pageURL, nil)
	if err != nil {
		return nil, 0, fmt.Errorf("building sync request: %w", err)
	}
	if adminToken != "" {
		req.Header.Set("Authorization", "Bearer "+adminToken)
	}

	resp, err := syncHTTPClient.Do(req)
	if err != nil {
		return nil, 0, passingError{fmt.Errorf("control plane unreachable: %w", err)}
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 1024))
		err := fmt.Errorf("control plane returned status %d from %s: %s", resp.StatusCode, models.RedactCredentials(endpoint), models.RedactSecrets(string(body)))
		if resp.StatusCode >= http.StatusInternalServerError || resp.StatusCode == http.StatusTooManyRequests {
			err = passingError{err}
		} else if resp.StatusCode == http.StatusBadRequest {
			err = fmt.Errorf("%w: %w", errBadQuestion, err)
		}
		return nil, 0, err
	}

	body, err := io.ReadAll(io.LimitReader(resp.Body, orgSyncPageMaxBytes+1))
	if err != nil {
		return nil, 0, passingError{fmt.Errorf("reading sync response: %w", err)}
	}
	if len(body) > orgSyncPageMaxBytes {
		return nil, 0, fmt.Errorf("%w than %d bytes", errPageTooLarge, orgSyncPageMaxBytes)
	}
	var page orgConfigPage
	if err := json.Unmarshal(body, &page); err != nil {
		return nil, 0, fmt.Errorf("parsing sync response: %w", err)
	}
	if !page.Status {
		return nil, 0, fmt.Errorf("control plane sync: status=false")
	}
	// A null or missing result is not a set of orgs. Read as an empty one it
	// would drop every org.
	if page.Result == nil {
		return nil, 0, fmt.Errorf("sync response has no result")
	}
	page.usageState = resp.Header.Get(usageStateHeader)
	return &page, len(body), nil
}

// fetchOrgConfigPageRetrying is fetchOrgConfigPage for page number n of a load.
// It asks again for a page that failed in passing, so that the pages before it
// are not loaded once more. A failed first page has none before it, and is left to the
// caller's own schedule.
func fetchOrgConfigPageRetrying(ctx context.Context, endpoint, adminToken, afterID string, n int) (*orgConfigPage, int, error) {
	for retry := 0; ; retry++ {
		page, size, err := fetchOrgConfigPage(ctx, endpoint, adminToken, afterID, orgSyncPageLimit)
		var passing passingError
		if !errors.As(err, &passing) || n == 1 || retry == orgSyncPageRetries || ctx.Err() != nil {
			return page, size, err
		}
		wait := jittered(orgSyncPageRetryWait << retry)
		slog.Info("control plane sync: an org config page failed, asking for it again",
			"page", n, "retry_in", wait.Round(time.Millisecond).String(), "error", err)
		timer := time.NewTimer(wait)
		select {
		case <-ctx.Done():
			timer.Stop()
			return nil, 0, err
		case <-timer.C:
		}
	}
}

// SyncFromControlPlane fetches all org configs from the Django control plane
// bulk endpoint, page by page, and loads them into the tenant store in one
// step once every page is there. A failure leaves the store as it was and is
// returned for the caller to log: during startup the control plane is often
// not up yet, which is not worth a warning.
//
// Loads of one store run one at a time (the startup and periodic syncs run
// side by side). A load that began earlier but ended later would put back
// configs older than what the other applied, and its push guard would be gone
// (MergeFetched forgets the pushes a load covers).
func SyncFromControlPlane(ctx context.Context, baseURL, adminToken string, store *Store) error {
	if baseURL == "" {
		slog.Info("control plane sync skipped: no URL configured")
		return nil
	}

	store.syncMu.Lock()
	defer store.syncMu.Unlock()
	ctx, cancel := context.WithTimeout(ctx, orgSyncLoadTimeout)
	defer cancel()

	endpoint := baseURL + orgConfigsPath
	start := time.Now()
	// Pushes numbered after this may not be in a page (MergeFetched), so it is
	// taken before the first one is asked for.
	fetchedAt := store.Generation()

	// allOrgIDs is every org ID of every page, including those that fail to
	// parse here and those the control plane could not build. MergeFetched
	// keeps the stored entry of every org in this set that has no parsed config.
	var (
		allOrgIDs   = map[string]struct{}{}
		configs     = map[string]*OrgConfig{}
		unbuilt     []string
		parseErrors int
		totalBytes  int
		pages       int
		afterID     string
		usageState  string
	)
	for {
		if pages >= maxOrgSyncPages {
			return fmt.Errorf("control plane sync: org configs did not end after %d pages", maxOrgSyncPages)
		}
		page, size, err := fetchOrgConfigPageRetrying(ctx, endpoint, adminToken, afterID, pages+1)
		if err != nil {
			return fmt.Errorf("org config page %d: %w", pages+1, err)
		}
		pages++
		totalBytes += size
		if pages == 1 {
			usageState = page.usageState
		}
		// The load fails as a whole. Applied without the pages after this one,
		// it would drop their orgs.
		if totalBytes > store.syncMaxBytes {
			slog.Error("control plane sync: the org configs are too large to load, keeping the ones this gateway has",
				"bytes_read", totalBytes, "max_bytes", store.syncMaxBytes, "pages_read", pages,
				"setting", "control_plane.org_sync_max_bytes", "env", "AGENTCC_ORG_SYNC_MAX_BYTES")
			return fmt.Errorf("control plane sync: the org configs are larger than %d bytes together (control_plane.org_sync_max_bytes)", store.syncMaxBytes)
		}

		for _, orgID := range page.UnbuiltOrgIDs {
			allOrgIDs[orgID] = struct{}{}
		}
		unbuilt = append(unbuilt, page.UnbuiltOrgIDs...)
		for orgID, raw := range page.Result {
			allOrgIDs[orgID] = struct{}{}
			var cfg OrgConfig
			if err := json.Unmarshal(raw, &cfg); err != nil {
				slog.Warn("control plane sync: failed to parse org config, keeping existing entry",
					"org_id", orgID,
					"error", err,
				)
				parseErrors++
				continue
			}
			configs[orgID] = &cfg
		}

		if page.NextAfterID == "" {
			break
		}
		// Pages are in org id order, so a cursor that does not grow would read
		// the same orgs again.
		if page.NextAfterID <= afterID {
			return fmt.Errorf("org config page %d: the cursor did not move forward", pages)
		}
		afterID = page.NextAfterID
	}

	if err := store.MergeFetched(configs, allOrgIDs, fetchedAt); err != nil {
		return err
	}
	store.SuspendUnbuilt(unbuilt, configs, fetchedAt)
	unread := map[string]struct{}{}
	for orgID := range allOrgIDs {
		if configs[orgID] == nil {
			unread[orgID] = struct{}{}
		}
	}
	store.settingsLoaded(start, unread)
	store.orgConfigsLoaded.Store(true)
	if store.onUsageState != nil {
		store.onUsageState(ctx, usageState)
	}
	if parseErrors == 0 && len(unbuilt) == 0 {
		store.initialSyncComplete.Store(true)
	}
	if len(unbuilt) > 0 {
		slog.Warn("control plane sync: control plane could not build some org configs, keeping existing entries",
			"org_ids", unbuilt,
		)
	}
	// Once when the size is passed, not at every sync after that.
	oversize := totalBytes > orgSyncWarnBytes
	if oversize && !store.syncOversize {
		slog.Warn("control plane sync: the org configs are very large, check the gateway's memory",
			"bytes", totalBytes, "warn_above_bytes", orgSyncWarnBytes, "orgs", len(allOrgIDs))
	}
	store.syncOversize = oversize
	slog.Info("control plane sync completed",
		"orgs_loaded", len(configs),
		"parse_errors", parseErrors,
		"unbuilt", len(unbuilt),
		"pages", pages,
		"bytes", totalBytes,
		"took", time.Since(start).Round(time.Millisecond).String(),
	)
	return nil
}
