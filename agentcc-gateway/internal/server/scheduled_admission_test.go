package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type scheduledBlock struct{ stage guardrails.Stage }

func (g scheduledBlock) Name() string            { return "scheduled-test-policy" }
func (g scheduledBlock) Stage() guardrails.Stage { return g.stage }
func (g scheduledBlock) Check(context.Context, *guardrails.CheckInput) *guardrails.CheckResult {
	return &guardrails.CheckResult{Pass: false, Score: 1}
}

func TestScheduledPolicyRefusalIsTerminal(t *testing.T) {
	for name, stage := range map[string]guardrails.Stage{"pre": guardrails.StagePre, "post": guardrails.StagePost} {
		t.Run(name, func(t *testing.T) {
			check := scheduledBlock{stage}
			checks := map[string]guardrails.Guardrail{check.Name(): check}
			ge := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second, Rules: []config.GuardrailRuleConfig{
				{Name: check.Name(), Stage: name, Mode: "sync", Action: "block", Threshold: .5},
			}}, checks)
			f := newScheduledExecutionFixture(t, nil, guardrails.NewPlugin(ge, checks, nil, nil, nil))
			id := f.submit(t, scheduledCreator, time.Second)
			f.wait(t)
			job, err := f.srv.handlers.scheduledStore.Get(id)
			wantCalls := int32(0)
			if stage == guardrails.StagePost {
				wantCalls = 1
			}
			if err != nil || job.Status != scheduled.StatusFailed || job.Response != nil || job.Attempts != 1 || f.calls.Load() != wantCalls {
				t.Fatal("policy refusal released a result or did not stop after the first attempt")
			}
		})
	}
}

// scheduledOutage is a pre-stage guardrail that cannot run on its first
// failures checks and passes every check after them.
type scheduledOutage struct {
	failures int32
	checked  atomic.Int32
}

func (*scheduledOutage) Name() string            { return "scheduled-test-outage" }
func (*scheduledOutage) Stage() guardrails.Stage { return guardrails.StagePre }
func (g *scheduledOutage) Check(context.Context, *guardrails.CheckInput) *guardrails.CheckResult {
	if g.checked.Add(1) <= g.failures {
		return &guardrails.CheckResult{Err: errors.New("synthetic guardrail outage")}
	}
	return &guardrails.CheckResult{Pass: true}
}

// newScheduledOutageFixture is a gateway whose only guardrail is check, a
// blocking pre-stage rule that fails closed when check cannot run.
func newScheduledOutageFixture(t *testing.T, check *scheduledOutage) *scheduledExecutionFixture {
	t.Helper()
	checks := map[string]guardrails.Guardrail{check.Name(): check}
	ge := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second, Rules: []config.GuardrailRuleConfig{
		{Name: check.Name(), Stage: "pre", Mode: "sync", Action: "block", Threshold: .5},
	}}, checks)
	return newScheduledExecutionFixture(t, nil, guardrails.NewPlugin(ge, checks, nil, nil, nil))
}

// A blocking guardrail that cannot run before any provider call (fail closed)
// refuses the attempt as unavailable, but nothing was sent: the job is retried
// and completes on its second attempt with exactly one provider call.
func TestScheduledPreDispatchGuardrailOutageIsRetried(t *testing.T) {
	check := &scheduledOutage{failures: 1}
	f := newScheduledOutageFixture(t, check)
	id := f.submit(t, scheduledCreator, time.Second)
	f.wait(t)
	job, err := f.srv.handlers.scheduledStore.Get(id)
	if err != nil {
		t.Fatal(err)
	}
	if check.checked.Load() < 2 {
		t.Fatalf("the guardrail ran %d times; the outage was not followed by a retry", check.checked.Load())
	}
	if job.Status != scheduled.StatusCompleted || job.Attempts != 2 || job.Response == nil {
		t.Fatalf("status %q, error %q, attempts %d; want completion on the second attempt", job.Status, job.Error, job.Attempts)
	}
	if n := f.calls.Load(); n != 1 {
		t.Fatalf("upstream calls %d, want exactly 1", n)
	}
}

