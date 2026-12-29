package guardrails

import (
	"bytes"
	"context"
	"encoding/json"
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
	if err := store.LoadBulk(map[string]*tenant.OrgConfig{"other": rebuildGen("x")}); err != nil {
		t.Fatalf("bulk load failed: %v", err)
	}
	p.InvalidateDynamicCache("org")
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
			cfg.Guardrails.FailOpen = kpBoolPtr(failOpen)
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
	if err := bound.Current(); err != nil {
		t.Fatalf("initial binding is not current: %v", err)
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
	// Binding again on the same request would bind its own, outdated
	// revision, so it is refused before any dial.
	rebound, err := p.BindRealtime(first, RealtimeTextBoth)
	if err == nil {
		if rebound == nil {
			t.Fatal("successful rebound returned no session")
		}
		if currentErr := rebound.Current(); currentErr != nil {
			t.Fatalf("successful rebound is not current: %v", currentErr)
		}
	}
	if err == nil || err.Status != 503 || err.Code != "guardrail_config_updating" {
		t.Fatalf("binding again on a request holding an outdated revision: %v %+v", rebound, err)
	}

	next := reloadRequest()
	defer next.Release()
	fresh, err := p.BindRealtime(next, RealtimeTextBoth)
	if err != nil {
		t.Fatalf("bind after reload: %v", err)
	}
	if err := fresh.Current(); err != nil {
		t.Fatalf("fresh binding is not current: %v", err)
	}
	if gen := realtimeGen(t, fresh); gen != "2" || !fresh.Blocking(StagePre) {
		t.Fatalf("session bound after the reload: gen %q, blocking %v", gen, fresh.Blocking(StagePre))
	}
	if err := fresh.Check(context.Background(), StagePre, "synthetic text"); err == nil || err.Error() != "realtime_guardrail_blocked" {
		t.Fatalf("session bound after the reload did not apply the new block action: %v", err)
	}
}

// Key policies come from the store only after a failed build. A complete
// snapshot that holds none, because the org had no config yet or its policies
// were cleared, is not overridden by a newer config that is not published.
func TestOrgReloadKeyPoliciesAreNotTakenFromTheStoreWithoutAFailedBuild(t *testing.T) {
	keyPolicy := &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{{
		ID: "pol", Name: "pol", Mode: "enforce", KeyIDs: []string{"key-a"},
		Checks: map[string]*tenant.GuardrailCheck{
			"guard": {Enabled: true, Action: "block", Config: map[string]interface{}{"gen": "1"}},
		},
	}}}}
	bindsFresh := func(t *testing.T, p *GuardrailPlugin) {
		t.Helper()
		rc := keyTestContext("key-a")
		defer rc.Release()
		bound, err := p.BindRealtime(rc, RealtimeTextBoth)
		if err != nil {
			t.Fatalf("bind on a new request: %+v", err)
		}
		if gen := realtimeGen(t, bound); gen != "1" {
			t.Fatalf("bound key-policy generation %q, want 1", gen)
		}
	}
	t.Run("empty", func(t *testing.T) {
		f := newRebuildFactory("", "", 0)
		store := tenant.NewStore()
		p := NewPlugin(nil, nil, f.build, nil, store)
		rc := keyTestContext("key-a")
		defer rc.Release()
		if snap := p.orgSnapshotFor(rc, "org"); snap == nil || snap.config != nil {
			t.Fatalf("initial snapshot = %+v, want empty snapshot", snap)
		}
		store.Set("org", keyPolicy)
		if p.SelectsKeyPolicies(rc) {
			t.Fatal("a request holding an empty snapshot took a policy from the store")
		}
		if bound, err := p.BindRealtime(rc, RealtimeTextBoth); err == nil || err.Code != "guardrail_config_updating" {
			t.Fatalf("binding on a request holding an outdated snapshot: %v %+v", bound, err)
		}
		bindsFresh(t, p)
	})
	t.Run("cleared", func(t *testing.T) {
		f := newRebuildFactory("", "", 0)
		store := tenant.NewStore()
		store.Set("org", keyPolicy)
		p := NewPlugin(nil, nil, f.build, nil, store)
		hold := make(chan struct{})
		defer close(hold)
		p.rebuildSleep = func(time.Duration) { <-hold }
		if err := p.ReloadOrg("org"); err != nil {
			t.Fatal(err)
		}
		store.Set("org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{}})
		p.InvalidateDynamicCache("org")
		store.Set("org", keyPolicy) // not published yet
		rc := keyTestContext("key-a")
		defer rc.Release()
		if p.SelectsKeyPolicies(rc) {
			t.Fatal("an unpublished policy replaced a cleared snapshot")
		}
		p.InvalidateDynamicCache("org")
		bindsFresh(t, p)
	})
}

