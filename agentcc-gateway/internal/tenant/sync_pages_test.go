package tenant

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"maps"
	"net/http"
	"net/http/httptest"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

// The control plane answers the bulk org config endpoint in pages: at most
// limit orgs after after_id, in org id order, fewer when their configs are
// large, with next_after_id while more remain. A load applies every page at
// once or none of them.

// pagedControlPlane serves configs (org id to config JSON) in pages of
// perPage orgs. Set its fields before the first request.
type pagedControlPlane struct {
	*httptest.Server
	configs map[string]string
	unbuilt []string // orgs named in unbuilt_org_ids of their page
	perPage int
	// before runs before page n (from 1) is answered, each time it is asked
	// for. It may answer itself and return true.
	before   func(n int, w http.ResponseWriter, r *http.Request) bool
	requests atomic.Int32
}

func newPagedControlPlane(t *testing.T, perPage int, configs map[string]string) *pagedControlPlane {
	t.Helper()
	cp := &pagedControlPlane{configs: configs, perPage: perPage}
	cp.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		cp.requests.Add(1)
		q := r.URL.Query()
		limit, err := strconv.Atoi(q.Get("limit"))
		if err != nil || limit < 1 || limit > 500 {
			http.Error(w, "limit must be 1 to 500", http.StatusBadRequest)
			return
		}
		ids := slices.Sorted(maps.Keys(cp.configs))
		ids = slices.Concat(ids, cp.unbuilt)
		slices.Sort(ids)
		from, _ := slices.BinarySearch(ids, q.Get("after_id"))
		if from < len(ids) && ids[from] == q.Get("after_id") {
			from++
		}
		perPage := min(limit, cp.perPage)
		if cp.before != nil && cp.before(from/perPage+1, w, r) {
			return
		}
		page := ids[from:min(from+perPage, len(ids))]
		result, unbuilt := map[string]json.RawMessage{}, []string{}
		for _, id := range page {
			if slices.Contains(cp.unbuilt, id) {
				unbuilt = append(unbuilt, id)
			} else {
				result[id] = json.RawMessage(cp.configs[id])
			}
		}
		body := map[string]any{"status": true, "result": result, "unbuilt_org_ids": unbuilt}
		if from+len(page) < len(ids) {
			body["next_after_id"] = page[len(page)-1]
		}
		json.NewEncoder(w).Encode(body)
	}))
	t.Cleanup(cp.Close)
	return cp
}

func versionJSON(v int) string { return fmt.Sprintf(`{"meta":{"version":%d}}`, v) }

// orgsAt is n orgs, org-001 and on, at version v.
func orgsAt(n, v int) map[string]string {
	configs := make(map[string]string, n)
	for i := 1; i <= n; i++ {
		configs[fmt.Sprintf("org-%03d", i)] = versionJSON(v)
	}
	return configs
}

// storedVersions is the config version of each org in the store.
func storedVersions(s *Store) map[string]int {
	got := map[string]int{}
	for id, cfg := range s.GetAll() {
		got[id] = cfg.Meta.Version
	}
	return got
}

func requireVersions(t *testing.T, s *Store, want map[string]int) {
	t.Helper()
	if got := storedVersions(s); !maps.Equal(got, want) {
		t.Fatalf("stored versions = %v, want %v", got, want)
	}
}

// shortenPageRetry makes the wait before a failed page is asked for again
// test-sized.
func shortenPageRetry(t *testing.T) {
	t.Helper()
	saved := orgSyncPageRetryWait
	orgSyncPageRetryWait = time.Millisecond
	t.Cleanup(func() { orgSyncPageRetryWait = saved })
}

func loadPages(cp *pagedControlPlane, s *Store) error {
	return SyncFromControlPlane(context.Background(), cp.URL, "token", s)
}

