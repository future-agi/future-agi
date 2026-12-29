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
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// httpClient is reused across calls to keep TCP connections alive.
var httpClient = &http.Client{Timeout: 30 * time.Second}

// SpendSummary mirrors the Django spend-summary endpoint response.
type SpendSummary struct {
	Period      string                     `json:"period"`
	PeriodStart string                     `json:"period_start"`
	Orgs        map[string]OrgSpendSummary `json:"orgs"`

	// Sure is set when Orgs also has the spend of request logs that the control
	// plane may have recorded already: it is the summary without them. Doubt is
	// then the number under which the counters note what these logs added.
	Sure  *SpendSummary `json:"-"`
	Doubt uint64        `json:"-"`
}

// Certain is the part of the summary that counts nothing twice.
func (s *SpendSummary) Certain() *SpendSummary {
	if s.Sure != nil {
		return s.Sure
	}
	return s
}

// CurrentAt checks the actual UTC window, not just its recurrence (e.g. monthly).
func (s *SpendSummary) CurrentAt(now time.Time) bool {
	switch s.Period {
	case "daily", "weekly", "monthly", "total":
		start, err := time.Parse(time.RFC3339, s.PeriodStart)
		return err == nil && start.Equal(budget.PeriodStart(s.Period, now.UTC()))
	default:
		return false
	}
}

// startsAt reports whether s is of the period that began at start.
func (s *SpendSummary) startsAt(start time.Time) bool {
	at, err := time.Parse(time.RFC3339, s.PeriodStart)
	return err == nil && at.Equal(start)
}

// OrgSpendSummary holds aggregated spend for a single org, under the keys the
// gateway's budget levels count by: PerKey by the key's name, PerUser by the
// request's user and the key's owner (each once per request).
type OrgSpendSummary struct {
	TotalSpend float64            `json:"total_spend"`
	PerKey     map[string]float64 `json:"per_key"`
	PerUser    map[string]float64 `json:"per_user"`
	PerModel   map[string]float64 `json:"per_model"`
	// PerTeam and PerTag are by team name and by tag key (<name>:<value>),
	// as the org's team and tag budgets name them. A control plane that
	// predates them sends neither: those levels then start from zero.
	PerTeam map[string]float64 `json:"per_team"`
	PerTag  map[string]float64 `json:"per_tag"`
}

// SpendSyncStatusError is a spend summary the control plane answered with a
// status other than 200. Body is the start of its response body: it is in
// Error() for callers that show it, but a log line that must stay value-free
// names StatusCode only.
type SpendSyncStatusError struct {
	StatusCode int
	Body       string
}

func (e *SpendSyncStatusError) Error() string {
	return fmt.Sprintf("spend sync: status %d: %s", e.StatusCode, e.Body)
}

// SpendSummaryMaxBytes bounds one spend summary response (one page).
const SpendSummaryMaxBytes = 10 << 20

// SpendSummaryPageSize is the page size the gateway asks the control plane
// for (orgs per page).
const SpendSummaryPageSize = 500

// spendSummaryMaxPages bounds a paged read, so a control plane that never
// ends its cursor chain cannot hold the read forever.
const spendSummaryMaxPages = 10000

// SpendSummaryPageTimeout bounds the read of one spend summary page, request
// and body. Each page has its own, so a large install read in pages is not
// held to one 30 s read. A var so tests can shorten it.
var SpendSummaryPageTimeout = 30 * time.Second

// ErrSpendSummaryTooLarge is a spend summary response (one page) over
// SpendSummaryMaxBytes: a control plane that does not page and an install
// too large for one response, or a page too large.
var ErrSpendSummaryTooLarge = errors.New("spend sync: summary larger than the 10 MiB bound of one response")

// ErrSpendOfAnotherPeriod is a spend summary for another day, week or month
// than the current one, as when the period ended during the read.
var ErrSpendOfAnotherPeriod = errors.New("spend sync: the summary is not for the current period")