// After a failed build the store's key policies apply, but only until the
// next rebuild starts or the store changes again: a pending rebuild keeps
// requests on the published revision, and one that fails too gives them the
// store's key policies again.
func TestOrgReloadPendingRebuildAfterFailureKeepsPublishedKeyPolicies(t *testing.T) {
	revision := func(gen string, broken bool) *tenant.OrgConfig {
		guardrails := &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{{
			ID: "pol", Name: "pol", Mode: "enforce", KeyIDs: []string{"key-a"},
			Checks: map[string]*tenant.GuardrailCheck{
				"guard": {Enabled: true, Action: "block", Config: map[string]interface{}{"gen": gen}},
			},
		}}}
		if broken {
			guardrails.Checks = map[string]*tenant.GuardrailCheck{
				"broken": {Enabled: true, Action: "warn", Config: map[string]interface{}{"fail": true}},
			}
		}
		return &tenant.OrgConfig{Guardrails: guardrails}
	}
	// Each build of the broken check reports that it started, then waits for
	// one value on release and fails. The key policy's check always builds.
	f := newReloadFactory("")
	started, release := make(chan struct{}, 8), make(chan struct{}, 1)
	build := func(name string, cfg map[string]interface{}) Guardrail {
		if name == "broken" {
			started <- struct{}{}
			<-release
		}
		return f.build(name, cfg)
	}
	store := tenant.NewStore()
	store.Set("org", revision("1", false))
	p := NewPlugin(nil, nil, build, nil, store)
	done := fastRebuilds(p, 1, time.Hour)
	// The background worker waits for one value on wake before it builds.
	wake := make(chan struct{}, 1)
	p.rebuildSleep = func(time.Duration) { <-wake }
	t.Cleanup(func() {
		close(wake)
		close(release)
	})
	waitStarted := func() {
		t.Helper()
		select {
		case <-started:
		case <-time.After(5 * time.Second):
			t.Fatal("build of the broken check did not start")
		}
	}
	serves := func(when, want string) {
		t.Helper()
		rc := keyTestContext("key-a")
		defer rc.Release()
		_, keyID, cfg := p.selectedConfig(rc)
		policies := cfg.KeyPoliciesFor(keyID)
		if len(policies) != 1 || policies[0].Checks["guard"].Config["gen"] != want {
			t.Fatalf("%s: selected key policies %+v, want generation %s", when, policies, want)
		}
		bound, err := p.BindRealtime(rc, RealtimeTextBoth)
		if err != nil {
			t.Fatalf("%s: bind: %+v", when, err)
		}
		if gen := realtimeGen(t, bound); gen != want {
			t.Fatalf("%s: bound key-policy generation %q, want %s", when, gen, want)
		}
	}
	if err := p.ReloadOrg("org"); err != nil {
		t.Fatal(err)
	}
	serves("published", "1")

	store.Set("org", revision("2", true))
	release <- struct{}{}
	p.InvalidateDynamicCache("org") // fails and starts the worker
	waitStarted()
	serves("after the failed build", "2")

	wake <- struct{}{}
	waitStarted()
	serves("while the rebuild is pending", "1")

	release <- struct{}{}
	waitRebuild(t, done)
	serves("after the rebuild failed too", "2")

	// The worker's round has ended, so nothing builds this change yet.
	store.Set("org", revision("3", true))
	serves("before the next change is built", "1")
	release <- struct{}{}
	p.InvalidateDynamicCache("org")
	waitStarted()
	serves("after the next change failed", "3")

	store.Set("org", revision("4", false))
	p.InvalidateDynamicCache("org")
	serves("after a complete build", "4")
}

