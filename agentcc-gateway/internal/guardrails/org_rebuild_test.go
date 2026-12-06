package guardrails

import (
	"bytes"
	"context"
	"fmt"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// fastRebuilds shortens the plugin's background rebuild schedule to
// millisecond waits and reports each worker's exit on the returned channel.
// Call it before the plugin serves anything.
func fastRebuilds(p *GuardrailPlugin, attempts int, maxDelay time.Duration) <-chan string {
	done := make(chan string, 16)
	p.retryFirst = time.Millisecond
	p.retryMax = maxDelay
	p.retryAttempts = attempts
	p.rebuildDone = func(orgID string) {
		select {
		case done <- orgID:
		default:
		}
	}
	return done
}

func waitRebuild(t *testing.T, done <-chan string) {
	t.Helper()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("background rebuild did not finish")
	}
}

// rebuildFactory builds reloadChecks through a reloadFactory, counts the
// builds of each generation, and fails the first failBuilds builds of
// generation failGen (every one of them when failBuilds is negative).
type rebuildFactory struct {
	inner      *reloadFactory
	mu         sync.Mutex
	builds     map[string]int
	failGen    string
	failBuilds int
}

func newRebuildFactory(holdGen, failGen string, failBuilds int) *rebuildFactory {
	return &rebuildFactory{inner: newReloadFactory(holdGen), builds: map[string]int{}, failGen: failGen, failBuilds: failBuilds}
}

func (f *rebuildFactory) build(name string, cfg map[string]interface{}) Guardrail {
	gen, _ := cfg["gen"].(string)
	f.mu.Lock()
	f.builds[gen]++
	fail := gen != "" && gen == f.failGen && f.failBuilds != 0
	if fail && f.failBuilds > 0 {
		f.failBuilds--
	}
	f.mu.Unlock()
	if fail {
		panic("synthetic build failure")
	}
	return f.inner.build(name, cfg)
}

func (f *rebuildFactory) count(gen string) int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.builds[gen]
}

// rebuildGen is an org config with one warn check, alpha, of generation gen.
// Its config carries a credential-shaped value no log line may repeat.
func rebuildGen(gen string) *tenant.OrgConfig {
	return reloadOrgConfig(map[string]map[string]interface{}{
		"alpha": {"gen": gen, "api_key": "synthetic-credential-value"},
	})
}

// reloadActionConfig is rebuildGen with the given action on alpha.
func reloadActionConfig(gen, action string) *tenant.OrgConfig {
	cfg := rebuildGen(gen)
	cfg.Guardrails.Checks["alpha"].Action = action
	return cfg
}

func servedGen(t *testing.T, p *GuardrailPlugin) string {
	t.Helper()
	rc := reloadRequest()
	defer rc.Release()
	runReloadRequest(t, p, rc)
	return ranGens(rc)["alpha"]
}

// counterValue reads a counter without labels from the registry's rendering.
func counterValue(reg *metrics.Registry, name string) string {
	for _, line := range strings.Split(reg.Render(), "\n") {
		if value, ok := strings.CutPrefix(line, name+" "); ok {
			return value
		}
	}
	return "absent"
}

// lockedBuffer is a log sink that background workers can write to safely.
type lockedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *lockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func captureLogs(t *testing.T) *lockedBuffer {
	t.Helper()
	logs := &lockedBuffer{}
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(logs, nil)))
	t.Cleanup(func() { slog.SetDefault(previous) })
	return logs
}

