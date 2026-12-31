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
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

type oddAnswer struct {
	status int
	body   string
}

// settingsApp is a control plane with its two lists. Set its fields under mu.
type settingsApp struct {
	*httptest.Server
	mu        sync.Mutex
	orgs      map[string]string // the config of each organization that has one, "" when it cannot be built
	keys      []string
	predates  bool          // sends every organization, whatever it is asked
	odd       []oddAnswer   // the next answers for one organization
	away      bool          // answers 500
	hold      chan struct{} // the answers about organizations wait for it
	loads     atomic.Int32  // questions for the organizations from the first one on
	questions atomic.Int32  // questions for one organization
}

func newSettingsApp(t *testing.T) *settingsApp {
	app := &settingsApp{orgs: map[string]string{}}
	app.Server = httptest.NewServer(app)
	t.Cleanup(app.Close)
	return app
}

func (a *settingsApp) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	a.mu.Lock()
	hold, body := a.hold, a.answer(r)
	var odd *oddAnswer
	if r.URL.Query().Get("limit") == "1" && len(a.odd) > 0 {
		odd, a.odd = &a.odd[0], a.odd[1:]
	}
	a.mu.Unlock()
	if odd != nil {
		w.WriteHeader(odd.status)
		_, _ = w.Write([]byte(odd.body))
		return
	}
	if hold != nil && strings.HasSuffix(r.URL.Path, orgConfigsPath) {
		<-hold
	}
	if body == "" {
		w.WriteHeader(http.StatusInternalServerError)
	}
	_, _ = w.Write([]byte(body))
}

func (a *settingsApp) answer(r *http.Request) string {
	orgs := strings.HasSuffix(r.URL.Path, orgConfigsPath)
	limit, _ := strconv.Atoi(r.URL.Query().Get("limit"))
	after := r.URL.Query().Get("after_id")
	if orgs && limit == 1 {
		a.questions.Add(1)
	} else if orgs && after == "" {
		a.loads.Add(1)
	}
	switch {
	case a.away:
		return ""
	case !orgs:
		return `{"status": true, "result": [` + strings.Join(a.keys, ",") + `], "complete": true}`
	}
	ids := slices.Sorted(maps.Keys(a.orgs))
	if !a.predates {
		ids = slices.DeleteFunc(ids, func(id string) bool { return id <= after })
	}
	page := map[string]any{"status": true, "unbuilt_org_ids": []string{}}
	if !a.predates && len(ids) > limit {
		ids = ids[:limit]
		page["next_after_id"] = ids[limit-1]
	}
	result, unbuilt := map[string]json.RawMessage{}, []string{}
	for _, id := range ids {
		if a.orgs[id] == "" {
			unbuilt = append(unbuilt, id)
		} else {
			result[id] = json.RawMessage(a.orgs[id])
		}
	}
	page["result"], page["unbuilt_org_ids"] = result, unbuilt
	body, _ := json.Marshal(page)
	return string(body)
}

func (a *settingsApp) set(change func()) {
	a.mu.Lock()
	defer a.mu.Unlock()
	change()
}

func (a *settingsApp) load(t *testing.T, s *Store) {
	t.Helper()
	if err := SyncFromControlPlane(context.Background(), a.URL, "", s); err != nil {
		t.Fatal(err)
	}
}

// orgID is the id of organization n. They are in the order of n.
func orgID(n int) string { return fmt.Sprintf("00000000-0000-4000-8000-%012x", n) }

// keyRow is the key of org in a key list. The zero time leaves its creation out.
func keyRow(org string, made time.Time) string {
	row := `{"id": "key-` + org + `", "name": "k", "key_hash": "` + auth.HashKey("sk-"+org) + `", "metadata": {"org_id": "` + org + `", "user_id": "u"}`
	if !made.IsZero() {
		row += `, "created_at": "` + made.UTC().Format(time.RFC3339Nano) + `"`
	}
	return row + `}`
}

func pullKeys(t *testing.T, app *settingsApp, ks *auth.KeyStore) {
	t.Helper()
	if err := auth.SyncKeysFromControlPlane(context.Background(), app.URL, "", ks); err != nil {
		t.Fatal(err)
	}
}

