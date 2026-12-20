package guardrails

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// reloadCheck reports the config generation that built it, so a test can see
// which revision's checker ran.
type reloadCheck struct {
	name  string
	gen   string
	stage Stage
}

func (c *reloadCheck) Name() string { return c.name }
func (c *reloadCheck) Stage() Stage { return c.stage }
func (c *reloadCheck) Check(context.Context, *CheckInput) *CheckResult {
	return &CheckResult{Score: 1, Message: "gen-" + c.gen}
}

// reloadFactory builds reloadChecks. A config with "fail" panics, echoing its
// config; a build of generation holdGen waits until release is closed.
type reloadFactory struct {
	holdGen   string
	entered   chan struct{} // closed when the first held build starts
	release   chan struct{}
	enterOnce sync.Once
}

func newReloadFactory(holdGen string) *reloadFactory {
	return &reloadFactory{holdGen: holdGen, entered: make(chan struct{}), release: make(chan struct{})}
}

func (f *reloadFactory) build(name string, cfg map[string]interface{}) Guardrail {
	if fail, _ := cfg["fail"].(bool); fail {
		panic(fmt.Sprintf("synthetic build failure: %v", cfg))
	}
	gen, _ := cfg["gen"].(string)
	if f.holdGen != "" && gen == f.holdGen {
		f.enterOnce.Do(func() { close(f.entered) })
		<-f.release
	}
	stage := StagePre
	if s, _ := cfg["stage"].(string); s == "post" {
		stage = StagePost
	}
	return &reloadCheck{name: name, gen: gen, stage: stage}
}

func (f *reloadFactory) waitEntered(t *testing.T) {
	t.Helper()
	select {
	case <-f.entered:
	case <-time.After(5 * time.Second):
		close(f.release)
		t.Fatal("held build did not start")
	}
}

// reloadOrgConfig is an org config whose checks warn, each built from the
// given factory config.
func reloadOrgConfig(checks map[string]map[string]interface{}) *tenant.OrgConfig {
	gc := &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{}}
	for name, cfg := range checks {
		gc.Checks[name] = &tenant.GuardrailCheck{Enabled: true, Action: "warn", Config: cfg}
	}
	return &tenant.OrgConfig{Guardrails: gc}
}

func reloadGen(gen string) *tenant.OrgConfig {
	return reloadOrgConfig(map[string]map[string]interface{}{
		"input":  {"gen": gen},
		"output": {"gen": gen, "stage": "post"},
	})
}