// With nothing published there is no revision to stay on, so a failed first
// build leaves requests on the store's key policies.
func TestOrgReloadFailedFirstBuildUsesStoreKeyPolicies(t *testing.T) {
	f := newReloadFactory("")
	store := tenant.NewStore()
	store.Set("org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{
		Checks: map[string]*tenant.GuardrailCheck{
			"broken": {Enabled: true, Action: "warn", Config: map[string]interface{}{"fail": true}},
		},
		KeyPolicies: []*tenant.KeyGuardrailPolicy{{
			ID: "pol", Name: "pol", Mode: "enforce", KeyIDs: []string{"key-a"},
			Checks: map[string]*tenant.GuardrailCheck{
				"guard": {Enabled: true, Action: "block", Config: map[string]interface{}{"gen": "1"}},
			},
		}},
	}})
	p := NewPlugin(nil, nil, f.build, nil, store)
	rc := keyTestContext("key-a")
	defer rc.Release()
	bound, err := p.BindRealtime(rc, RealtimeTextBoth)
	if err != nil {
		t.Fatalf("bind: %+v", err)
	}
	if p.publishedOrgSnapshot("org") != nil {
		t.Fatal("a failed first build was published")
	}
	if gen := realtimeGen(t, bound); gen != "1" {
		t.Fatalf("bound key-policy generation %q, want 1", gen)
	}
}