func TestOrgSync_LoadsEveryPage(t *testing.T) {
	cp := newPagedControlPlane(t, 1000, orgsAt(250, 2))
	var queries []string
	cp.before = func(_ int, _ http.ResponseWriter, r *http.Request) bool {
		if got := r.Header.Get("Authorization"); got != "Bearer token" {
			t.Errorf("Authorization = %q on %s", got, r.URL.RawQuery)
		}
		queries = append(queries, r.URL.RawQuery)
		return false
	}
	s := NewStore()
	if err := loadPages(cp, s); err != nil {
		t.Fatal(err)
	}
	if want := []string{"limit=100", "limit=100&after_id=org-100", "limit=100&after_id=org-200"}; !slices.Equal(queries, want) {
		t.Errorf("requests = %q, want %q", queries, want)
	}
	if s.Count() != 250 || !s.InitialSyncComplete() || !s.OrgConfigsLoaded() {
		t.Errorf("orgs=%d complete=%v loaded=%v, want 250 true true", s.Count(), s.InitialSyncComplete(), s.OrgConfigsLoaded())
	}
}

// Whatever stays wrong with page 3 of 5, the load fails and the store does not
// change: the orgs of pages 1 and 2 are not half-applied, an org the pages
// leave out is not dropped. The next load applies all of it.
func TestOrgSync_AFailedPageLeavesTheStoreAsItWas(t *testing.T) {
	shortenPageRetry(t)
	answer := func(body string) func(http.ResponseWriter) {
		return func(w http.ResponseWriter) { fmt.Fprint(w, body) }
	}
	for _, tc := range []struct {
		name    string
		page3   func(http.ResponseWriter)
		wantErr string
	}{
		{"an error", func(w http.ResponseWriter) { w.WriteHeader(http.StatusServiceUnavailable) }, "status 503"},
		{"status false", answer(`{"status":false,"result":{}}`), "status=false"},
		{"no result", answer(`{"status":true}`), "no result"},
		{"a null result", answer(`{"status":true,"result":null}`), "no result"},
		{"a cut answer", answer(`{"status":true,"result":{"org-005":{`), "parsing"},
		{"a cursor that stays", answer(`{"status":true,"result":{},"next_after_id":"org-004"}`), "cursor did not move forward"},
		{"a cursor that goes back", answer(`{"status":true,"result":{},"next_after_id":"org-002"}`), "cursor did not move forward"},
		{"over the read limit", answer(`{"status":true,"result":{},"pad":"` + strings.Repeat("x", 10<<20) + `"}`), "larger than 10485760 bytes"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cp := newPagedControlPlane(t, 2, orgsAt(10, 2))
			fail := true
			cp.before = func(n int, w http.ResponseWriter, _ *http.Request) bool {
				if fail && n == 3 {
					tc.page3(w)
					return true
				}
				if n > 5 {
					t.Errorf("page %d of 5 was asked for", n)
				}
				return false
			}
			s := NewStore()
			before := map[string]int{"org-001": 1, "org-009": 1, "org-gone": 1}
			for id, v := range before {
				requireMutation(t, s.Set(id, versioned(v)))
			}

			err := loadPages(cp, s)
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) || !strings.Contains(err.Error(), "page 3") {
				t.Fatalf("err = %v, want page 3 and %q named", err, tc.wantErr)
			}
			requireVersions(t, s, before)
			if s.OrgConfigsLoaded() || s.InitialSyncComplete() {
				t.Fatal("a failed load counts as loaded")
			}

			fail = false
			if err := loadPages(cp, s); err != nil {
				t.Fatal(err)
			}
			want := map[string]int{}
			for id := range orgsAt(10, 2) {
				want[id] = 2
			}
			requireVersions(t, s, want)
			if !s.OrgConfigsLoaded() {
				t.Fatal("a load that succeeded does not count as loaded")
			}
		})
	}
}