// An admin bulk load replaces the org's config; a control-plane sync then
// brings back the config from before the load. The sync is a change, so the
// published snapshot follows the store back.
func TestOrgReloadBulkLoadThenSyncRebuildsSnapshot(t *testing.T) {
	f := newRebuildFactory("", "", 0)
	store := tenant.NewStore()
	store.Set("org", rebuildGen("1"))
	p := NewPlugin(nil, nil, f.build, nil, store)
	store.SetOnChange(p.InvalidateDynamicCache)
	if got := servedGen(t, p); got != "gen-1" {
		t.Fatalf("first revision not serving: %q", got)
	}

	// The admin handler fires the callback for every loaded org.
	store.LoadBulk(map[string]*tenant.OrgConfig{"org": rebuildGen("2")})
	p.InvalidateDynamicCache("org")
	if got := servedGen(t, p); got != "gen-2" {
		t.Fatalf("bulk-loaded revision not serving: %q", got)
	}

	store.MergeBulk(map[string]*tenant.OrgConfig{"org": rebuildGen("1")}, map[string]struct{}{"org": {}})
	if got := servedGen(t, p); got != "gen-1" {
		t.Fatalf("sync back to the earlier config left the bulk-loaded checks serving: %q", got)
	}
	if snap := p.publishedOrgSnapshot("org"); snap == nil || snap.config != store.Get("org") {
		t.Fatal("published snapshot is not the store's config")
	}
}

// A bulk load that drops the org replaces its snapshot with an empty one and
// then drops its slot, and a sync that restores the earlier config rebuilds it.
func TestOrgReloadBulkLoadDroppingOrgReplacesSnapshot(t *testing.T) {
	f := newRebuildFactory("", "", 0)
	store := tenant.NewStore()
	store.Set("org", rebuildGen("1"))
	p := NewPlugin(nil, nil, f.build, nil, store)
	store.SetOnChange(p.InvalidateDynamicCache)
	if got := servedGen(t, p); got != "gen-1" {
		t.Fatalf("first revision not serving: %q", got)
	}

	// The admin handler fires the callback for every org the load removed.
	removed := store.LoadBulk(map[string]*tenant.OrgConfig{"other": rebuildGen("x")})
	if len(removed) != 1 || removed[0] != "org" {
		t.Fatalf("bulk load reported removed orgs %v, want [org]", removed)
	}
	for _, orgID := range removed {
		p.InvalidateDynamicCache(orgID)
	}
	if p.publishedOrgSnapshot("org") != nil || p.slotFor("org") != nil {
		t.Fatal("dropped org kept its snapshot or slot")
	}
	if got := servedGen(t, p); got != "" {
		t.Fatalf("dropped org still ran its checks: %q", got)
	}

	store.MergeBulk(map[string]*tenant.OrgConfig{"org": rebuildGen("1"), "other": rebuildGen("x")},
		map[string]struct{}{"org": {}, "other": {}})
	if got := servedGen(t, p); got != "gen-1" {
		t.Fatalf("sync restoring the org left its snapshot empty: %q", got)
	}
}

// Deleting the org replaces its snapshot and drops its slot: through the
// change callback at once, and without it by the background rebuild a request
// starts.
func TestOrgReloadOrgDeleteReplacesSnapshot(t *testing.T) {
	for _, callback := range []bool{true, false} {
		t.Run(fmt.Sprintf("callback=%t", callback), func(t *testing.T) {
			f := newRebuildFactory("", "", 0)
			store := tenant.NewStore()
			store.Set("org", rebuildGen("1"))
			p := NewPlugin(nil, nil, f.build, nil, store)
			done := fastRebuilds(p, 3, time.Hour)
			if got := servedGen(t, p); got != "gen-1" {
				t.Fatalf("first revision not serving: %q", got)
			}

			store.Delete("org")
			if callback {
				p.InvalidateDynamicCache("org")
			} else {
				// This request is served the published snapshot and starts
				// the rebuild.
				if got := servedGen(t, p); got != "gen-1" {
					t.Fatalf("request waited for the rebuild: %q", got)
				}
				waitRebuild(t, done)
			}
			if p.publishedOrgSnapshot("org") != nil || p.slotFor("org") != nil {
				t.Fatal("deleted org kept its snapshot or slot")
			}
			if got := servedGen(t, p); got != "" {
				t.Fatalf("deleted org still ran its checks: %q", got)
			}
			if p.slotFor("org") != nil {
				t.Fatal("a request for the deleted org created a slot")
			}

			// The org gets a config again: its first request builds a new slot.
			store.Set("org", rebuildGen("2"))
			p.InvalidateDynamicCache("org")
			if got := servedGen(t, p); got != "gen-2" {
				t.Fatalf("recreated org not served its new config: %q", got)
			}
		})
	}
}