func TestOrgReloadRealtimeKeepsMovedKeyCheckWhileOrgBuildIsPending(t *testing.T) {
	f := newReloadFactory("")
	keyScoped, orgScoped := movedCheckConfigs(nil)
	store := tenant.NewStore()
	store.Set("org", keyScoped)
	p := NewPlugin(nil, nil, f.build, nil, store)
	if err := p.ReloadOrg("org"); err != nil {
		t.Fatal(err)
	}
	store.Set("org", orgScoped)
	rc := keyTestContext("key-a")
	defer rc.Release()
	bound, err := p.BindRealtime(rc, RealtimeTextBoth)
	if err != nil {
		t.Fatalf("bind while org build is pending: %+v", err)
	}
	if len(bound.rules[StagePost]) != 1 {
		t.Fatalf("bound %d post-stage rules, want moved key check", len(bound.rules[StagePost]))
	}
	check, ok := bound.rules[StagePost][0].guardrail.(*reloadCheck)
	gen := ""
	if ok {
		gen = check.gen
	}
	if !ok || gen != "1" {
		t.Fatalf("bound moved key check = %T generation %q, want generation 1", bound.rules[StagePost][0].guardrail, gen)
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

// keyScopedConfig is an org with one warn org check, alpha, and a blocking
// Enforce policy on each of key-a (check guard, generation keyGen) and key-b
// (check other, generation otherGen).
func keyScopedConfig(keyGen, otherGen string) *tenant.OrgConfig {
	cfg := reloadActionConfig("1", "warn")
	cfg.Guardrails.KeyPolicies = []*tenant.KeyGuardrailPolicy{
		{ID: "pol-a", Name: "pol-a", Mode: "enforce", KeyIDs: []string{"key-a"}, Checks: map[string]*tenant.GuardrailCheck{
			"guard": {Enabled: true, Action: "block", Config: map[string]interface{}{"gen": keyGen}},
		}},
		{ID: "pol-b", Name: "pol-b", Mode: "enforce", KeyIDs: []string{"key-b"}, Checks: map[string]*tenant.GuardrailCheck{
			"other": {Enabled: true, Action: "block", Config: map[string]interface{}{"gen": otherGen}},
		}},
	}
	return cfg
}

// A realtime session ends only when a published revision changes what it
// binds from: another key's policy, a Monitor policy or a non-blocking check
// of its own key leave it running; a change to its key's blocking check or
// to an org check ends it.
func TestOrgReloadRealtimeSessionFollowsOnlyWhatItBinds(t *testing.T) {
	for _, tc := range []struct {
		name   string
		change func(cfg *tenant.OrgConfig)
		ends   bool
	}{
		{"another key's policy", func(cfg *tenant.OrgConfig) {
			cfg.Guardrails.KeyPolicies[1].Checks["other"].Config["gen"] = "2"
		}, false},
		{"a Monitor policy of its key", func(cfg *tenant.OrgConfig) {
			cfg.Guardrails.KeyPolicies = append(cfg.Guardrails.KeyPolicies, &tenant.KeyGuardrailPolicy{
				ID: "pol-m", Name: "pol-m", Mode: "monitor", KeyIDs: []string{"key-a"}, Checks: map[string]*tenant.GuardrailCheck{
					"watch": {Enabled: true, Action: "block", Config: map[string]interface{}{"gen": "m"}},
				},
			})
		}, false},
		{"a warn check of its key", func(cfg *tenant.OrgConfig) {
			cfg.Guardrails.KeyPolicies[0].Checks["note"] = &tenant.GuardrailCheck{Enabled: true, Action: "warn", Config: map[string]interface{}{"gen": "n"}}
		}, false},
		{"its key's blocking check", func(cfg *tenant.OrgConfig) {
			cfg.Guardrails.KeyPolicies[0].Checks["guard"].Config["gen"] = "2"
		}, true},
		{"an org check", func(cfg *tenant.OrgConfig) {
			cfg.Guardrails.Checks["alpha"].Action = "block"
		}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newRebuildFactory("", "", 0)
			store := tenant.NewStore()
			store.Set("org", keyScopedConfig("1", "1"))
			p := NewPlugin(nil, nil, f.build, nil, store)
			rc := keyTestContext("key-a")
			defer rc.Release()
			bound, err := p.BindRealtime(rc, RealtimeTextBoth)
			if err != nil {
				t.Fatalf("bind: %+v", err)
			}
			if len(bound.rules[StagePre]) != 2 {
				t.Fatalf("bound %d pre-stage rules, want alpha and guard", len(bound.rules[StagePre]))
			}

			changed := keyScopedConfig("1", "1")
			tc.change(changed)
			store.Set("org", changed)
			p.InvalidateDynamicCache("org")
			err2 := bound.Current()
			if tc.ends && (err2 == nil || err2.Error() != "guardrail_unavailable") {
				t.Fatalf("session kept running after a change to what it binds: %v", err2)
			}
			if !tc.ends && err2 != nil {
				t.Fatalf("session ended by a change to what it does not bind: %v", err2)
			}
		})
	}
}

// A realtime session keeps the published revision while a newer store
// config waits for its org checks to build. A session taken from a superseded
// snapshot is handled separately by TestOrgReloadRealtimeSessionRefusedAfterRevisionChange.
func TestOrgReloadRealtimeBindUsesPublishedRevisionWhileStoreIsNewer(t *testing.T) {
	boundCurrent := func(t *testing.T, p *GuardrailPlugin) *RealtimePolicy {
		t.Helper()
		rc := reloadRequest()
		defer rc.Release()
		bound, err := p.BindRealtime(rc, RealtimeTextBoth)
		if err != nil {
			t.Fatalf("bind while store is newer: %+v", err)
		}
		if err := bound.Current(); err != nil {
			t.Fatalf("successful binding is not current: %v", err)
		}
		return bound
	}
	t.Run("failed build", func(t *testing.T) {
		f := newRebuildFactory("", "2", -1)
		store := tenant.NewStore()
		store.Set("org", reloadActionConfig("1", "warn"))
		p := NewPlugin(nil, nil, f.build, nil, store)
		done := fastRebuilds(p, 2, time.Hour)
		if err := p.ReloadOrg("org"); err != nil {
			t.Fatal(err)
		}
		store.Set("org", reloadActionConfig("2", "block"))
		p.InvalidateDynamicCache("org")
		if gen := realtimeGen(t, boundCurrent(t, p)); gen != "1" {
			t.Fatalf("binding generation %q, want 1", gen)
		}
		waitRebuild(t, done)
		if got := servedGen(t, p); got != "gen-1" {
			t.Fatalf("chat not served the published revision: %q", got)
		}
		if gen := realtimeGen(t, boundCurrent(t, p)); gen != "1" {
			t.Fatalf("binding generation %q, want 1", gen)
		}
	})
	t.Run("pending publish", func(t *testing.T) {
		f := newRebuildFactory("", "", 0)
		store := tenant.NewStore()
		store.Set("org", reloadActionConfig("1", "warn"))
		p := NewPlugin(nil, nil, f.build, nil, store)
		done := fastRebuilds(p, 3, time.Hour)
		hold := make(chan struct{})
		p.rebuildSleep = func(time.Duration) { <-hold }
		if err := p.ReloadOrg("org"); err != nil {
			t.Fatal(err)
		}
		same := reloadActionConfig("1", "warn")
		same.Providers = map[string]*tenant.ProviderConfig{"synthetic": {Enabled: true}}
		store.Set("org", same)
		if gen := realtimeGen(t, boundCurrent(t, p)); gen != "1" {
			t.Fatalf("binding generation %q, want 1", gen)
		}
		store.Set("org", reloadActionConfig("2", "block"))
		if gen := realtimeGen(t, boundCurrent(t, p)); gen != "1" {
			t.Fatalf("binding generation %q, want 1", gen)
		}
		p.InvalidateDynamicCache("org")
		close(hold)
		waitRebuild(t, done)
		next := reloadRequest()
		defer next.Release()
		fresh, err := p.BindRealtime(next, RealtimeTextBoth)
		if err != nil {
			t.Fatalf("bind after publish: %+v", err)
		}
		if err := fresh.Current(); err != nil {
			t.Fatalf("fresh binding is not current: %v", err)
		}
		if gen := realtimeGen(t, fresh); gen != "2" {
			t.Fatalf("session bound after publish took gen %q", gen)
		}
	})
}

// bindRealtimeKeyPolicies binds the key's policies from the snapshot it is
// given, not from the store or the newest published revision.
func TestOrgReloadRealtimeKeyPoliciesBindFromTheGivenSnapshot(t *testing.T) {
	keyPolicyGen := func(gen string) *tenant.OrgConfig {
		return &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{{
			ID: "pol", Name: "pol", Mode: "enforce", KeyIDs: []string{"key-a"},
			Checks: map[string]*tenant.GuardrailCheck{
				"guard": {Enabled: true, Action: "block", Config: map[string]interface{}{"gen": gen}},
			},
		}}}}
	}
	f := newRebuildFactory("", "", 0)
	store := tenant.NewStore()
	store.Set("org", keyPolicyGen("1"))
	p := NewPlugin(nil, nil, f.build, nil, store)
	rc := keyTestContext("key-a")
	defer rc.Release()
	snap := p.orgSnapshotFor(rc, "org")

	store.Set("org", keyPolicyGen("2"))
	p.InvalidateDynamicCache("org")
	pinned := &RealtimePolicy{}
	if err := p.bindRealtimeKeyPolicies(pinned, rc, RealtimeTextBoth, snap, snap.guardrailConfig()); err != nil {
		t.Fatalf("bind: %+v", err)
	}
	if gen := realtimeGen(t, pinned); gen != "1" {
		t.Fatalf("key policies bound from gen %q, want the given snapshot's gen 1", gen)
	}

	next := keyTestContext("key-a")
	defer next.Release()
	fresh, err := p.BindRealtime(next, RealtimeTextBoth)
	if err != nil {
		t.Fatalf("bind after publish: %+v", err)
	}
	if gen := realtimeGen(t, fresh); gen != "2" {
		t.Fatalf("session bound after publish took gen %q", gen)
	}
}