// A page that fails is asked for again, not the pages before it, and the load
// then applies every org.
func TestOrgSync_AsksAgainForAFailedPageOnly(t *testing.T) {
	shortenPageRetry(t)
	cp := newPagedControlPlane(t, 2, orgsAt(10, 2))
	asked := map[int]int{}
	cp.before = func(n int, w http.ResponseWriter, _ *http.Request) bool {
		asked[n]++
		if n == 3 && asked[n] <= orgSyncPageRetries {
			w.WriteHeader(http.StatusServiceUnavailable)
			return true
		}
		return false
	}
	s := NewStore()
	requireMutation(t, s.Set("org-gone", versioned(1)))
	if err := loadPages(cp, s); err != nil {
		t.Fatal(err)
	}
	if want := map[int]int{1: 1, 2: 1, 3: 1 + orgSyncPageRetries, 4: 1, 5: 1}; !maps.Equal(asked, want) {
		t.Errorf("requests for each page = %v, want %v", asked, want)
	}
	want := map[string]int{}
	for id := range orgsAt(10, 2) {
		want[id] = 2
	}
	requireVersions(t, s, want)
}

// Only a failure that may be gone at the next try is worth one.
func TestOrgSync_AsksAgainOnlyForWhatCanPass(t *testing.T) {
	shortenPageRetry(t)
	saved := syncHTTPClient
	// On a connection used before, net/http itself asks again when no answer comes.
	syncHTTPClient = &http.Client{Timeout: time.Second, Transport: &http.Transport{DisableKeepAlives: true}}
	t.Cleanup(func() { syncHTTPClient = saved })
	status := func(code int) func(http.ResponseWriter, *http.Request) {
		return func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(code) }
	}
	answer := func(body string) func(http.ResponseWriter, *http.Request) {
		return func(w http.ResponseWriter, _ *http.Request) { fmt.Fprint(w, body) }
	}
	for _, tc := range []struct {
		name   string
		page2  func(http.ResponseWriter, *http.Request)
		passes bool
	}{
		{"no answer", func(http.ResponseWriter, *http.Request) { panic(http.ErrAbortHandler) }, true},
		{"a cut connection", func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Length", "100")
			fmt.Fprint(w, `{"status":true`)
		}, true},
		{"a timeout", func(_ http.ResponseWriter, r *http.Request) { <-r.Context().Done() }, true},
		{"500", status(500), true},
		{"503", status(503), true},
		{"429", status(429), true},
		{"400", status(400), false},
		{"401", status(401), false},
		{"403", status(403), false},
		{"not JSON", answer(`<html>`), false},
		{"status false", answer(`{"status":false,"result":{}}`), false},
		{"no result", answer(`{"status":true}`), false},
		{"over the page limit", answer(strings.Repeat(" ", orgSyncPageMaxBytes+1)), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cp := newPagedControlPlane(t, 2, orgsAt(4, 2))
			var asked atomic.Int32
			cp.before = func(n int, w http.ResponseWriter, r *http.Request) bool {
				if n != 2 || asked.Add(1) > 1 {
					return false
				}
				tc.page2(w, r)
				return true
			}
			err := loadPages(cp, NewStore())
			if want := map[bool]int32{true: 2, false: 1}[tc.passes]; (err == nil) != tc.passes || asked.Load() != want {
				t.Errorf("page 2 was asked for %d times (err = %v), want %d", asked.Load(), err, want)
			}
		})
	}
}

// A failed first page has no page before it to keep: the caller's own schedule
// tries the load again.
func TestOrgSync_AFailedFirstPageIsLeftToTheCaller(t *testing.T) {
	shortenPageRetry(t)
	cp := newPagedControlPlane(t, 2, orgsAt(4, 2))
	cp.before = func(_ int, w http.ResponseWriter, _ *http.Request) bool {
		w.WriteHeader(http.StatusServiceUnavailable)
		return true
	}
	if err := loadPages(cp, NewStore()); err == nil || !strings.Contains(err.Error(), "page 1") {
		t.Fatalf("err = %v, want page 1 to fail", err)
	}
	if n := cp.requests.Load(); n != 1 {
		t.Errorf("asked %d times, want once", n)
	}
}