func reloadRequest() *models.RequestContext {
	rc := models.AcquireRequestContext()
	rc.Metadata["org_id"] = "org"
	rc.Request = &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"synthetic text"`)}}}
	return rc
}

func reloadRespond(rc *models.RequestContext) {
	rc.Response = &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: json.RawMessage(`"synthetic output"`)}}}}
}

// ranGens maps each org check that ran for rc to the generation that built it.
func ranGens(rc *models.RequestContext) map[string]string {
	out := map[string]string{}
	for _, r := range rc.GuardrailResults {
		out[r.Name] = r.Message
	}
	return out
}

func runReloadRequest(t *testing.T, p *GuardrailPlugin, rc *models.RequestContext) {
	t.Helper()
	if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.Continue {
		t.Fatalf("request refused: %+v", res)
	}
}

func TestOrgReloadBuildFailureKeepsPreviousRevision(t *testing.T) {
	f := newReloadFactory("")
	store := tenant.NewStore()
	store.Set("org", reloadOrgConfig(map[string]map[string]interface{}{"alpha": {"gen": "1"}}))
	p := NewPlugin(nil, nil, f.build, nil, store)
	// The failed build is retried in the background; keep that round short
	// and let it end before the test does.
	done := fastRebuilds(p, 2, time.Hour)

	rc := reloadRequest()
	runReloadRequest(t, p, rc)
	if got := ranGens(rc); got["alpha"] != "gen-1" {
		t.Fatalf("first revision not serving: %v", got)
	}
	rc.Release()
	before := p.publishedOrgSnapshot("org")
	if before == nil {
		t.Fatal("no snapshot published")
	}

	// The new config changes alpha and adds a check whose factory fails.
	store.Set("org", reloadOrgConfig(map[string]map[string]interface{}{
		"alpha": {"gen": "2"},
		"beta":  {"gen": "2", "fail": true, "api_key": "synthetic-credential-value"},
	}))
	p.InvalidateDynamicCache("org") // the production change callback logs the failure
	if after := p.publishedOrgSnapshot("org"); after != before {
		t.Fatalf("change callback published a failed build over revision %d", before.revision)
	}
	err := p.ReloadOrg("org")
	if err == nil || !strings.Contains(err.Error(), "beta") {
		t.Fatalf("build failure not reported: %v", err)
	}
	if strings.Contains(err.Error(), "synthetic-credential-value") {
		t.Fatalf("failure report repeats config: %v", err)
	}
	if after := p.publishedOrgSnapshot("org"); after != before {
		t.Fatalf("failed build replaced revision %d", before.revision)
	}

	rc = reloadRequest()
	defer rc.Release()
	runReloadRequest(t, p, rc)
	if got := ranGens(rc); len(got) != 1 || got["alpha"] != "gen-1" {
		t.Fatalf("old checkers not serving after failed reload: %v", got)
	}
	waitRebuild(t, done)
	if after := p.publishedOrgSnapshot("org"); after != before {
		t.Fatalf("background retry published a failed build over revision %d", before.revision)
	}
}

func TestOrgReloadRequestKeepsItsSnapshotAcrossTheSwap(t *testing.T) {
	f := newReloadFactory("2")
	store := tenant.NewStore()
	store.Set("org", reloadGen("1"))
	p := NewPlugin(nil, nil, f.build, nil, store)

	// Admitted before the reload, on the first revision.
	started := reloadRequest()
	defer started.Release()
	runReloadRequest(t, p, started)

	store.Set("org", reloadGen("2"))
	reloaded := make(chan struct{})
	go func() {
		defer close(reloaded)
		p.InvalidateDynamicCache("org")
	}()
	f.waitEntered(t)

	// While the new build is held, a new request is served the published
	// revision without waiting for the build.
	during := make(chan map[string]string, 1)
	go func() {
		rc := reloadRequest()
		defer rc.Release()
		p.ProcessRequest(context.Background(), rc)
		during <- ranGens(rc)
	}()
	select {
	case got := <-during:
		if got["input"] != "gen-1" {
			close(f.release)
			t.Fatalf("request during the build did not use the published revision: %v", got)
		}
	case <-time.After(5 * time.Second):
		close(f.release)
		t.Fatal("request waited for an unpublished build")
	}

	close(f.release)
	select {
	case <-reloaded:
	case <-time.After(5 * time.Second):
		t.Fatal("reload did not finish")
	}

	// The request admitted before the swap finishes on its own revision.
	reloadRespond(started)
	if res := p.ProcessResponse(context.Background(), started); res.Action != pipeline.Continue {
		t.Fatalf("response refused: %+v", res)
	}
	if got := ranGens(started); got["input"] != "gen-1" || got["output"] != "gen-1" {
		t.Fatalf("request mixed revisions: %v", got)
	}

	// A request started after the swap uses the new revision throughout.
	after := reloadRequest()
	defer after.Release()
	runReloadRequest(t, p, after)
	reloadRespond(after)
	if res := p.ProcessResponse(context.Background(), after); res.Action != pipeline.Continue {
		t.Fatalf("response refused: %+v", res)
	}
	if got := ranGens(after); got["input"] != "gen-2" || got["output"] != "gen-2" {
		t.Fatalf("new request not on the new revision: %v", got)
	}
}

func TestOrgReloadOlderBuildCannotReplaceNewerRevision(t *testing.T) {
	f := newReloadFactory("2")
	store := tenant.NewStore()
	store.Set("org", reloadGen("1"))
	p := NewPlugin(nil, nil, f.build, nil, store)
	if err := p.ReloadOrg("org"); err != nil {
		t.Fatal(err)
	}

	// The older reload takes its revision and config, then is held.
	store.Set("org", reloadGen("2"))
	older := make(chan error, 1)
	go func() { older <- p.ReloadOrg("org") }()
	f.waitEntered(t)

	// The newer reload finishes first.
	store.Set("org", reloadGen("3"))
	if err := p.ReloadOrg("org"); err != nil {
		close(f.release)
		t.Fatal(err)
	}
	newer := p.publishedOrgSnapshot("org")

	close(f.release)
	select {
	case err := <-older:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("older reload did not finish")
	}
	if final := p.publishedOrgSnapshot("org"); final != newer {
		t.Fatalf("older build replaced revision %d with %d", newer.revision, final.revision)
	}

	rc := reloadRequest()
	defer rc.Release()
	runReloadRequest(t, p, rc)
	if got := ranGens(rc); got["input"] != "gen-3" {
		t.Fatalf("not serving the newest revision: %v", got)
	}
}

func TestOrgReloadPublishesNoStaleCheckerUnderNewRevision(t *testing.T) {
	f := newReloadFactory("1")
	store := tenant.NewStore()
	store.Set("org", reloadOrgConfig(map[string]map[string]interface{}{
		"alpha": {"gen": "1"},
		"beta":  {"gen": "1"},
	}))
	p := NewPlugin(nil, nil, f.build, nil, store)

	// A first request starts building the first config's checkers and is held.
	first := make(chan struct{})
	go func() {
		defer close(first)
		rc := reloadRequest()
		defer rc.Release()
		p.ProcessRequest(context.Background(), rc)
	}()
	f.waitEntered(t)

	// The config changes, and the change callback runs while that build is held.
	next := reloadOrgConfig(map[string]map[string]interface{}{
		"alpha": {"gen": "2"},
		"beta":  {"gen": "2"},
	})
	store.Set("org", next)
	p.InvalidateDynamicCache("org")
	close(f.release)
	select {
	case <-first:
	case <-time.After(5 * time.Second):
		t.Fatal("first request did not finish")
	}

	snap := p.publishedOrgSnapshot("org")
	if snap == nil || snap.config != next {
		t.Fatal("published snapshot is not the current config")
	}
	for name, g := range snap.checks {
		if c, ok := g.(*reloadCheck); !ok || c.gen != "2" {
			t.Fatalf("revision %d serves %q built from an older config: %+v", snap.revision, name, g)
		}
	}

	rc := reloadRequest()
	defer rc.Release()
	runReloadRequest(t, p, rc)
	if got := ranGens(rc); len(got) != 2 || got["alpha"] != "gen-2" || got["beta"] != "gen-2" {
		t.Fatalf("stale checker served under the new revision: %v", got)
	}
}