func wantReady(t *testing.T, s *Store, when string, want map[string]bool) {
	t.Helper()
	for org, ready := range want {
		if got := s.SettingsReady(org); got != ready {
			t.Errorf("%s: SettingsReady(%q) = %v, want %v", when, org, got, ready)
		}
	}
}

// runningGateway is a gateway that has loaded what app has.
func runningGateway(t *testing.T, app *settingsApp) (*Store, *auth.KeyStore) {
	t.Helper()
	s := NewStore()
	s.AwaitSettings(app.URL, "")
	ks := auth.NewKeyStore(config.AuthConfig{}, true)
	ks.SetOnNewOrg(s.MeetOrg)
	pullKeys(t, app, ks)
	app.load(t, s)
	return s, ks
}

func TestSettingsReady(t *testing.T) {
	var none *Store
	wantReady(t, none, "no store", map[string]bool{"org": true})
	wantReady(t, NewStore(), "a gateway without a control plane", map[string]bool{"org": true})

	app, s := newSettingsApp(t), NewStore()
	app.away = true
	s.AwaitSettings(app.URL, "")
	logs := &logRecorder{}
	old := slog.Default()
	slog.SetDefault(slog.New(logs))
	start := time.Now()
	wantReady(t, s, "before the first load", map[string]bool{"org": false, "other": false, "": true})
	slog.SetDefault(old)
	if n := len(logs.records); n != 1 {
		t.Errorf("%d log lines before the first load, want one for all organizations", n)
	}
	if took := time.Since(start); took > settingsHold/2 {
		t.Errorf("the first load held a call for %s", took)
	}

	// The control plane pushes one organization's config before the first load.
	if err := s.Set("pushed", &OrgConfig{}); err != nil {
		t.Fatal(err)
	}
	wantReady(t, s, "after a push", map[string]bool{"pushed": true, "org": false})

	if err := SyncFromControlPlane(context.Background(), app.URL, "", s); err == nil {
		t.Fatal("a failing control plane loaded")
	}
	wantReady(t, s, "after a failed load", map[string]bool{"pushed": true, "org": false})

	// "broken" has a config that this gateway cannot read, "unbuilt" one that the
	// control plane could not build.
	app.set(func() {
		app.away, app.orgs = false, map[string]string{"org": `{}`, "broken": `{"budgets": "x"}`, "unbuilt": ""}
	})
	app.load(t, s)
	wantReady(t, s, "after a load", map[string]bool{"org": true, "none": true, "broken": false, "unbuilt": false})

	// A running gateway keeps what it has while the control plane is away, and
	// when a config it holds can no longer be read.
	app.set(func() { app.away = true })
	_ = SyncFromControlPlane(context.Background(), app.URL, "", s)
	wantReady(t, s, "with the control plane away", map[string]bool{"org": true, "none": true, "broken": false})
	app.set(func() { app.away, app.orgs = false, map[string]string{"org": `{"budgets": "x"}`, "broken": `{}`} })
	app.load(t, s)
	wantReady(t, s, "after the next load", map[string]bool{"org": true, "broken": true, "unbuilt": true})
	if n := app.questions.Load(); n != 0 {
		t.Errorf("%d questions for organizations that are not new", n)
	}
}