// What is pushed while a failed page waits for its next try stays: the pages
// read before it may predate the push.
func TestOrgSync_KeepsWhatWasPushedWhileAPageIsTriedAgain(t *testing.T) {
	shortenPageRetry(t)
	cp := newPagedControlPlane(t, 2, orgsAt(6, 2))
	s := NewStore()
	failed := false
	cp.before = func(n int, w http.ResponseWriter, _ *http.Request) bool {
		if n != 2 || failed {
			return false
		}
		failed = true
		requireMutation(t, s.Set("org-001", versioned(3)))    // its page was read
		requireMutation(t, s.Set("org-000new", versioned(1))) // on no page
		requireMutation(t, s.Delete("org-002"))
		w.WriteHeader(http.StatusServiceUnavailable)
		return true
	}
	if err := loadPages(cp, s); err != nil {
		t.Fatal(err)
	}
	requireVersions(t, s, map[string]int{"org-000new": 1, "org-001": 3, "org-003": 2, "org-004": 2, "org-005": 2, "org-006": 2})
}

// Shutdown ends the wait before a page's next try.
func TestOrgSync_ShutdownEndsTheWaitForAFailedPage(t *testing.T) {
	saved := orgSyncPageRetryWait
	orgSyncPageRetryWait = time.Hour
	t.Cleanup(func() { orgSyncPageRetryWait = saved })
	cp := newPagedControlPlane(t, 2, orgsAt(4, 2))
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	failed := make(chan struct{})
	cp.before = func(n int, w http.ResponseWriter, _ *http.Request) bool {
		if n != 2 {
			return false
		}
		w.WriteHeader(http.StatusServiceUnavailable)
		close(failed)
		return true
	}
	s := NewStore()
	done := make(chan error, 1)
	go func() { done <- SyncFromControlPlane(ctx, cp.URL, "", s) }()
	<-failed
	cancel()
	select {
	case err := <-done:
		if err == nil || s.Count() != 0 {
			t.Fatalf("err = %v with %d orgs stored, want a failed load", err, s.Count())
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the load still waits after its context ended")
	}
}

// Pages that are each in size do not add up to an endless load. One over the
// limit fails with an error in the log and leaves every stored org as it was:
// also those on the pages it did not read.
func TestOrgSync_ALoadOverTheTotalSizeDropsNoOrg(t *testing.T) {
	logs := recordLogs(t)
	if limit := config.DefaultOrgSyncMaxBytes; limit <= orgSyncWarnBytes || limit/orgSyncPageMaxBytes >= maxOrgSyncPages {
		t.Errorf("the default limit of %d bytes is not between the warning and %d full pages", limit, maxOrgSyncPages)
	}
	cp := newPagedControlPlane(t, 1, orgsAt(10, 2))
	s := NewStore()
	before := map[string]int{"org-001": 1, "org-009": 1, "org-gone": 1}
	for id, v := range before {
		requireMutation(t, s.Set(id, versioned(v)))
	}

	s.SetOrgSyncMaxBytes(300) // about three of the ten pages
	const tooLarge = "control plane sync: the org configs are too large to load, keeping the ones this gateway has"
	if err := loadPages(cp, s); err == nil || !strings.Contains(err.Error(), "larger than 300 bytes together") {
		t.Fatalf("err = %v, want the total size named", err)
	}
	if n := cp.requests.Load(); n < 2 || n > 5 {
		t.Errorf("asked for %d pages, want the load to stop at the limit", n)
	}
	requireVersions(t, s, before)
	if s.OrgConfigsLoaded() {
		t.Error("a load over the limit counts as loaded")
	}
	if n := logs.count(slog.LevelError, tooLarge); n != 1 {
		t.Errorf("logged %d errors, want 1", n)
	}
	if got := logs.attrs(slog.LevelError, tooLarge, "setting"); !slices.Equal(got, []string{"control_plane.org_sync_max_bytes"}) {
		t.Errorf("the error names the setting %q", got)
	}

	s.SetOrgSyncMaxBytes(3000) // a raised limit lets the same load through
	if err := loadPages(cp, s); err != nil {
		t.Fatal(err)
	}
	if s.Count() != 10 || s.Get("org-gone") != nil {
		t.Errorf("%d orgs after a load within the limit, want 10", s.Count())
	}
}

// Pushes that arrive between two pages stay, whichever page their org is on:
// the pages may predate them.
func TestOrgSync_KeepsWhatWasPushedBetweenPages(t *testing.T) {
	cp := newPagedControlPlane(t, 2, orgsAt(6, 2))
	s := NewStore()
	cp.before = func(n int, _ http.ResponseWriter, _ *http.Request) bool {
		if n == 2 {
			requireMutation(t, s.Set("org-001", versioned(3)))    // its page was read
			requireMutation(t, s.Set("org-005", versioned(3)))    // its page is still to come
			requireMutation(t, s.Set("org-000new", versioned(1))) // on no page
			requireMutation(t, s.Delete("org-002"))
			requireMutation(t, s.Delete("org-006"))
		}
		return false
	}
	if err := loadPages(cp, s); err != nil {
		t.Fatal(err)
	}
	requireVersions(t, s, map[string]int{"org-000new": 1, "org-001": 3, "org-003": 2, "org-004": 2, "org-005": 3})
}

// A bulk push during a load replaces every org, so the load changes nothing.
// The gateway then has every org's config: it counts as loaded.
func TestOrgSync_ABulkPushBetweenPagesWins(t *testing.T) {
	cp := newPagedControlPlane(t, 2, orgsAt(4, 2))
	s := NewStore()
	cp.before = func(n int, _ http.ResponseWriter, _ *http.Request) bool {
		if n == 2 {
			requireMutation(t, s.LoadBulk(map[string]*OrgConfig{"org-001": versioned(5)}))
		}
		return false
	}
	if err := loadPages(cp, s); err != nil {
		t.Fatal(err)
	}
	requireVersions(t, s, map[string]int{"org-001": 5})
	if !s.OrgConfigsLoaded() {
		t.Fatal("the store holds a full set and does not count as loaded")
	}
}

// A control plane that predates pages ignores limit and after_id and answers
// with every org and no next_after_id: that is the one and last page.
func TestOrgSync_AControlPlaneWithoutPagesIsOneCall(t *testing.T) {
	var requests atomic.Int32
	cp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		requests.Add(1)
		result := map[string]json.RawMessage{}
		for id, body := range orgsAt(300, 2) {
			result[id] = json.RawMessage(body)
		}
		json.NewEncoder(w).Encode(map[string]any{"status": true, "result": result, "unbuilt_org_ids": []string{}})
	}))
	defer cp.Close()
	s := NewStore()
	requireMutation(t, s.Set("org-gone", versioned(1)))
	if err := SyncFromControlPlane(context.Background(), cp.URL, "", s); err != nil {
		t.Fatal(err)
	}
	if n := requests.Load(); n != 1 {
		t.Errorf("asked %d times, want once", n)
	}
	if s.Count() != 300 || s.Get("org-gone") != nil || !s.InitialSyncComplete() {
		t.Errorf("orgs=%d gone=%v complete=%v", s.Count(), s.Get("org-gone"), s.InitialSyncComplete())
	}
}