// While the same guardrail stays unavailable, every attempt is refused before
// any provider call and none ends the job early: the job fails only once all
// its attempts, more than one, are used, with the retryable 503 as its error
// rather than a refusal, and no provider call.
func TestScheduledPreDispatchGuardrailOutageUsesEveryAttempt(t *testing.T) {
	f := newScheduledOutageFixture(t, &scheduledOutage{failures: 1 << 30})
	id := f.submit(t, scheduledCreator, time.Second)
	f.wait(t)
	job, err := f.srv.handlers.scheduledStore.Get(id)
	if err != nil {
		t.Fatal(err)
	}
	if job.MaxAttempts < 2 {
		t.Fatalf("max attempts %d leaves no room for a retry; the test would prove nothing", job.MaxAttempts)
	}
	if job.Status != scheduled.StatusFailed || job.Attempts != job.MaxAttempts || job.Response != nil {
		t.Fatalf("status %q, error %q, attempts %d of %d; want failed after every attempt", job.Status, job.Error, job.Attempts, job.MaxAttempts)
	}
	if want := "scheduled completion failed with status 503"; job.Error != want {
		t.Fatalf("stored error %q, want %q", job.Error, want)
	}
	if n := f.calls.Load(); n != 0 {
		t.Fatalf("upstream calls %d, want none", n)
	}
}

func TestKeyedScheduledJobRequiresAuthenticatedPipeline(t *testing.T) {
	f := newScheduledExecutionFixture(t, nil)
	id := f.submit(t, scheduledCreator, time.Hour)
	job, err := f.srv.handlers.scheduledStore.Get(id)
	if err != nil {
		t.Fatal(err)
	}
	f.srv.handlers.engine = pipeline.NewEngine(f.observer)
	if _, err := f.srv.executeScheduled(job); err != scheduled.ErrNotAuthorized || f.calls.Load() != 0 {
		t.Fatal("keyed job dispatched without the key gate")
	}
}

const scheduledSelectedKey = "sk-agentcc-scheduled-selected"

// scheduledSelectedPolicyFixture is a gateway with scheduled completions on
// whose only key, key_1, is an internal key of org-sched. The organization
// selects no guardrail policy until a test sets one in store; the guardrail
// plugin and the handlers read the same store. The provider counts its calls.
type scheduledSelectedPolicyFixture struct {
	srv   *Server
	store *tenant.Store
	done  scheduledNotification
	calls atomic.Int32
}

func newScheduledSelectedPolicyFixture(t *testing.T) *scheduledSelectedPolicyFixture {
	t.Helper()
	f := &scheduledSelectedPolicyFixture{store: tenant.NewStore(), done: make(scheduledNotification, 4)}
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		f.calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		w.Write(textViewR4Reply("safe reply"))
	}))
	t.Cleanup(up.Close)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "selected", Key: scheduledSelectedKey, Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-sched"}},
	}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "openai", Models: []string{"gpt-5.5"}}
	cfg.Guardrails = config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second}
	cfg.Routing.Scheduled.Enabled = true
	cfg.Routing.Scheduled.WorkerCount = 1
	cfg.Routing.Scheduled.RetryAttempts = 3
	cfg.Routing.Scheduled.RetryBackoff = time.Millisecond
	f.store.Set("org-sched", &tenant.OrgConfig{})
	static := map[string]guardrails.Guardrail{}
	engine := guardrails.NewEngine(cfg.Guardrails, static)
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	plugin := guardrails.NewPlugin(engine, static, textViewR4Factory, nil, f.store)
	f.store.SetOnChange(plugin.InvalidateDynamicCache)
	plugins := pipeline.NewEngine(authplugin.New(keys, true), plugin)
	f.srv = New(cfg, "", registry, plugins, keys, engine, nil, nil, testModelDBPtr(), f.store, nil)
	f.srv.ready.Store(true)
	f.srv.scheduler.SetWebhookClient(&http.Client{Transport: f.done})
	t.Cleanup(func() {
		f.srv.scheduler.Stop()
		_ = f.srv.Shutdown(context.Background())
	})
	return f
}