// A background worker belongs to one slot. If its org is deleted and
// recreated while it sleeps, and a request builds the recreated org's new
// slot, the worker exits without building: the new slot is built once, by
// its request, and its published snapshot is not replaced.
func TestOrgReloadWorkerOfDeletedSlotLeavesTheNewSlotAlone(t *testing.T) {
	f := newRebuildFactory("", "", 0)
	store := tenant.NewStore()
	store.Set("org", rebuildGen("1"))
	p := NewPlugin(nil, nil, f.build, nil, store)
	done := fastRebuilds(p, 3, time.Hour)
	// The worker's first wait lasts until wake; later waits do not block.
	asleep, wake := make(chan struct{}), make(chan struct{})
	var once sync.Once
	p.rebuildSleep = func(time.Duration) {
		once.Do(func() {
			close(asleep)
			<-wake
		})
	}
	if got := servedGen(t, p); got != "gen-1" {
		t.Fatalf("first revision not serving: %q", got)
	}
	old := p.slotFor("org")

	// A change without the callback: the request is served the published
	// snapshot and starts the worker, which sleeps.
	store.Set("org", rebuildGen("2"))
	if got := servedGen(t, p); got != "gen-1" {
		t.Fatalf("request waited for the rebuild: %q", got)
	}
	select {
	case <-asleep:
	case <-time.After(5 * time.Second):
		t.Fatal("background worker did not start")
	}

	// The org is deleted, then recreated, and a request builds its new slot.
	store.Delete("org")
	p.InvalidateDynamicCache("org")
	if p.slotFor("org") != nil {
		close(wake)
		t.Fatal("deleted org kept its slot")
	}
	store.Set("org", rebuildGen("3"))
	p.InvalidateDynamicCache("org")
	if got := servedGen(t, p); got != "gen-3" {
		close(wake)
		t.Fatalf("recreated org not served its new config: %q", got)
	}
	replacement := p.slotFor("org")
	published := p.publishedOrgSnapshot("org")
	if replacement == nil || replacement == old || published == nil {
		close(wake)
		t.Fatal("recreated org did not get a new slot")
	}

	close(wake)
	waitRebuild(t, done)
	if n := f.count("3"); n != 1 {
		t.Fatalf("recreated org's config built %d times, want 1", n)
	}
	if p.slotFor("org") != replacement || p.publishedOrgSnapshot("org") != published {
		t.Fatal("the deleted slot's worker replaced the new slot's snapshot")
	}
	if replacement.rebuilding.Load() {
		t.Fatal("a worker runs for the new slot")
	}
}