// A page ends before its limit when its configs are large, and its last org,
// the cursor, may be one that could not be built. Unbuilt orgs keep their
// settings without their providers, orgs on no page are dropped, and the load
// counts as applied but not as complete.
func TestOrgSync_UnbuiltAndAbsentOrgsAcrossPages(t *testing.T) {
	configs := orgsAt(6, 2)
	for _, id := range []string{"org-002", "org-004"} {
		delete(configs, id)
	}
	configs["org-005"] = `false` // does not parse here
	cp := newPagedControlPlane(t, 2, configs)
	cp.unbuilt = []string{"org-002", "org-004"} // the last orgs of pages 1 and 2
	s := NewStore()
	for _, id := range []string{"org-002", "org-005", "org-gone"} {
		cfg := versioned(1)
		cfg.Providers = map[string]*ProviderConfig{"openai": {APIKey: "k"}}
		requireMutation(t, s.Set(id, cfg))
	}

	if err := loadPages(cp, s); err != nil {
		t.Fatal(err)
	}
	if n := cp.requests.Load(); n != 3 {
		t.Errorf("asked for %d pages, want 3", n)
	}
	requireVersions(t, s, map[string]int{"org-001": 2, "org-002": 1, "org-003": 2, "org-005": 1, "org-006": 2})
	if got := s.Get("org-002").Providers; got != nil {
		t.Errorf("an unbuilt org kept its providers: %v", got)
	}
	if s.Get("org-005").Providers["openai"] == nil {
		t.Error("an org that did not parse lost its last good config")
	}
	if !s.OrgConfigsLoaded() || s.InitialSyncComplete() {
		t.Errorf("loaded=%v complete=%v, want true false", s.OrgConfigsLoaded(), s.InitialSyncComplete())
	}
}