// SyncSpendFromControlPlane fetches the current-period spend summary
// from the Django backend so the gateway can seed its budget counters.
//
// Paging contract (OME-1159): the gateway asks
// GET /agentcc/spend-summary/?period=<p>&page_size=<n>, then, while the answer's
// result.next_cursor is a non-empty string, the same with &cursor=<it>. A
// paging control plane returns at most n orgs a page, each org on exactly one
// page, and every page with the same period and period_start; the last page
// answers next_cursor "" (or leaves it out). A control plane that does not
// page ignores page_size and cursor and answers the whole summary without
// next_cursor: that is one page, read as before. Each page has its own
// SpendSummaryPageTimeout and SpendSummaryMaxBytes bound; a page over the
// bound is ErrSpendSummaryTooLarge. An answer that breaks the contract (an
// org on two pages, a cursor seen before, a page of another period, too many
// pages) is refused as a bad response: never seeded in part.
//
// Fallback: a control plane without paging that rejects unknown query fields
// (as after a control-plane rollback) answers the first request 400 for
// page_size. On a 400 to the first request of a read (no cursor sent yet),
// and on nothing else, the read asks once more without page_size or cursor:
// the request from before paging, under the same one-response bounds. When
// that answer is read, it is the whole summary (an answer with a next cursor
// is refused), and the gateway asks that control plane unpaged from then on,
// until restart, with one WARN. A 400 to a later page is a bad response.
//
// A SpendReader reads a period that is too long for this in pieces.
func SyncSpendFromControlPlane(ctx context.Context, baseURL, adminToken, period string) (*SpendSummary, error) {
	return spendQuery{baseURL: baseURL, adminToken: adminToken, period: period}.ofAll(ctx)
}

// spendQuery is what a read of the spend summary asks for: a period's spend of
// every org, or with orgID of that one, and with since or until only of the
// requests that started in [since, until). A control plane that predates those
// two refuses them with 400.
type spendQuery struct {
	baseURL, adminToken, period, orgID string
	since, until                       time.Time
}

// ofAPiece reports whether q asks for less than the period.
func (q spendQuery) ofAPiece() bool { return !q.since.IsZero() || !q.until.IsZero() }

func (q spendQuery) read(ctx context.Context) (*SpendSummary, error) {
	if q.orgID != "" {
		return q.ofOne(ctx)
	}
	return q.ofAll(ctx)
}

func (q spendQuery) ofAll(ctx context.Context) (*SpendSummary, error) {
	if q.baseURL == "" {
		return nil, nil
	}
	if _, unpaged := spendSummaryUnpaged.Load(q.baseURL); unpaged {
		summary, err := q.unpaged(ctx)
		if err != nil {
			return nil, err
		}
		slog.Info("spend sync completed", "orgs", len(summary.Orgs), "period", summary.Period)
		return summary, nil
	}

	var summary *SpendSummary
	seen := map[string]bool{}
	cursor := ""
	for pages := 1; ; pages++ {
		page, next, err := q.page(ctx, cursor, true)
		if pages == 1 && refusedQuery(err) && !q.ofAPiece() {
			if page, err = q.unpaged(ctx); err != nil {
				return nil, err
			}
			if _, known := spendSummaryUnpaged.LoadOrStore(q.baseURL, true); !known {
				slog.Warn("spend summary: control plane does not page (400 to page_size); using the unpaged summary until restart")
			}
			next = ""
		}
		if err != nil {
			return nil, err
		}
		if summary == nil {
			summary = page
			if summary.Orgs == nil {
				summary.Orgs = map[string]OrgSpendSummary{}
			}
		} else {
			if page.Period != summary.Period || page.PeriodStart != summary.PeriodStart {
				return nil, fmt.Errorf("spend sync: parsing response: page %d is of another period than the first", pages)
			}
			for orgID, orgSpend := range page.Orgs {
				if _, dup := summary.Orgs[orgID]; dup {
					return nil, fmt.Errorf("spend sync: parsing response: an organization is on more than one page")
				}
				summary.Orgs[orgID] = orgSpend
			}
		}
		if next == "" {
			break
		}
		if seen[next] {
			return nil, fmt.Errorf("spend sync: parsing response: the page cursor repeats")
		}
		if pages >= spendSummaryMaxPages {
			return nil, fmt.Errorf("spend sync: parsing response: more than %d pages", spendSummaryMaxPages)
		}
		seen[next] = true
		cursor = next
	}

	if !q.ofAPiece() {
		slog.Info("spend sync completed", "orgs", len(summary.Orgs), "period", summary.Period)
	}
	return summary, nil
}