// A config change that reached the store without the callback is rebuilt in
// the background once, however many requests see the older snapshot, and
// none of them waits for it.
func TestOrgReloadBackgroundRebuildRunsOnce(t *testing.T) {
	f := newRebuildFactory("2", "", 0)
	store := tenant.NewStore()
	store.Set("org", rebuildGen("1"))
	p := NewPlugin(nil, nil, f.build, nil, store)
	done := fastRebuilds(p, 3, time.Hour)
	reg := metrics.NewRegistry()
	p.SetMetrics(reg)
	if got := servedGen(t, p); got != "gen-1" {
		t.Fatalf("first revision not serving: %q", got)
	}

	store.Set("org", rebuildGen("2"))
	const requests = 32
	var wg sync.WaitGroup
	served := make(chan string, requests)
	for range requests {
		wg.Add(1)
		go func() {
			defer wg.Done()
			rc := reloadRequest()
			defer rc.Release()
			p.ProcessRequest(context.Background(), rc)
			served <- ranGens(rc)["alpha"]
		}()
	}
	// The rebuild is held in its build until every request has finished.
	f.inner.waitEntered(t)
	wg.Wait()
	close(served)
	for got := range served {
		if got != "gen-1" {
			close(f.inner.release)
			t.Fatalf("request during the rebuild was not served the published revision: %q", got)
		}
	}
	close(f.inner.release)
	waitRebuild(t, done)

	if n := f.count("2"); n != 1 {
		t.Fatalf("background rebuild built the new config %d times, want 1", n)
	}
	if got := servedGen(t, p); got != "gen-2" {
		t.Fatalf("rebuilt revision not serving: %q", got)
	}
	if got := counterValue(reg, staleSnapshotMetric); got != fmt.Sprint(requests) {
		t.Fatalf("%s = %s, want %d", staleSnapshotMetric, got, requests)
	}
}

// A build that fails for a while is retried in the background until it is
// published.
func TestOrgReloadFailedBuildIsRetriedInTheBackground(t *testing.T) {
	f := newRebuildFactory("", "2", 2)
	store := tenant.NewStore()
	store.Set("org", rebuildGen("1"))
	p := NewPlugin(nil, nil, f.build, nil, store)
	done := fastRebuilds(p, 5, time.Hour)
	reg := metrics.NewRegistry()
	p.SetMetrics(reg)
	if err := p.ReloadOrg("org"); err != nil {
		t.Fatal(err)
	}

	store.Set("org", rebuildGen("2"))
	p.InvalidateDynamicCache("org") // fails once; the worker fails once more, then succeeds
	waitRebuild(t, done)

	if n := f.count("2"); n != 3 {
		t.Fatalf("new config built %d times, want 3 (one failed reload, two retries)", n)
	}
	snap := p.publishedOrgSnapshot("org")
	if snap == nil || snap.config != store.Get("org") || p.behindStore(snap) {
		t.Fatal("retried build was not published")
	}
	if got := servedGen(t, p); got != "gen-2" {
		t.Fatalf("retried revision not serving: %q", got)
	}
	if got := counterValue(reg, buildFailureMetric); got != "2" {
		t.Fatalf("%s = %s, want 2", buildFailureMetric, got)
	}
}

// A build that keeps failing is retried a bounded number of times; the older
// revision keeps serving, each request on it is counted, and a new round
// starts only once the maximum retry delay has passed since the last one.
// The logs name the org and revision, never config values.
func TestOrgReloadRebuildRetriesEndAndRestartAfterTheGap(t *testing.T) {
	logs := captureLogs(t)
	f := newRebuildFactory("", "2", -1)
	store := tenant.NewStore()
	store.Set("org", rebuildGen("1"))
	p := NewPlugin(nil, nil, f.build, nil, store)
	done := fastRebuilds(p, 3, time.Hour)
	reg := metrics.NewRegistry()
	p.SetMetrics(reg)
	if err := p.ReloadOrg("org"); err != nil {
		t.Fatal(err)
	}
	before := p.publishedOrgSnapshot("org")
	slot := p.slotFor("org")

	store.Set("org", rebuildGen("2"))
	p.InvalidateDynamicCache("org")
	waitRebuild(t, done)
	if n := f.count("2"); n != 4 {
		t.Fatalf("new config built %d times, want 4 (one failed reload, three retries)", n)
	}
	if slot.roundEnded.Load() == 0 {
		t.Fatal("ended round not recorded")
	}
	if p.publishedOrgSnapshot("org") != before {
		t.Fatal("failed build replaced the serving revision")
	}

	// Within the gap a request is served the older revision and starts no
	// round. A started worker would hold the flag through this first wait.
	p.retryFirst = time.Hour
	if got := servedGen(t, p); got != "gen-1" {
		t.Fatalf("older revision not serving: %q", got)
	}
	if slot.rebuilding.Load() || f.count("2") != 4 {
		t.Fatal("a request started a new round within the gap")
	}

	// Once the gap has passed, the next request starts a new round.
	p.retryFirst = time.Millisecond
	slot.roundEnded.Store(time.Now().Add(-2 * time.Hour).UnixNano())
	if got := servedGen(t, p); got != "gen-1" {
		t.Fatalf("older revision not serving: %q", got)
	}
	waitRebuild(t, done)
	if n := f.count("2"); n != 7 {
		t.Fatalf("new config built %d times, want 7 after a second round", n)
	}

	if got := counterValue(reg, staleSnapshotMetric); got != "2" {
		t.Fatalf("%s = %s, want 2", staleSnapshotMetric, got)
	}
	if got := counterValue(reg, buildFailureMetric); got != "7" {
		t.Fatalf("%s = %s, want 7", buildFailureMetric, got)
	}
	out := logs.String()
	for _, want := range []string{
		`"msg":"guardrail snapshot is older than the org config, rebuilding in the background"`,
		`"msg":"guardrail snapshot rebuild retries ended, previous revision kept"`,
		`"org_id":"org"`,
		fmt.Sprintf(`"revision":%d`, before.revision),
		`"snapshot_age"`,
	} {
		if !strings.Contains(out, want) {
			t.Fatalf("logs lack %s:\n%s", want, out)
		}
	}
	if strings.Contains(out, "synthetic-credential-value") {
		t.Fatalf("logs repeat config values:\n%s", out)
	}
}