// A config change during a background round restarts the round's count and
// backoff: the new config gets the full number of attempts.
func TestOrgReloadRebuildRoundRestartsOnConfigChange(t *testing.T) {
	failing := func(gen string) *tenant.OrgConfig {
		cfg := rebuildGen(gen)
		cfg.Guardrails.Checks["alpha"].Config["fail"] = true
		return cfg
	}
	f := newRebuildFactory("", "", 0)
	store := tenant.NewStore()
	store.Set("org", rebuildGen("1"))
	p := NewPlugin(nil, nil, f.build, nil, store)
	done := fastRebuilds(p, 3, time.Hour)
	// Each wait of the worker is reported and lasts until the test steps it.
	waits, step := make(chan time.Duration), make(chan struct{})
	p.rebuildSleep = func(d time.Duration) {
		waits <- d
		<-step
	}
	nextWait := func() time.Duration {
		t.Helper()
		select {
		case d := <-waits:
			return d
		case <-time.After(5 * time.Second):
			t.Fatal("background worker did not wait")
			return 0
		}
	}
	if err := p.ReloadOrg("org"); err != nil {
		t.Fatal(err)
	}

	store.Set("org", failing("2"))
	p.InvalidateDynamicCache("org") // fails and starts the worker
	var got []time.Duration
	got = append(got, nextWait())
	step <- struct{}{} // gen 2 fails once more
	got = append(got, nextWait())
	store.Set("org", failing("3")) // changes during the round
	step <- struct{}{}
	for range 2 {
		got = append(got, nextWait())
		step <- struct{}{}
	}
	waitRebuild(t, done)

	ms := time.Millisecond
	if want := []time.Duration{ms, 2 * ms, 2 * ms, 4 * ms}; fmt.Sprint(got) != fmt.Sprint(want) {
		t.Fatalf("worker waits %v, want %v (backoff restarted for the new config)", got, want)
	}
	if n := f.count("3"); n != 3 {
		t.Fatalf("changed config built %d times in the round, want 3 (a full count)", n)
	}
	if n := f.count("2"); n != 2 {
		t.Fatalf("first config built %d times, want 2 (the reload and one retry)", n)
	}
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
			cfg.Guardrails.FailOpen = kpBoolPtr(tc.failOpen)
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

type sameNameMovedCheck struct {
	name  string
	words []string
}

func (c *sameNameMovedCheck) Name() string { return c.name }
func (c *sameNameMovedCheck) Stage() Stage { return StagePre }
func (c *sameNameMovedCheck) Check(_ context.Context, input *CheckInput) *CheckResult {
	text := string(input.Request.Messages[0].Content)
	for _, word := range c.words {
		if strings.Contains(text, word) {
			return &CheckResult{Score: 0.7, Message: "matched " + word}
		}
	}
	return &CheckResult{Pass: true}
}

type sameNameMovedFactory struct {
	entered   chan struct{}
	release   chan struct{}
	enterOnce sync.Once
}

func newSameNameMovedFactory() *sameNameMovedFactory {
	return &sameNameMovedFactory{entered: make(chan struct{}), release: make(chan struct{})}
}

func (f *sameNameMovedFactory) build(name string, cfg map[string]interface{}) Guardrail {
	if cfg["fail"] == true {
		panic("synthetic build failure")
	}
	if cfg["hold"] == true {
		f.enterOnce.Do(func() { close(f.entered) })
		<-f.release
	}
	var words []string
	if raw, ok := cfg["words"].([]interface{}); ok {
		for _, item := range raw {
			if word, ok := item.(string); ok {
				words = append(words, word)
			}
		}
	}
	return &sameNameMovedCheck{name: name, words: words}
}

func sameNameMovedConfig(served, current *tenant.GuardrailCheck, build map[string]interface{}) (*tenant.OrgConfig, *tenant.OrgConfig) {
	keyPolicy := func(id string, check *tenant.GuardrailCheck) *tenant.KeyGuardrailPolicy {
		return &tenant.KeyGuardrailPolicy{ID: id, Name: id, Mode: "enforce", KeyIDs: []string{"key-a"}, Checks: map[string]*tenant.GuardrailCheck{"guard": check}}
	}
	servedConfig := &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{keyPolicy("served", served)}}}
	currentConfig := &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{
		Checks: map[string]*tenant.GuardrailCheck{
			"guard": {Enabled: true, Action: "log", Config: map[string]interface{}{"words": []interface{}{"absent"}}},
			"build": {Enabled: true, Action: "warn", Config: build},
		},
		KeyPolicies: []*tenant.KeyGuardrailPolicy{keyPolicy("current", current)},
	}}
	return servedConfig, currentConfig
}