// submit stores, as key_1, a job due in an hour whose single user message has
// content (JSON), and returns its id.
func (f *scheduledSelectedPolicyFixture) submit(t *testing.T, content string) string {
	t.Helper()
	body := fmt.Sprintf(`{"delay":"1h","webhook_url":"https://example.invalid/done","request":{"model":"gpt-5.5","messages":[{"role":"user","content":%s}]}}`, content)
	r := httptest.NewRequest(http.MethodPost, "/v1/scheduled", strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", "Bearer "+scheduledSelectedKey)
	w := httptest.NewRecorder()
	f.srv.httpServer.Handler.ServeHTTP(w, r)
	if w.Code != http.StatusCreated {
		t.Fatalf("submit returned %d", w.Code)
	}
	var j scheduled.ScheduledJob
	if err := json.Unmarshal(w.Body.Bytes(), &j); err != nil || j.ID == "" {
		t.Fatal("missing scheduled job id")
	}
	return j.ID
}

// A job is submitted, and only then, before it is due, does its organization
// select a blocking input policy for the job's own key. The worker runs the
// job against that policy: a message the policy cannot fully inspect (a
// thinking part), or one it blocks, is refused by policy on the first attempt
// with no provider call; a message it can inspect and passes completes with
// one call, so the policy, the key binding and the provider are all live in
// this fixture.
func TestScheduledJobRunsAgainstAPolicySelectedForItsKey(t *testing.T) {
	topic := map[string]interface{}{"forbidden_topics": []interface{}{map[string]interface{}{"name": "synthetic-topic", "keywords": []interface{}{"restricted"}}}}
	for _, tc := range []struct {
		name, content string
		refused       bool
	}{
		{name: "not fully inspectable", content: `[{"type":"thinking","thinking":"synthetic"}]`, refused: true},
		{name: "blocked", content: `"restricted"`, refused: true},
		{name: "supported control", content: `"hello"`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduledSelectedPolicyFixture(t)
			id := f.submit(t, tc.content)
			org := &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{
				KeyPolicies: []*tenant.KeyGuardrailPolicy{runtimePolicy("topic-restriction", "enforce", "block", true, topic)},
			}}
			f.store.MergeBulk(map[string]*tenant.OrgConfig{"org-sched": org}, map[string]struct{}{"org-sched": {}})
			store := f.srv.handlers.scheduledStore
			stored, err := store.Get(id)
			if err != nil {
				t.Fatal(err)
			}
			due := *stored
			due.ScheduledAt = time.Now()
			if err := store.Update(&due); err != nil {
				t.Fatal(err)
			}
			select {
			case <-f.done:
			case <-time.After(10 * time.Second):
				t.Fatal("scheduler did not publish a terminal outcome")
			}
			job, err := store.Get(id)
			if err != nil {
				t.Fatal(err)
			}
			if !tc.refused {
				if job.Status != scheduled.StatusCompleted || job.Attempts != 1 || f.calls.Load() != 1 {
					t.Fatalf("status %q, error %q, attempts %d, upstream calls %d; want completion on attempt 1 with one call", job.Status, job.Error, job.Attempts, f.calls.Load())
				}
				return
			}
			if job.Status != scheduled.StatusFailed || job.Error != scheduled.ErrRefusedByPolicy.Error() || job.Attempts != 1 || job.Response != nil {
				t.Fatalf("status %q, error %q, attempts %d; want failed, refused by policy, 1 attempt", job.Status, job.Error, job.Attempts)
			}
			if n := f.calls.Load(); n != 0 {
				t.Fatalf("upstream calls %d, want none", n)
			}
		})
	}
}