// A cursor that always moves but never ends stops at the page cap.
func TestOrgSync_StopsAtThePageCap(t *testing.T) {
	var requests atomic.Int32
	cp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		n := requests.Add(1)
		if n > 2*maxOrgSyncPages {
			fmt.Fprint(w, `{"status":true,"result":{}}`)
			return
		}
		fmt.Fprintf(w, `{"status":true,"result":{"org-%06d":{}},"next_after_id":"org-%06d"}`, n, n)
	}))
	defer cp.Close()
	s := NewStore()
	err := SyncFromControlPlane(context.Background(), cp.URL, "", s)
	if err == nil || !strings.Contains(err.Error(), "did not end after 500 pages") {
		t.Fatalf("err = %v, want the page cap", err)
	}
	if n := requests.Load(); n != maxOrgSyncPages || s.Count() != 0 {
		t.Errorf("asked for %d pages and stored %d orgs, want %d and 0", n, s.Count(), maxOrgSyncPages)
	}
}

// One page that hangs every time fails the load at the page deadline.
func TestOrgSync_AHungPageFailsTheLoad(t *testing.T) {
	shortenPageRetry(t)
	saved := syncHTTPClient
	if saved.Timeout != orgSyncPageTimeout {
		t.Errorf("the sync client's timeout is %v, want %v for each page", saved.Timeout, orgSyncPageTimeout)
	}
	syncHTTPClient = &http.Client{Timeout: time.Second}
	t.Cleanup(func() { syncHTTPClient = saved })
	cp := newPagedControlPlane(t, 1, orgsAt(3, 2))
	cp.before = func(n int, _ http.ResponseWriter, r *http.Request) bool {
		if n == 2 {
			<-r.Context().Done()
			return true
		}
		return false
	}
	s := NewStore()
	if err := loadPages(cp, s); err == nil || !strings.Contains(err.Error(), "page 2") {
		t.Fatalf("err = %v, want page 2 to fail", err)
	}
	if s.Count() != 0 {
		t.Fatalf("stored %d orgs of a failed load", s.Count())
	}
}

// Pages that are each in time do not add up to an endless load.
func TestOrgSync_TheLoadHasATotalDeadline(t *testing.T) {
	saved := orgSyncLoadTimeout
	orgSyncLoadTimeout = 100 * time.Millisecond
	t.Cleanup(func() { orgSyncLoadTimeout = saved })
	cp := newPagedControlPlane(t, 1, orgsAt(100, 2))
	cp.before = func(int, http.ResponseWriter, *http.Request) bool {
		time.Sleep(10 * time.Millisecond)
		return false
	}
	s := NewStore()
	if err := loadPages(cp, s); err == nil {
		t.Fatal("a load ten times longer than its deadline succeeded")
	}
	if s.Count() != 0 {
		t.Fatalf("stored %d orgs of a failed load", s.Count())
	}
}