// When the first build of an org fails there is no revision to keep: the
// request is decided by the org's fail_open setting, nothing is published,
// and no background worker starts.
func TestOrgReloadFirstBuildFailure(t *testing.T) {
	for _, failOpen := range []bool{false, true} {
		t.Run(fmt.Sprintf("fail_open=%t", failOpen), func(t *testing.T) {
			f := newRebuildFactory("", "1", -1)
			store := tenant.NewStore()
			cfg := reloadActionConfig("1", "block")
			cfg.Guardrails.FailOpen = failOpen
			store.Set("org", cfg)
			p := NewPlugin(nil, nil, f.build, nil, store)
			fastRebuilds(p, 3, time.Hour)

			rc := reloadRequest()
			defer rc.Release()
			res := p.ProcessRequest(context.Background(), rc)
			if failOpen {
				if res.Action != pipeline.Continue {
					t.Fatalf("fail_open request refused: %+v", res)
				}
				var logged bool
				for _, r := range rc.GuardrailResults {
					logged = logged || (r.Name == "alpha" && r.Action == "log")
				}
				if !logged {
					t.Fatalf("unbuilt check not recorded as admitted: %+v", rc.GuardrailResults)
				}
			} else {
				if res.Action == pipeline.Continue || res.Error == nil || res.Error.Code != "guardrail_unavailable" {
					t.Fatalf("fail-closed request not refused as unavailable: %+v", res)
				}
				if strings.Contains(res.Error.Message, "synthetic-credential-value") {
					t.Fatalf("refusal repeats config: %s", res.Error.Message)
				}
			}

			if p.publishedOrgSnapshot("org") != nil {
				t.Fatal("failed first build was published")
			}
			if slot := p.slotFor("org"); slot == nil || slot.rebuilding.Load() {
				t.Fatal("background worker started for an org with no published revision")
			}
		})
	}
}

func resolvedAction(t *testing.T, p *GuardrailPlugin, rc *models.RequestContext) string {
	t.Helper()
	merged, _, err := p.resolvePolicy(rc)
	if err != nil {
		t.Fatal(err)
	}
	if merged == nil {
		t.Fatal("no org policy resolved")
	}
	return merged.Overrides["alpha"].Action
}