// TestAnOrganizationNewToARunningGateway has a new organization come in each way
// a key can, with each answer the control plane can give for it, between two
// others that have a config. No load runs.
func TestAnOrganizationNewToARunningGateway(t *testing.T) {
	const listed = `{"ip_acl": {"enabled": true, "allow": ["203.0.113.7"]}}`
	id := orgID(5)
	arrivals := map[string]func(t *testing.T, app *settingsApp, ks *auth.KeyStore){
		"a key list": func(t *testing.T, app *settingsApp, ks *auth.KeyStore) {
			app.set(func() { app.keys = append(app.keys, keyRow(id, time.Now().Add(-time.Hour))) })
			pullKeys(t, app, ks)
		},
		"another replica's copy": func(t *testing.T, _ *settingsApp, ks *auth.KeyStore) {
			ks.SetSharedKeyLookup(func(_ context.Context, hash string) (*auth.APIKey, error) {
				return &auth.APIKey{ID: "key-new", KeyHash: hash, Status: "active", Source: "sync", UpdatedAt: time.Now(),
					Metadata: map[string]string{"org_id": id, "user_id": "u"}}, nil
			})
			if key, err := ks.AuthenticateContext(context.Background(), "sk-new"); err != nil || key == nil {
				t.Fatalf("the shared copy was not taken: %v", err)
			}
		},
		"a pushed key": func(_ *testing.T, _ *settingsApp, ks *auth.KeyStore) {
			ks.CreateExpiring("k", "o", nil, nil, map[string]string{"org_id": id, "user_id": "u"}, "", nil)
		},
		"pushed keys": func(_ *testing.T, _ *settingsApp, ks *auth.KeyStore) {
			ks.LoadFromHashes([]auth.SyncedKey{{ID: "key-new", KeyHash: auth.HashKey("sk-new"),
				Metadata: map[string]string{"org_id": id, "user_id": "u"}}})
		},
	}
	answers := []struct {
		name  string
		has   func(app *settingsApp)
		ready bool
		acl   bool
	}{
		{"no settings", func(*settingsApp) {}, true, false},
		{"settings", func(app *settingsApp) { app.orgs[id] = listed }, true, true},
		{"settings that cannot be built", func(app *settingsApp) { app.orgs[id] = "" }, false, false},
		{"settings that cannot be read", func(app *settingsApp) { app.orgs[id] = `{"budgets": "x"}` }, false, false},
	}
	for way, arrive := range arrivals {
		for _, answer := range answers {
			t.Run(way+", "+answer.name, func(t *testing.T) {
				app := newSettingsApp(t)
				app.orgs = map[string]string{orgID(4): `{}`, orgID(6): `{}`}
				app.keys = []string{keyRow(orgID(4), time.Time{})}
				s, ks := runningGateway(t, app)
				var changed atomic.Int32
				s.SetOnChange(func(org string) {
					if org == id {
						changed.Add(1)
					}
				})
				app.set(func() { answer.has(app) })
				arrive(t, app, ks)
				loads := app.loads.Load()

				var calls sync.WaitGroup
				for range 50 {
					calls.Go(func() {
						if got := s.SettingsReady(id); got != answer.ready {
							t.Errorf("SettingsReady = %v, want %v", got, answer.ready)
						}
					})
				}
				calls.Wait()
				if n := app.questions.Load(); n != 1 || app.loads.Load() != loads {
					t.Errorf("%d questions and %d loads for 50 calls, want one question", n, app.loads.Load()-loads)
				}
				// Nobody asks again before the next load, also not a call that looked
				// just before the answer.
				<-s.askSettings(id)
				if n := app.questions.Load(); n != 1 || s.SettingsUnusable(id) == answer.ready {
					t.Errorf("%d questions after the answer, unusable %v", n, s.SettingsUnusable(id))
				}
				cfg := s.Get(id)
				if (cfg != nil) != answer.acl || answer.acl && (cfg.IPACL == nil || !cfg.IPACL.Enabled || changed.Load() != 1) {
					t.Errorf("the config here is %+v, with %d change callbacks", cfg, changed.Load())
				}
				wantReady(t, s, "its neighbours", map[string]bool{orgID(4): true, orgID(6): true, orgID(9): true})

				app.set(func() { app.orgs[id] = `{}` })
				app.load(t, s)
				wantReady(t, s, "after the next load", map[string]bool{id: true})
			})
		}
	}
}

// TestTheFirstKeyListAfterTheSettings: an organization that is young by the
// control plane's clock is asked for, whichever of the two clocks is ahead.
func TestTheFirstKeyListAfterTheSettings(t *testing.T) {
	app := newSettingsApp(t)
	s := NewStore()
	s.AwaitSettings(app.URL, "")
	ks := auth.NewKeyStore(config.AuthConfig{}, true)
	ks.SetOnNewOrg(s.MeetOrg)
	app.load(t, s)
	app.set(func() {
		for n, age := range []time.Duration{time.Hour, 5 * time.Minute, 0, -5 * time.Minute} {
			app.orgs[orgID(n)] = `{}`
			app.keys = append(app.keys, keyRow(orgID(n), time.Now().Add(-age)))
		}
		app.orgs[orgID(4)] = `{}`
		app.keys = append(app.keys, keyRow(orgID(4), time.Time{})) // the list does not say
	})
	pullKeys(t, app, ks)
	for n, asked := range []bool{false, true, true, true, false} {
		before := app.questions.Load()
		wantReady(t, s, "the first list", map[string]bool{orgID(n): true})
		if got := app.questions.Load() > before; got != asked || (s.Get(orgID(n)) != nil) != asked {
			t.Errorf("organization %d: asked %v, want %v", n, got, asked)
		}
	}
}

