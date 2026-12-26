package tenant

import (
	"context"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

// settingsApp answers the two lists of the control plane as its fields say.
type settingsApp struct {
	*httptest.Server
	orgs, keys atomic.Pointer[string] // nil answers 500
	orgLoads   atomic.Int32
	hold       atomic.Pointer[chan struct{}] // org lists wait for it
}

func newSettingsApp(t *testing.T) *settingsApp {
	app := &settingsApp{}
	app.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body := app.keys.Load()
		if strings.Contains(r.URL.Path, "/org-configs/bulk/") {
			app.orgLoads.Add(1)
			if hold := app.hold.Load(); hold != nil {
				<-*hold
			}
			body = app.orgs.Load()
		}
		if body == nil {
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		_, _ = w.Write([]byte(*body))
	}))
	t.Cleanup(app.Close)
	return app
}

func (a *settingsApp) load(t *testing.T, s *Store) {
	t.Helper()
	if err := SyncFromControlPlane(context.Background(), a.URL, "", s); err != nil {
		t.Fatal(err)
	}
}

func text(s string) *string { return &s }

// keyRow is the key of org in a key list. The zero time leaves its creation out.
func keyRow(org string, made time.Time) string {
	row := `{"id": "key-` + org + `", "name": "k", "key_hash": "` + auth.HashKey("sk-"+org) + `", "metadata": {"org_id": "` + org + `", "user_id": "u"}`
	if !made.IsZero() {
		row += `, "created_at": "` + made.UTC().Format(time.RFC3339Nano) + `"`
	}
	return row + `}`
}

func keyList(rows ...string) *string {
	return text(`{"status": true, "result": [` + strings.Join(rows, ",") + `], "complete": true}`)
}

func listOf(orgs ...string) *string {
	var rows []string
	for _, org := range orgs {
		rows = append(rows, keyRow(org, time.Time{}))
	}
	return keyList(rows...)
}

func wantKnown(t *testing.T, s *Store, when string, want map[string]bool) {
	t.Helper()
	for org, known := range want {
		if got := s.SettingsKnown(org); got != known {
			t.Errorf("%s: SettingsKnown(%q) = %v, want %v", when, org, got, known)
		}
	}
}

func TestSettingsKnown(t *testing.T) {
	var none *Store
	wantKnown(t, none, "no store", map[string]bool{"org": true})
	wantKnown(t, NewStore(), "a gateway without a control plane", map[string]bool{"org": true})

	app, s := newSettingsApp(t), NewStore()
	s.AwaitSettings(true)
	logs := &logRecorder{}
	old := slog.Default()
	slog.SetDefault(slog.New(logs))
	wantKnown(t, s, "before the first load", map[string]bool{"org": false, "other": false, "": true})
	slog.SetDefault(old)
	if n := len(logs.records); n != 1 {
		t.Errorf("%d log lines before the first load, want one for all organizations", n)
	}

	// The control plane pushes one organization's config before the first load.
	if err := s.Set("pushed", &OrgConfig{}); err != nil {
		t.Fatal(err)
	}
	wantKnown(t, s, "after a push", map[string]bool{"pushed": true, "org": false})

	if err := SyncFromControlPlane(context.Background(), app.URL, "", s); err == nil {
		t.Fatal("a failing control plane loaded")
	}
	wantKnown(t, s, "after a failed load", map[string]bool{"pushed": true, "org": false})

	// "broken" has a config that this gateway cannot read, "unbuilt" one that the
	// control plane could not build.
	app.orgs.Store(text(`{"status": true, "result": {"org": {}, "broken": {"budgets": "x"}}, "unbuilt_org_ids": ["unbuilt"]}`))
	app.load(t, s)
	wantKnown(t, s, "after a load", map[string]bool{"org": true, "none": true, "broken": false, "unbuilt": false})

	// A running gateway keeps what it has while the control plane is away, and
	// when a config it holds can no longer be read.
	app.orgs.Store(nil)
	_ = SyncFromControlPlane(context.Background(), app.URL, "", s)
	wantKnown(t, s, "with the control plane away", map[string]bool{"org": true, "none": true})
	app.orgs.Store(text(`{"status": true, "result": {"org": {"budgets": "x"}, "broken": {}}}`))
	app.load(t, s)
	wantKnown(t, s, "after the next load", map[string]bool{"org": true, "broken": true, "unbuilt": true})
}