// resolvePolicy reads the request's snapshot: a request admitted before a
// reload keeps its org policy, and one admitted after gets the new one.
func TestOrgReloadResolvePolicyKeepsTheRequestSnapshot(t *testing.T) {
	f := newRebuildFactory("", "", 0)
	store := tenant.NewStore()
	store.Set("org", reloadActionConfig("1", "warn"))
	p := NewPlugin(nil, nil, f.build, nil, store)

	before := reloadRequest()
	defer before.Release()
	if got := resolvedAction(t, p, before); got != "warn" {
		t.Fatalf("first revision action %q", got)
	}

	store.Set("org", reloadActionConfig("2", "block"))
	p.InvalidateDynamicCache("org")
	if got := resolvedAction(t, p, before); got != "warn" {
		t.Fatalf("request admitted before the reload resolved %q", got)
	}

	after := reloadRequest()
	defer after.Release()
	if got := resolvedAction(t, p, after); got != "block" {
		t.Fatalf("request admitted after the reload resolved %q", got)
	}
}

func realtimeGen(t *testing.T, bound *RealtimePolicy) string {
	t.Helper()
	rules := bound.rules[StagePre]
	if len(rules) != 1 {
		t.Fatalf("bound %d pre-stage rules, want 1", len(rules))
	}
	c, ok := rules[0].guardrail.(*reloadCheck)
	if !ok {
		t.Fatalf("bound rule is %T", rules[0].guardrail)
	}
	return c.gen
}

// A realtime session is bound to one revision. Its binding never changes, and
// once the org's guardrail config changes it refuses every later text unit
// (it is not rebound); a session bound after the reload gets the new revision.
func TestOrgReloadRealtimeSessionRefusedAfterRevisionChange(t *testing.T) {
	f := newRebuildFactory("", "", 0)
	store := tenant.NewStore()
	store.Set("org", reloadActionConfig("1", "warn"))
	p := NewPlugin(nil, nil, f.build, nil, store)

	first := reloadRequest()
	defer first.Release()
	bound, err := p.BindRealtime(first, RealtimeTextBoth)
	if err != nil {
		t.Fatalf("bind: %v", err)
	}
	if err := bound.Check(context.Background(), StagePre, "synthetic text"); err != nil {
		t.Fatalf("current session refused: %v", err)
	}

	store.Set("org", reloadActionConfig("2", "block"))
	p.InvalidateDynamicCache("org")

	if gen := realtimeGen(t, bound); gen != "1" || bound.Blocking(StagePre) {
		t.Fatalf("session bound before the reload changed: gen %q, blocking %v", gen, bound.Blocking(StagePre))
	}
	for range 2 {
		if err := bound.Check(context.Background(), StagePre, "synthetic text"); err == nil || err.Error() != "guardrail_unavailable" {
			t.Fatalf("session bound before the reload was not refused: %v", err)
		}
	}
	if err := bound.Current(); err == nil {
		t.Fatal("Current reports an outdated binding as current")
	}
	rebound, err := p.BindRealtime(first, RealtimeTextBoth)
	if err != nil {
		t.Fatalf("rebind: %v", err)
	}
	if gen := realtimeGen(t, rebound); gen != "1" {
		t.Fatalf("binding again on the same request took revision gen %q", gen)
	}

	next := reloadRequest()
	defer next.Release()
	fresh, err := p.BindRealtime(next, RealtimeTextBoth)
	if err != nil {
		t.Fatalf("bind after reload: %v", err)
	}
	if gen := realtimeGen(t, fresh); gen != "2" || !fresh.Blocking(StagePre) {
		t.Fatalf("session bound after the reload: gen %q, blocking %v", gen, fresh.Blocking(StagePre))
	}
	if err := fresh.Check(context.Background(), StagePre, "synthetic text"); err == nil || err.Error() != "realtime_guardrail_blocked" {
		t.Fatalf("session bound after the reload did not apply the new block action: %v", err)
	}
}