func TestACallIsHeldForANewOrganization(t *testing.T) {
	app := newSettingsApp(t)
	s, _ := runningGateway(t, app)
	s.settings.hold, s.settings.retryWait = 400*time.Millisecond, 50*time.Millisecond

	// The control plane comes back within the hold.
	app.set(func() { app.away = true })
	s.MeetOrg(orgID(1), time.Now())
	time.AfterFunc(100*time.Millisecond, func() { app.set(func() { app.away = false }) })
	wantReady(t, s, "a control plane that comes back", map[string]bool{orgID(1): true})

	// It stays away: no call waits longer than the hold, and few questions go out.
	app.set(func() { app.away = true })
	s.MeetOrg(orgID(2), time.Now())
	before, start := app.questions.Load(), time.Now()
	var calls sync.WaitGroup
	for range 50 {
		calls.Go(func() { wantReady(t, s, "a control plane that is away", map[string]bool{orgID(2): false}) })
	}
	calls.Wait()
	if took := time.Since(start); took > 3*s.settings.hold {
		t.Errorf("calls were held for %s", took)
	}
	if n := app.questions.Load() - before; n > 8 {
		t.Errorf("%d questions", n)
	}

	// An answer that is later than the hold still counts for the calls after it.
	hold := make(chan struct{})
	app.set(func() { app.away, app.hold = false, hold })
	s.MeetOrg(orgID(3), time.Now())
	wantReady(t, s, "a slow control plane", map[string]bool{orgID(3): false})
	app.set(func() { app.hold = nil })
	close(hold)
	eventually(t, "the late answer", func() bool { known, _ := s.settingsOf(orgID(3)); return known })
}

// TestTheAnswerForOneOrganizationBesideOtherWriters puts a load that began before
// the question, and pushes during it, next to the answer.
func TestTheAnswerForOneOrganizationBesideOtherWriters(t *testing.T) {
	app := newSettingsApp(t)
	s, _ := runningGateway(t, app)
	hold := make(chan struct{})
	app.set(func() { app.hold = hold })
	loaded := make(chan error, 1)
	loads := app.loads.Load()
	go func() { loaded <- SyncFromControlPlane(context.Background(), app.URL, "", s) }()
	eventually(t, "the load", func() bool { return app.loads.Load() > loads })
	app.set(func() {
		app.hold = nil
		app.orgs[orgID(1)], app.orgs[orgID(3)] = `{"ip_acl": {"enabled": true}}`, ""
	})
	for n := 1; n <= 3; n++ {
		s.MeetOrg(orgID(n), time.Now())
	}
	want := map[string]bool{orgID(1): true, orgID(2): true, orgID(3): false}
	wantReady(t, s, "during an older load", want)
	close(hold)
	if err := <-loaded; err != nil {
		t.Fatal(err)
	}
	wantReady(t, s, "after an older load", want)
	if s.Get(orgID(1)) == nil {
		t.Error("the older load took away the config that came for one organization")
	}

	for name, push := range map[string]func(org string) error{
		"set": func(org string) error {
			return s.Set(org, &OrgConfig{IPACL: &IPACLConfig{Allow: []string{"192.0.2.1"}}})
		},
		"delete": s.Delete,
	} {
		org := orgID(4 + len(name))
		hold := make(chan struct{})
		app.set(func() { app.hold, app.orgs[org] = hold, `{"ip_acl": {"enabled": true}}` })
		s.MeetOrg(org, time.Now())
		questions := app.questions.Load()
		done := s.askSettings(org)
		eventually(t, "the question", func() bool { return app.questions.Load() > questions })
		if err := push(org); err != nil {
			t.Fatal(err)
		}
		app.set(func() { app.hold = nil })
		close(hold)
		<-done
		if cfg := s.Get(org); cfg != nil && cfg.IPACL.Enabled || (cfg == nil) != (name == "delete") {
			t.Errorf("the answer replaced what a push (%s) left: %+v", name, cfg)
		}
		wantReady(t, s, name, map[string]bool{org: true})
	}
}