// spendSummaryUnpaged holds the control planes (by base URL) that answered
// the paged request 400 and the unpaged one with the summary: until restart,
// they are asked unpaged only.
var spendSummaryUnpaged sync.Map

// ofOne reads the current-period spend of one org: the
// answer names that org, or no org when it has no spend. It is one request
// under one page's bounds. A control plane that predates org_id refuses it
// with 400; the summary of every org is then read instead, within
// orgSpendFallbackTimeout, and a failure of that read is an
// ErrOrgSpendUnsupported.
func (q spendQuery) ofOne(ctx context.Context) (*SpendSummary, error) {
	summary, err := q.unpaged(ctx)
	if !refusedQuery(err) || q.ofAPiece() {
		return summary, err
	}
	ctx, cancel := context.WithTimeout(ctx, orgSpendFallbackTimeout)
	defer cancel()
	if summary, err = SyncSpendFromControlPlane(ctx, q.baseURL, q.adminToken, q.period); err != nil {
		return nil, fmt.Errorf("%w: %w", ErrOrgSpendUnsupported, err)
	}
	return summary, nil
}

// ErrOrgSpendUnsupported is a failed read of one org's spend from a control
// plane that can only be asked for every org. It is too costly to repeat for
// each org.
var ErrOrgSpendUnsupported = errors.New("spend sync: the control plane does not take org_id")

// orgSpendFallbackTimeout bounds the read of every org's spend for one org.
const orgSpendFallbackTimeout = 5 * time.Second

// refusedQuery is a 400 answer: on the first request of a read, a control
// plane that does not take page_size, org_id, or since and until.
func refusedQuery(err error) bool {
	var statusErr *SpendSyncStatusError
	return errors.As(err, &statusErr) && statusErr.StatusCode == http.StatusBadRequest
}

// errPieceIgnored is an answer that does not name the since and until of the
// request: a control plane that predates them and ignored them.
var errPieceIgnored = errors.New("spend sync: the control plane does not take since and until")

// unpaged reads the whole answer in one request without page_size or cursor,
// under one page's bounds. An answer that names a next page is refused: a
// summary read in part is never seeded.
func (q spendQuery) unpaged(ctx context.Context) (*SpendSummary, error) {
	summary, next, err := q.page(ctx, "", false)
	if err != nil {
		return nil, err
	}
	if next != "" {
		return nil, fmt.Errorf("spend sync: parsing response: an unpaged summary names a next page")
	}
	return summary, nil
}