// A change to settings outside the guardrail section does not end a session;
// a session that bound no checks is refused once checks are added.
func TestOrgReloadRealtimeSessionFollowsOnlyGuardrailChanges(t *testing.T) {
	t.Run("unrelated change", func(t *testing.T) {
		f := newRebuildFactory("", "", 0)
		store := tenant.NewStore()
		store.Set("org", reloadActionConfig("1", "warn"))
		p := NewPlugin(nil, nil, f.build, nil, store)
		rc := reloadRequest()
		defer rc.Release()
		bound, err := p.BindRealtime(rc, RealtimeTextBoth)
		if err != nil {
			t.Fatalf("bind: %v", err)
		}
		same := reloadActionConfig("1", "warn")
		same.Providers = map[string]*tenant.ProviderConfig{"synthetic": {Enabled: true}}
		store.Set("org", same)
		p.InvalidateDynamicCache("org")
		for range 2 {
			if err := bound.Check(context.Background(), StagePre, "synthetic text"); err != nil {
				t.Fatalf("a provider change ended the session: %v", err)
			}
		}
	})
	t.Run("checks added to a session that bound none", func(t *testing.T) {
		f := newRebuildFactory("", "", 0)
		store := tenant.NewStore()
		store.Set("org", &tenant.OrgConfig{})
		p := NewPlugin(nil, nil, f.build, nil, store)
		rc := reloadRequest()
		defer rc.Release()
		bound, err := p.BindRealtime(rc, RealtimeTextBoth)
		if err != nil {
			t.Fatalf("bind: %v", err)
		}
		if bound.Has(StagePre) || bound.Has(StagePost) || bound.Current() != nil {
			t.Fatal("empty binding not current")
		}
		store.Set("org", reloadActionConfig("2", "block"))
		p.InvalidateDynamicCache("org")
		if err := bound.Current(); err == nil || err.Error() != "guardrail_unavailable" {
			t.Fatalf("session without checks kept running after checks were added: %v", err)
		}
	})
}

// A check whose first build failed is bound to a realtime session as on chat:
// a blocking one with fail_open off refuses the session before the dial
// (503 guardrail_unavailable); fail_open on, or a non-blocking action, admits
// the session without it.
func TestOrgReloadRealtimeFirstBuildFailure(t *testing.T) {
	for _, tc := range []struct {
		action   string
		failOpen bool
		refused  bool
	}{
		{"block", false, true},
		{"block", true, false},
		{"warn", false, false},
	} {
		t.Run(fmt.Sprintf("%s/fail_open=%t", tc.action, tc.failOpen), func(t *testing.T) {
			f := newRebuildFactory("", "1", -1)
			store := tenant.NewStore()
			cfg := reloadActionConfig("1", tc.action)
			cfg.Guardrails.FailOpen = tc.failOpen
			store.Set("org", cfg)
			p := NewPlugin(nil, nil, f.build, nil, store)
			fastRebuilds(p, 3, time.Hour)
			rc := reloadRequest()
			defer rc.Release()
			bound, err := p.BindRealtime(rc, RealtimeTextBoth)
			if tc.refused {
				if err == nil || err.Status != 503 || err.Code != "guardrail_unavailable" {
					t.Fatalf("session with an unbuilt blocking check was not refused before the dial: %+v", err)
				}
				if strings.Contains(err.Message, "synthetic-credential-value") {
					t.Fatalf("refusal repeats config: %s", err.Message)
				}
				return
			}
			if err != nil {
				t.Fatalf("admitted session refused: %+v", err)
			}
			if bound.Has(StagePre) || bound.Has(StagePost) {
				t.Fatal("an admitted unbuilt check was bound")
			}
		})
	}
}