func TestTheAnswerForOneOrganizationInANativeStore(t *testing.T) {
	s, _ := boundStore(t)
	var changed []string
	s.SetOnChange(func(org string) { changed = append(changed, org) })
	fetchedAt := s.Generation()
	requireMutation(t, s.addFetched("new", nativeSyntheticConfig(), fetchedAt))
	requireMutation(t, s.Delete("gone"))
	requireMutation(t, s.addFetched("gone", nativeSyntheticConfig(), fetchedAt))
	requireMutation(t, s.addFetched("new", &OrgConfig{}, s.Generation()))
	if s.Get("new") == nil || s.Get("gone") != nil || !slices.Equal(changed, []string{"new"}) {
		t.Errorf("new %+v, gone %+v, callbacks %v", s.Get("new"), s.Get("gone"), changed)
	}
	// A load that began before leaves it alone.
	requireMutation(t, s.MergeFetched(nil, nil, fetchedAt))
	if s.Get("new") == nil {
		t.Error("an older load took it away")
	}
}

func TestIDBefore(t *testing.T) {
	for id, want := range map[string]string{
		"6f3e0000-0000-4000-8000-00000000000b": "6f3e0000-0000-4000-8000-00000000000a",
		"6f3e0000-0000-4000-8000-00000000000a": "6f3e0000-0000-4000-8000-000000000009",
		"6f3e0000-0000-4000-8000-000000000000": "6f3e0000-0000-4000-7fff-ffffffffffff",
		"10000000-0000-0000-0000-000000000000": "0fffffff-ffff-ffff-ffff-ffffffffffff",
		"00000000-0000-0000-0000-000000000000": "",
	} {
		if got, ok := idBefore(id); got != want || !ok {
			t.Errorf("idBefore(%s) = %q, %v, want %q", id, got, ok, want)
		}
	}
	for _, id := range []string{"", "org", "6F3E0000-0000-4000-8000-00000000000B", "6f3e0000000040008000000000000000abcd",
		"6f3e0000-0000-4000-8000-00000000000g", "6f3e0000-0000-4000-8000_00000000000b"} {
		if got, ok := idBefore(id); ok {
			t.Errorf("idBefore(%q) = %q, want none", id, got)
		}
	}
}

// TestThePeriodicSyncWaitsForBothLists has the first tick load the keys while the
// settings still run, as when the control plane comes up late.
func TestThePeriodicSyncWaitsForBothLists(t *testing.T) {
	app, s := newSettingsApp(t), NewStore()
	s.AwaitSettings(app.URL, "")
	ks := auth.NewKeyStore(config.AuthConfig{}, true)
	ks.SetOnNewOrg(s.MeetOrg)
	has, none := orgID(1), orgID(2)
	app.orgs = map[string]string{has: `{}`}
	app.keys = []string{keyRow(has, time.Time{}), keyRow(none, time.Time{})}
	hold := make(chan struct{})
	app.hold = hold

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		StartPeriodicSync(ctx, 200*time.Millisecond, app.URL, "", s, ks)
	}()
	defer func() { cancel(); <-done }()
	eventually(t, "the keys", func() bool { return ks.KeyListLoaded() && app.loads.Load() > 0 })
	wantReady(t, s, "keys here, settings under way", map[string]bool{has: false, none: false})
	app.set(func() { app.hold = nil })
	close(hold)
	eventually(t, "the settings", s.OrgConfigsLoaded)
	wantReady(t, s, "both here", map[string]bool{has: true, none: true})
	if n := app.questions.Load(); n != 0 {
		t.Errorf("%d questions at a normal start", n)
	}
}