// The startup and periodic syncs run side by side. A load that began before a
// push and ended after a later load must not put the older config back: the
// later load covers the push, so the store no longer guards it.
func TestOrgSync_AnOlderLoadDoesNotUndoALaterOne(t *testing.T) {
	var current atomic.Int32
	current.Store(1)
	var requests atomic.Int32
	firstRead, release := make(chan struct{}), make(chan struct{})
	cp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		v := current.Load() // what the control plane holds when it reads the org
		if requests.Add(1) == 1 {
			close(firstRead)
			<-release
		}
		fmt.Fprintf(w, `{"status":true,"result":{"org-x":%s}}`, versionJSON(int(v)))
	}))
	defer cp.Close()
	s := NewStore()
	load := func() chan error {
		done := make(chan error, 1)
		go func() { done <- SyncFromControlPlane(context.Background(), cp.URL, "", s) }()
		return done
	}

	older := load()
	<-firstRead
	current.Store(2)
	requireMutation(t, s.Set("org-x", versioned(2)))
	later := load()
	select { // time for the later load to end first, if it may
	case err := <-later:
		later <- err
	case <-time.After(200 * time.Millisecond):
	}
	close(release)
	for _, done := range []chan error{older, later} {
		if err := <-done; err != nil {
			t.Fatal(err)
		}
	}
	requireVersions(t, s, map[string]int{"org-x": 2})
}

// A startup load may take longer than one request may: 50 pages of 100 orgs
// are about a minute. It is one attempt, not a retry that starts over.
func TestSyncOnStartup_ALoadOfManyPagesIsOneAttempt(t *testing.T) {
	logs := recordLogs(t)
	saved := startupSyncTimeout
	startupSyncTimeout = 50 * time.Millisecond
	t.Cleanup(func() { startupSyncTimeout = saved })
	shortenStartupSync(t, time.Millisecond, time.Millisecond, time.Hour, time.Hour)
	cp := newPagedControlPlane(t, 1, orgsAt(20, 2))
	cp.before = func(int, http.ResponseWriter, *http.Request) bool {
		time.Sleep(10 * time.Millisecond)
		return false
	}
	s := NewStore()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if !syncOnStartup(ctx, cp.URL, "token", s, nil, &syncLoaded{}) {
		t.Fatalf("the startup sync did not load 20 pages in 5 s (%d requests)", cp.requests.Load())
	}
	if n := cp.requests.Load(); n != 20 || s.Count() != 20 {
		t.Errorf("%d requests and %d orgs, want 20 and 20", n, s.Count())
	}
	if n := logs.count(slog.LevelInfo, "control plane not ready yet, retrying startup sync"); n != 0 {
		t.Errorf("retried %d times", n)
	}
}

// A long org config load does not hold up the periodic key sync: a revoked
// key must be refused within config.KeySyncContractMaxMS however many orgs
// there are. Shutdown ends the load in flight.
func TestPeriodicSync_ALongOrgLoadDoesNotDelayTheKeySync(t *testing.T) {
	recordLogs(t)
	cp := newFakeControlPlane(t, func() bool { return false })
	cp.orgsHang.Store(true)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() {
		defer close(done)
		StartPeriodicSync(ctx, 5*time.Millisecond, cp.URL, "token", NewStore(), auth.NewKeyStore(config.AuthConfig{}))
	}()
	waitFor(t, "an org load in flight", func() bool { return cp.orgsHanging.Load() == 1 })
	from := cp.keyRequests.Load()
	waitFor(t, "five more key syncs beside it", func() bool { return cp.keyRequests.Load() >= from+5 })
	cancel()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("the periodic sync did not stop")
	}
}