// movedCheckConfigs returns two revisions of one org. In the first the
// blocking post-stage check guard is in key-a's policy; in the second it has
// moved to the org's own checks, beside any extra org checks.
func movedCheckConfigs(extra map[string]map[string]interface{}) (keyScoped, orgScoped *tenant.OrgConfig) {
	keyScoped = &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{{
		ID: "pol", Name: "pol", Mode: "enforce", KeyIDs: []string{"key-a"},
		Checks: map[string]*tenant.GuardrailCheck{
			"guard": {Enabled: true, Action: "block", Config: map[string]interface{}{"gen": "1", "stage": "post"}},
		},
	}}}}
	checks := map[string]*tenant.GuardrailCheck{
		"guard": {Enabled: true, Action: "block", Config: map[string]interface{}{"gen": "2", "stage": "post"}},
	}
	for name, cfg := range extra {
		checks[name] = &tenant.GuardrailCheck{Enabled: true, Action: "warn", Config: cfg}
	}
	return keyScoped, &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{Checks: checks}}
}

func startMovedCheckRequest(t *testing.T, p *GuardrailPlugin) *models.RequestContext {
	t.Helper()
	rc := keyTestContext("key-a")
	if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.Continue {
		rc.Release()
		t.Fatalf("pre stage refused: %+v", res)
	}
	return rc
}

// finishMovedCheckRequest runs the post stage and fails unless guard blocked
// it, from whichever scope the request's revision has it in.
func finishMovedCheckRequest(t *testing.T, p *GuardrailPlugin, rc *models.RequestContext, when string) {
	t.Helper()
	defer rc.Release()
	reloadRespond(rc)
	rc.Inspection.Complete(models.InspectionOutput, rc.Response)
	res := p.ProcessResponse(context.Background(), rc)
	if res.Action == pipeline.Continue || res.Error == nil || res.Error.Code != "content_blocked" {
		t.Fatalf("request %s: guard was absent: %+v", when, res)
	}
}

// A blocking check moved from a key policy to the org during a reload is
// never absent: org checks and key policies come from one revision for each
// request, so every request runs it in one scope or the other.
func TestOrgReloadCheckMovedFromKeyToOrgIsNeverAbsent(t *testing.T) {
	t.Run("swap", func(t *testing.T) {
		f := newReloadFactory("2")
		keyScoped, orgScoped := movedCheckConfigs(nil)
		store := tenant.NewStore()
		store.Set("org", keyScoped)
		p := NewPlugin(nil, nil, f.build, nil, store)
		done := fastRebuilds(p, 3, time.Hour)

		before := startMovedCheckRequest(t, p)

		store.Set("org", orgScoped)
		reloaded := make(chan struct{})
		go func() {
			defer close(reloaded)
			p.InvalidateDynamicCache("org")
		}()
		f.waitEntered(t)

		// While the new revision is being built, a new request is served the
		// published one, with guard in the key policy.
		during := startMovedCheckRequest(t, p)
		finishMovedCheckRequest(t, p, during, "during the build")

		close(f.release)
		select {
		case <-reloaded:
		case <-time.After(5 * time.Second):
			t.Fatal("reload did not finish")
		}
		waitRebuild(t, done)

		// Started before the swap, finished after it: its own revision.
		finishMovedCheckRequest(t, p, before, "spanning the swap")
		after := startMovedCheckRequest(t, p)
		finishMovedCheckRequest(t, p, after, "after the swap")
	})

	t.Run("failed build", func(t *testing.T) {
		f := newReloadFactory("")
		keyScoped, orgScoped := movedCheckConfigs(map[string]map[string]interface{}{"broken": {"fail": true}})
		store := tenant.NewStore()
		store.Set("org", keyScoped)
		p := NewPlugin(nil, nil, f.build, nil, store)
		done := fastRebuilds(p, 2, time.Hour)
		startMovedCheckRequest(t, p).Release()

		store.Set("org", orgScoped)
		p.InvalidateDynamicCache("org") // fails: the key-scoped revision keeps serving
		rc := startMovedCheckRequest(t, p)
		finishMovedCheckRequest(t, p, rc, "after a failed build")
		waitRebuild(t, done)
	})
}