// TestAControlPlaneThatDoesNotAnswerForOne sends every organization each time: a
// load of all is brought forward, and nobody asks it for one again before that.
func TestAControlPlaneThatDoesNotAnswerForOne(t *testing.T) {
	const interval = 1200 * time.Millisecond
	app := newSettingsApp(t)
	app.predates = true
	app.orgs = map[string]string{orgID(1): `{}`, orgID(2): `{}`}
	s, _ := runningGateway(t, app)
	loads := app.loads.Load()
	for n := 3; n <= 5; n++ {
		s.MeetOrg(orgID(n), time.Now())
	}
	// Keep the early-load eligibility deterministic. The initial assertion runs
	// prior to the periodic loop, so it cannot race with the load it requests.
	s.settings.mu.Lock()
	s.settings.loadedFrom = time.Now().Add(-(interval / 12))
	s.settings.took = 0
	s.settings.mu.Unlock()
	if s.SettingsReady(orgID(3)) {
		t.Fatalf("at first: SettingsReady(%q) = true, want false", orgID(3))
	}
	start := time.Now()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		StartPeriodicSync(ctx, interval, app.URL, "", s, nil)
	}()
	defer func() { cancel(); <-done }()
	eventually(t, "the early load", func() bool {
		return s.SettingsReady(orgID(3)) && s.SettingsReady(orgID(4)) && s.SettingsReady(orgID(5))
	})
	if waited := time.Since(start); waited > 900*time.Millisecond {
		t.Errorf("the load came after %s, with the tick", waited)
	}
	if q, l := app.questions.Load(), app.loads.Load()-loads; q != 1 || l != 1 {
		t.Errorf("%d questions and %d loads, want one of each", q, l)
	}
}

// TestAnOddAnswerForOneOrganization: only an answer that shows a control plane
// that cannot be asked for one organization ends the questions until the next load.
func TestAnOddAnswerForOneOrganization(t *testing.T) {
	for name, test := range map[string]struct {
		odd  oddAnswer
		asks bool
	}{
		"not signed in":        {oddAnswer{http.StatusUnauthorized, `{}`}, true},
		"not allowed":          {oddAnswer{http.StatusForbidden, `{}`}, true},
		"a page":               {oddAnswer{http.StatusOK, `<html></html>`}, true},
		"half an answer":       {oddAnswer{http.StatusOK, `{"status": true, "result": {`}, true},
		"down":                 {oddAnswer{http.StatusBadGateway, ``}, true},
		"the query is refused": {oddAnswer{http.StatusBadRequest, `{}`}, false},
		"another organization": {oddAnswer{http.StatusOK, `{"status": true, "result": {"` + orgID(1) + `": {}}}`}, false},
	} {
		t.Run(name, func(t *testing.T) {
			app := newSettingsApp(t)
			app.orgs = map[string]string{orgID(1): `{}`}
			s, _ := runningGateway(t, app)
			s.settings.retryWait = 10 * time.Millisecond
			app.set(func() { app.odd = []oddAnswer{test.odd} })
			s.MeetOrg(orgID(5), time.Now())
			wantReady(t, s, "one odd answer, then good ones", map[string]bool{orgID(5): test.asks})
			s.MeetOrg(orgID(6), time.Now())
			wantReady(t, s, "the next organization", map[string]bool{orgID(6): test.asks})
			app.load(t, s)
			s.MeetOrg(orgID(7), time.Now())
			wantReady(t, s, "after a load", map[string]bool{orgID(5): true, orgID(6): true, orgID(7): true})
		})
	}
}

// TestAQuestionWithoutAnAnswerEnds: it leaves its place to others.
func TestAQuestionWithoutAnAnswerEnds(t *testing.T) {
	app := newSettingsApp(t)
	s, _ := runningGateway(t, app)
	s.settings.hold, s.settings.answer = 50*time.Millisecond, 100*time.Millisecond
	hold := make(chan struct{})
	defer close(hold)
	app.set(func() { app.hold = hold })
	for n := range settingsQuestions {
		s.MeetOrg(orgID(n+1), time.Now())
		s.askSettings(orgID(n + 1))
	}
	eventually(t, "the questions", func() bool { return app.questions.Load() == settingsQuestions })
	app.set(func() { app.hold = nil })
	s.MeetOrg(orgID(9), time.Now())
	eventually(t, "the next one", func() bool { return s.SettingsReady(orgID(9)) })
}

func eventually(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(2 * time.Millisecond) {
		if ok() {
			return
		}
	}
	t.Fatalf("%s did not come", what)
}