// The ticks that pass during a long org load do not queue up loads to run
// after it, one behind the other: every load needs a tick of its own.
func TestPeriodicSync_TicksDuringALongOrgLoadStartNoOther(t *testing.T) {
	recordLogs(t)
	var orgLoads, keySyncs atomic.Int32
	release := make(chan struct{})
	cp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/agentcc/org-configs/bulk/" {
			keySyncs.Add(1)
			fmt.Fprint(w, `{"status":true,"result":[]}`)
			return
		}
		if orgLoads.Add(1) == 1 {
			<-release
		}
		fmt.Fprint(w, `{"status":true,"result":{}}`)
	}))
	defer cp.Close()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		StartPeriodicSync(ctx, 5*time.Millisecond, cp.URL, "token", NewStore(), auth.NewKeyStore(config.AuthConfig{}))
	}()
	defer func() { cancel(); <-done }()

	waitFor(t, "20 ticks during the first load", func() bool { return keySyncs.Load() >= 20 })
	from := keySyncs.Load()
	close(release)
	waitFor(t, "10 more loads", func() bool { return orgLoads.Load() >= 11 })
	// The key sync of a tick comes before its load; the first of the ten may
	// be of the tick counted in from.
	if ticks := keySyncs.Load() - from; ticks < 9 {
		t.Errorf("10 loads ran in %d ticks", ticks)
	}
}

// Each load logs its size, and one above orgSyncWarnBytes warns once, not at
// every sync, until the size has been below it again.
func TestOrgSync_LogsItsSizeAndWarnsOnceWhenItIsLarge(t *testing.T) {
	logs := recordLogs(t)
	saved := orgSyncWarnBytes
	orgSyncWarnBytes = 1000
	t.Cleanup(func() { orgSyncWarnBytes = saved })
	small, large := orgsAt(2, 1), orgsAt(2, 1)
	large["org-002"] = `{"meta":{"version":1,"pushed_at":"` + strings.Repeat("x", 1000) + `"}}`
	cp := newPagedControlPlane(t, 1, small)
	s := NewStore()
	const warning = "control plane sync: the org configs are very large, check the gateway's memory"
	for i, step := range []struct {
		configs  map[string]string
		warnings int
	}{{small, 0}, {large, 1}, {large, 1}, {small, 1}, {large, 2}} {
		cp.configs = step.configs
		if err := loadPages(cp, s); err != nil {
			t.Fatal(err)
		}
		if n := logs.count(slog.LevelWarn, warning); n != step.warnings {
			t.Fatalf("after load %d: %d warnings, want %d", i+1, n, step.warnings)
		}
	}
	const completed = "control plane sync completed"
	if got := logs.attrs(slog.LevelInfo, completed, "pages"); !slices.Equal(got, []string{"2", "2", "2", "2", "2"}) {
		t.Errorf("pages logged = %q", got)
	}
	sizes := logs.attrs(slog.LevelInfo, completed, "bytes")
	if small, _ := strconv.Atoi(sizes[0]); small < 100 || small > 1000 {
		t.Errorf("bytes logged = %q", sizes)
	}
	if got := logs.attrs(slog.LevelInfo, completed, "took"); len(got) != 5 {
		t.Errorf("took logged = %q", got)
	}
}

// 25 orgs with configs near 1 MiB do not fit in one answer of 10 MiB. The
// control plane ends each page on its size, and every org loads.
func TestOrgSync_LoadsOrgsWithConfigsNearOneMiB(t *testing.T) {
	configs := map[string]string{}
	for i := range 25 {
		configs[fmt.Sprintf("org-%03d", i)] = `{"meta":{"version":2,"pushed_at":"` + strings.Repeat("x", 1<<20-200) + `"}}`
	}
	cp := newPagedControlPlane(t, 9, configs)
	s := NewStore()
	start := time.Now()
	if err := loadPages(cp, s); err != nil {
		t.Fatal(err)
	}
	t.Logf("25 orgs near 1 MiB: %d pages in %v", cp.requests.Load(), time.Since(start).Round(time.Millisecond))
	if n := cp.requests.Load(); n != 3 || s.Count() != 25 {
		t.Errorf("%d pages and %d orgs, want 3 and 25", n, s.Count())
	}
}