// page reads one page of the spend summary under its own timeout, and returns it
// with the cursor of the next page ("" when last). Unless paged, it asks without
// page_size or cursor.
func (q spendQuery) page(ctx context.Context, cursor string, paged bool) (*SpendSummary, string, error) {
	ctx, cancel := context.WithTimeout(ctx, SpendSummaryPageTimeout)
	defer cancel()

	args := url.Values{}
	args.Set("period", q.period)
	if q.orgID != "" {
		args.Set("org_id", q.orgID)
	}
	if !q.since.IsZero() {
		args.Set("since", q.since.Format(time.RFC3339))
	}
	if !q.until.IsZero() {
		args.Set("until", q.until.Format(time.RFC3339))
	}
	if paged {
		args.Set("page_size", strconv.Itoa(SpendSummaryPageSize))
	}
	if paged && cursor != "" {
		args.Set("cursor", cursor)
	}
	endpoint := q.baseURL + "/agentcc/spend-summary/?" + args.Encode()

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return nil, "", fmt.Errorf("building spend sync request: %w", err)
	}
	if q.adminToken != "" {
		req.Header.Set("Authorization", "Bearer "+q.adminToken)
	}

	resp, err := httpClient.Do(req)
	if err != nil {
		return nil, "", fmt.Errorf("spend sync: control plane unreachable: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 1024))
		return nil, "", &SpendSyncStatusError{StatusCode: resp.StatusCode, Body: models.RedactSecrets(string(body))}
	}

	body, err := io.ReadAll(io.LimitReader(resp.Body, SpendSummaryMaxBytes+1))
	if err != nil {
		return nil, "", fmt.Errorf("spend sync: reading response: %w", err)
	}
	if len(body) > SpendSummaryMaxBytes {
		return nil, "", ErrSpendSummaryTooLarge
	}

	var envelope struct {
		Status bool `json:"status"`
		Result struct {
			SpendSummary
			NextCursor string    `json:"next_cursor"`
			Since      time.Time `json:"since"`
			Until      time.Time `json:"until"`
		} `json:"result"`
	}
	if err := json.Unmarshal(body, &envelope); err != nil {
		return nil, "", fmt.Errorf("spend sync: parsing response: %w", err)
	}
	if !envelope.Status {
		return nil, "", fmt.Errorf("spend sync: response status=false")
	}
	if !envelope.Result.Since.Equal(q.since) || !envelope.Result.Until.Equal(q.until) {
		return nil, "", errPieceIgnored
	}
	return &envelope.Result.SpendSummary, envelope.Result.NextCursor, nil
}

// syncClock is the periodic sync's source of time. Production uses the real
// clock; the key-sync bound test (key_sync_bound_test.go) drives a virtual one,
// so it measures the bound without sleeping 60 s.
type syncClock interface {
	NewTicker(d time.Duration) (ticks <-chan time.Time, stop func())
	After(d time.Duration) <-chan time.Time
	// IterationDone is called when one periodic iteration has finished.
	IterationDone()
}

type realSyncClock struct{}

func (realSyncClock) NewTicker(d time.Duration) (<-chan time.Time, func()) {
	t := time.NewTicker(d)
	return t.C, t.Stop
}
func (realSyncClock) After(d time.Duration) <-chan time.Time { return time.After(d) }
func (realSyncClock) IterationDone()                         {}

// periodicClock is read once when a periodic sync starts.
var periodicClock syncClock = realSyncClock{}

// StartPeriodicSync runs SyncFromControlPlane (and optionally key sync)
// on a timer. It blocks until ctx is cancelled — call it in a goroutine.
func StartPeriodicSync(ctx context.Context, interval time.Duration, baseURL, adminToken string, store *Store, keyStore *auth.KeyStore) {
	runPeriodicSync(ctx, interval, baseURL, adminToken, store, keyStore, nil)
}