func TestAnOrganizationNewToARunningGatewayWaitsForItsSettings(t *testing.T) {
	app, s := newSettingsApp(t), NewStore()
	s.AwaitSettings(true)
	ks := auth.NewKeyStore(config.AuthConfig{}, true)
	ks.SetOnNewOrg(s.MeetOrg)
	pull := func() {
		if err := auth.SyncKeysFromControlPlane(context.Background(), app.URL, "", ks); err != nil {
			t.Fatal(err)
		}
	}
	app.orgs.Store(text(`{"status": true, "result": {}}`))
	app.load(t, s)
	// The keys can come much later than the settings. An organization that was made
	// in between is not in that load.
	app.keys.Store(keyList(keyRow("first", time.Now().Add(-time.Hour)), keyRow("silent", time.Time{}), keyRow("made", time.Now())))
	pull()
	wantKnown(t, s, "the first list, settings loaded before it", map[string]bool{"first": true, "silent": true, "made": false})
	app.load(t, s)

	app.keys.Store(listOf("first", "second"))
	pull()
	wantKnown(t, s, "a later list", map[string]bool{"first": true, "second": false})
	select {
	case <-s.settingsWanted():
	default:
		t.Error("a waiting call did not ask for a load")
	}
	app.load(t, s)
	wantKnown(t, s, "a load after it", map[string]bool{"first": true, "second": true})
	pull()
	wantKnown(t, s, "the same list again", map[string]bool{"first": true, "second": true})

	// Another replica's copy of a new key.
	ks.SetSharedKeyLookup(func(_ context.Context, hash string) (*auth.APIKey, error) {
		return &auth.APIKey{ID: "key-third", KeyHash: hash, Status: "active", Source: "sync", UpdatedAt: time.Now(),
			Metadata: map[string]string{"org_id": "third", "user_id": "u"}}, nil
	})
	if key, err := ks.AuthenticateContext(context.Background(), "sk-third"); err != nil || key == nil {
		t.Fatalf("the shared copy was not taken: %v", err)
	}
	wantKnown(t, s, "another replica's copy", map[string]bool{"third": false})
	// A key that the control plane pushes here comes with a push of the settings.
	ks.LoadFromHashes([]auth.SyncedKey{{ID: "key-fourth", KeyHash: auth.HashKey("sk-fourth"), Metadata: map[string]string{"org_id": "fourth", "user_id": "u"}}})
	wantKnown(t, s, "a push", map[string]bool{"fourth": true})
}

// TestThePeriodicSyncWaitsForBothLists has the first tick load the keys while the
// settings still run, as when the control plane comes up late.
func TestThePeriodicSyncWaitsForBothLists(t *testing.T) {
	app, s := newSettingsApp(t), NewStore()
	s.AwaitSettings(true)
	ks := auth.NewKeyStore(config.AuthConfig{}, true)
	ks.SetOnNewOrg(s.MeetOrg)
	hold := make(chan struct{})
	app.hold.Store(&hold)
	app.orgs.Store(text(`{"status": true, "result": {"org": {}}}`))
	app.keys.Store(listOf("org", "none"))

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		StartPeriodicSync(ctx, 200*time.Millisecond, app.URL, "", s, ks)
	}()
	defer func() { cancel(); <-done }()
	eventually(t, "the keys", func() bool { return ks.KeyListLoaded() && app.orgLoads.Load() > 0 })
	wantKnown(t, s, "keys here, settings under way", map[string]bool{"org": false, "none": false})
	app.hold.Store(nil)
	close(hold)
	eventually(t, "the settings", s.OrgConfigsLoaded)
	wantKnown(t, s, "both here", map[string]bool{"org": true, "none": true})
}

func TestAWaitingCallBringsTheNextLoadForward(t *testing.T) {
	app, s := newSettingsApp(t), NewStore()
	s.AwaitSettings(true)
	app.orgs.Store(text(`{"status": true, "result": {}}`))
	app.keys.Store(listOf())
	app.load(t, s)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		StartPeriodicSync(ctx, 1200*time.Millisecond, app.URL, "", s, nil)
	}()
	defer func() { cancel(); <-done }()
	time.Sleep(110 * time.Millisecond) // a twelfth of the interval after the load
	s.MeetOrg("new", time.Now())
	start := time.Now()
	eventually(t, "the early load", func() bool { return s.SettingsKnown("new") })
	if waited := time.Since(start); waited > 900*time.Millisecond {
		t.Errorf("the load came after %s, with the tick", waited)
	}
	// A failing control plane is not asked again by every waiting call.
	app.orgs.Store(nil)
	time.Sleep(110 * time.Millisecond)
	before := app.orgLoads.Load()
	s.MeetOrg("other", time.Now())
	for range 50 {
		s.SettingsKnown("other")
		time.Sleep(time.Millisecond)
	}
	if tries := app.orgLoads.Load() - before; tries > 5 {
		t.Errorf("%d loads in 50 ms", tries)
	}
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