func sameNameMovedRequest(t *testing.T) *models.RequestContext {
	t.Helper()
	rc := keyTestContext("key-a")
	rc.Request.Messages[0].Content = json.RawMessage(`"target"`)
	completeKeyTestContext(rc)
	return rc
}

func TestOrgReloadSameNameMovedChecksStayInChatAndRealtime(t *testing.T) {
	cases := []struct {
		name          string
		served, saved *tenant.GuardrailCheck
	}{
		{
			name:   "different config",
			served: &tenant.GuardrailCheck{Enabled: true, Action: "block", Config: map[string]interface{}{"words": []interface{}{"target"}}},
			saved:  &tenant.GuardrailCheck{Enabled: true, Action: "block", Config: map[string]interface{}{"words": []interface{}{"other"}}},
		},
		{
			name:   "weaker action",
			served: &tenant.GuardrailCheck{Enabled: true, Action: "block", Config: map[string]interface{}{"words": []interface{}{"target"}}},
			saved:  &tenant.GuardrailCheck{Enabled: true, Action: "warn", Config: map[string]interface{}{"words": []interface{}{"target"}}},
		},
		{
			name:   "narrower config",
			served: &tenant.GuardrailCheck{Enabled: true, Action: "block", Config: map[string]interface{}{"words": []interface{}{"target", "other"}}},
			saved:  &tenant.GuardrailCheck{Enabled: true, Action: "block", Config: map[string]interface{}{"words": []interface{}{"other"}}},
		},
		{
			name:   "different threshold",
			served: &tenant.GuardrailCheck{Enabled: true, Action: "block", ConfidenceThreshold: 0.5, Config: map[string]interface{}{"words": []interface{}{"target"}}},
			saved:  &tenant.GuardrailCheck{Enabled: true, Action: "block", ConfidenceThreshold: 0.9, Config: map[string]interface{}{"words": []interface{}{"target"}}},
		},
	}
	for _, tc := range cases {
		for _, state := range []string{"pending", "failed"} {
			for _, surface := range []string{"chat", "realtime"} {
				t.Run(tc.name+"/"+state+"/"+surface, func(t *testing.T) {
					factory := newSameNameMovedFactory()
					build := map[string]interface{}{"words": []interface{}{"absent"}}
					if state == "pending" {
						build["hold"] = true
					} else {
						build["fail"] = true
					}
					served, current := sameNameMovedConfig(tc.served, tc.saved, build)
					store := tenant.NewStore()
					store.Set("org", served)
					p := NewPlugin(nil, nil, factory.build, nil, store)
					done := fastRebuilds(p, 1, time.Hour)
					if err := p.ReloadOrg("org"); err != nil {
						t.Fatal(err)
					}

					store.Set("org", current)
					runSurface := func() {
						if surface == "chat" {
							rc := sameNameMovedRequest(t)
							defer rc.Release()
							res := p.ProcessRequest(context.Background(), rc)
							blocked := res.Error != nil && res.Error.Code == "content_blocked"
							if !blocked {
								t.Fatalf("chat lost the moved check: %+v", res)
							}
						} else {
							rc := sameNameMovedRequest(t)
							defer rc.Release()
							bound, err := p.BindRealtime(rc, RealtimeTextBoth)
							if err != nil {
								t.Fatalf("realtime bind: %+v", err)
							}
							checkErr := bound.Check(context.Background(), StagePre, "target")
							blocked := checkErr != nil && checkErr.Error() == "realtime_guardrail_blocked"
							if !blocked {
								t.Fatalf("realtime lost the moved check: %v", checkErr)
							}
						}
					}
					if state == "pending" {
						reloaded := make(chan struct{})
						go func() {
							defer close(reloaded)
							p.InvalidateDynamicCache("org")
						}()
						select {
						case <-factory.entered:
						case <-time.After(5 * time.Second):
							t.Fatal("org build did not enter its pending state")
						}
						runSurface()
						close(factory.release)
						select {
						case <-reloaded:
						case <-time.After(5 * time.Second):
							t.Fatal("org build did not finish")
						}
						waitRebuild(t, done)
					} else {
						p.InvalidateDynamicCache("org")
						runSurface()
						waitRebuild(t, done)
					}
				})
			}
		}
	}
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
// never absent: each request keeps its served org checks and selected key
// policies, so every request runs it in one scope or the other.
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