// runPeriodicSync is StartPeriodicSync. The org and key syncs each log a
// failure at INFO unless it is the second or later in a row, when it is WARN:
// one missed tick is a backend restart (Standalone stops the API before the
// gateway; a Distributed or Helm rollout), two are an outage. With loaded
// (shared with the startup sync), a half's failures are all INFO until that
// half has loaded, here or in the startup sync; without it, both halves count
// as loaded from the start. A sync cut off by ctx ending (shutdown) did not
// fail and is not logged.
func runPeriodicSync(ctx context.Context, interval time.Duration, baseURL, adminToken string, store *Store, keyStore *auth.KeyStore, loaded *syncLoaded) {
	if interval <= 0 || baseURL == "" {
		return
	}
	if keyStore != nil {
		keyStore.SetDelegationSyncInterval(interval)
	}
	if loaded == nil {
		loaded = &syncLoaded{}
		loaded.orgs.Store(true)
		loaded.keys.Store(true)
	}
	orgs := periodicFailures{kind: syncKindOrgs, loaded: &loaded.orgs}
	keys := periodicFailures{kind: syncKindKeys, loaded: &loaded.keys}

	clock := periodicClock
	ticks, stopTicker := clock.NewTicker(interval)
	defer stopTicker()
	var orgLoads sync.WaitGroup
	defer orgLoads.Wait()

	// Beside the loop, not in it: a load of many orgs can outlast the
	// interval, and the key sync must keep its pace
	// (config.KeySyncContractMaxMS). A round that finds a load still
	// running, its own or the startup sync's, starts no other.
	loadOrgs := func() {
		if !loaded.orgLoad.TryLock() {
			return
		}
		orgLoads.Go(func() {
			defer loaded.orgLoad.Unlock()
			if err := SyncFromControlPlane(ctx, baseURL, adminToken, store); err != nil {
				orgs.failed(ctx, "periodic sync failed", err)
			} else {
				orgs.succeeded()
				slog.Debug("periodic sync completed", "orgs", store.Count())
			}
		})
	}

	slog.Info("periodic control plane sync started", "interval", interval.String())

	for {
		select {
		case <-ctx.Done():
			slog.Info("periodic control plane sync stopped")
			return
		case <-ticks:
			// Membership/revocation must not wait behind org-config latency or
			// inherit an already expired org-fetch deadline.
			if keyStore != nil {
				// A failed fetch is tried again shortly (keySyncRetryDelay),
				// not only at the next tick: a revocation reaches this
				// replica only through this sync, so a tick lost to a
				// timeout would leave a revoked key accepted for another
				// whole interval (config.KeySyncContractMaxMS). Every failed
				// attempt is logged as before.
				for attempt := 0; ; attempt++ {
					err := syncKeysOnce(ctx, baseURL, adminToken, keyStore)
					if err == nil {
						keys.succeeded()
						break
					}
					keys.failed(ctx, "periodic key sync failed", err)
					if attempt >= keySyncRetries || ctx.Err() != nil {
						break
					}
					select {
					case <-clock.After(keySyncRetryDelay(interval)):
					case <-ctx.Done():
					}
					if ctx.Err() != nil {
						break
					}
				}
			}
			loadOrgs()
			clock.IterationDone()
		case <-store.settingsWanted():
			// A call waits for the settings of an organization that is new here.
			if store.takeEarlyLoad(interval) {
				loadOrgs()
			}
		}
	}
}

// keySyncRetries is how many times a failed periodic key fetch is tried again
// within its tick. The wait before it is a twelfth of the interval (5 s at the
// 60 s bound): 60 s + a 15 s fetch timeout + 5 s + the retry's own fetch stays
// inside config.KeySyncContractMaxMS (90 s) for one failed fetch.
const keySyncRetries = 1

func keySyncRetryDelay(interval time.Duration) time.Duration { return interval / 12 }

// syncKeysOnce is one key fetch with its own 15 s timeout.
func syncKeysOnce(ctx context.Context, baseURL, adminToken string, keyStore *auth.KeyStore) error {
	syncCtx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	return auth.SyncKeysFromControlPlane(syncCtx, baseURL, adminToken, keyStore)
}

// syncLoaded records which halves of the control plane sync have loaded. The
// startup and periodic syncs share one, so a half the startup sync loaded
// counts as loaded for the periodic sync too. orgLoad is held while one of them
// loads the org configs.
type syncLoaded struct {
	orgs, keys atomic.Bool
	orgLoad    sync.Mutex
}

// periodicFailures tracks one half of the periodic sync: whether it has
// loaded, and how many times in a row it has failed.
type periodicFailures struct {
	kind   string // syncKindOrgs or syncKindKeys, for the sync metrics
	loaded *atomic.Bool
	inARow int
}

// failed counts a failure and logs it as msg, unless ctx has ended.
func (f *periodicFailures) failed(ctx context.Context, msg string, err error) {
	if ctx.Err() != nil {
		return
	}
	f.inARow++
	recordSyncFailure(f.kind)
	level := slog.LevelInfo
	if f.loaded.Load() && f.inARow >= 2 {
		level = slog.LevelWarn
	}
	slog.Log(ctx, level, msg, "error", err, "failures_in_a_row", f.inARow)
}

func (f *periodicFailures) succeeded() {
	recordSyncSuccess(f.kind)
	f.loaded.Store(true)
	f.inARow = 0
}
