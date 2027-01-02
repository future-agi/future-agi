package policy

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func bptr(b bool) *bool { return &b }

func TestCompileAndEvalExpr(t *testing.T) {
	ctx := EvalContext{
		Args: map[string]any{
			"to":         "external@competitor.com",
			"amount":     json.Number("2500"),
			"tags":       []any{"finance", "urgent"},
			"nested":     map[string]any{"url": "https://api.acme.com/v1/export"},
			"recipients": []any{"alice@acme.com", "bob@outside.org"},
		},
		Tool:   "gmail__send_email",
		Server: "gmail",
		Env:    "prod",
	}

	cases := []struct {
		expr string
		want bool
	}{
		{`!args.to.endsWith("@acme.com")`, true},
		{`args.to.endsWith("@competitor.com") && env == "prod"`, true},
		{`args.amount > 1000 && args.amount <= 5000`, true},
		{`args.amount < 100`, false},
		{`"urgent" in args.tags`, true},
		{`args.tags.includes("finance") && len(args.tags) == 2`, true},
		{`args.nested.url.startsWith("https://api.acme.com/")`, true},
		{`args.recipients[1].endsWith("@outside.org")`, true},
		{`args.to matches "*@competitor.*"`, true},
		{`!("missing" in args)`, true},
		{`args.to.toLowerCase().contains("competitor")`, true},
	}
	for _, tc := range cases {
		compiled, err := CompileExpr(tc.expr)
		if err != nil {
			t.Fatalf("CompileExpr(%q) error: %v", tc.expr, err)
		}
		got, err := compiled.Eval(ctx)
		if err != nil {
			t.Fatalf("Eval(%q) error: %v", tc.expr, err)
		}
		if got != tc.want {
			t.Errorf("Eval(%q) = %v, want %v", tc.expr, got, tc.want)
		}
	}

	// ReDoS / complexity bounds: deeply nested parens or huge expressions rejected.
	if _, err := CompileExpr(strings.Repeat("(", 64) + "true" + strings.Repeat(")", 64)); err == nil {
		t.Fatal("expected complexity error for deeply nested expression")
	}
	if _, err := CompileExpr(strings.Repeat("a", maxExprLen+1)); err == nil {
		t.Fatal("expected length error for oversized expression")
	}
	// Polynomial worst-case glob matching under adversarial stars completes instantly.
	if MatchGlob(strings.Repeat("*a", 40)+"b", strings.Repeat("a", 200)) {
		t.Fatal("adversarial glob should not match")
	}
	// P2: Oversized glob pattern/input caps fail safely.
	if MatchGlob(strings.Repeat("a", maxGlobPatternLen+1), "a") {
		t.Fatal("oversized glob pattern must not match")
	}
	if MatchGlob("*", strings.Repeat("a", maxGlobInputLen+1)) {
		t.Fatal("oversized glob input must not match")
	}
}

func TestExpr_FailClosedOnMissingFieldAndTypeMismatch(t *testing.T) {
	// P1-8: Missing fields and incomparable types must return explicit evaluation
	// errors so deny/approve rules fail closed (match) and allow rules fail closed
	// (do not match).
	eval := NewEvaluator(nil)

	t.Run("string amount vs numeric threshold fails closed", func(t *testing.T) {
		c, err := CompileExpr(`args.amount > 1000`)
		if err != nil {
			t.Fatalf("CompileExpr: %v", err)
		}
		_, err = c.Eval(EvalContext{Args: map[string]any{"amount": "5000"}})
		if !errors.Is(err, errTypeMismatch) {
			t.Fatalf("Eval(string > number) err = %v, want errTypeMismatch", err)
		}

		orgCfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
			Policy: &tenant.MCPPolicyConfig{
				Rules: []*tenant.MCPPolicyRule{{
					ID:     "approve-high-amount",
					Match:  &tenant.MCPPolicyMatch{Tools: []string{"stripe/*"}},
					When:   `args.amount > 1000`,
					Action: "approve",
					Reason: "high transfer",
				}},
			},
		}}
		cc := &mcp.CallContext{
			Principal: mcp.Principal{OrgID: "org-1"},
			Upstream:  mcp.UpstreamRef{ServerID: "stripe"},
			Tool:      mcp.ToolRef{ExposedName: "stripe__transfer", UpstreamName: "transfer"},
			Args:      json.RawMessage(`{"amount":"5000"}`),
			OrgConfig: orgCfg,
		}
		if dec := eval.Evaluate(cc); dec.Effect != mcp.PolicyApprove || dec.RuleID != "approve-high-amount" {
			t.Fatalf("string amount bypass check = %+v, want approve/approve-high-amount", dec)
		}
	})

	t.Run("missing field fails closed for both allow and deny", func(t *testing.T) {
		c, err := CompileExpr(`args.env != "prod"`)
		if err != nil {
			t.Fatalf("CompileExpr: %v", err)
		}
		if _, err := c.Eval(EvalContext{Args: map[string]any{}}); !errors.Is(err, errMissingField) {
			t.Fatalf("Eval(missing field) err = %v, want errMissingField", err)
		}

		// allow when args.env != "prod" with missing env MUST NOT allow (falls through to deny).
		orgAllow := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
			Policy: &tenant.MCPPolicyConfig{
				Rules: []*tenant.MCPPolicyRule{
					{
						ID:     "allow-nonprod",
						Match:  &tenant.MCPPolicyMatch{Tools: []string{"db/*"}},
						When:   `args.env != "prod"`,
						Action: "allow",
						Reason: "non-prod ok",
					},
					{
						ID:     "deny-fallback",
						Match:  &tenant.MCPPolicyMatch{Tools: []string{"db/*"}},
						Action: "deny",
						Reason: "default deny",
					},
				},
			},
		}}
		cc := &mcp.CallContext{
			Principal: mcp.Principal{OrgID: "org-1"},
			Upstream:  mcp.UpstreamRef{ServerID: "db"},
			Tool:      mcp.ToolRef{ExposedName: "db__query", UpstreamName: "query"},
			Args:      json.RawMessage(`{}`),
			OrgConfig: orgAllow,
		}
		if dec := eval.Evaluate(cc); dec.Effect != mcp.PolicyDeny || dec.RuleID != "deny-fallback" {
			t.Fatalf("missing field on allow rule = %+v, want deny/deny-fallback", dec)
		}

		// deny when args.env != "prod" with missing env MUST deny (fail closed).
		orgDeny := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
			Policy: &tenant.MCPPolicyConfig{
				Rules: []*tenant.MCPPolicyRule{{
					ID:     "deny-nonprod",
					Match:  &tenant.MCPPolicyMatch{Tools: []string{"db/*"}},
					When:   `args.env != "prod"`,
					Action: "deny",
					Reason: "deny on error",
				}},
			},
		}}
		cc2 := &mcp.CallContext{
			Principal: mcp.Principal{OrgID: "org-1"},
			Upstream:  mcp.UpstreamRef{ServerID: "db"},
			Tool:      mcp.ToolRef{ExposedName: "db__query", UpstreamName: "query"},
			Args:      json.RawMessage(`{}`),
			OrgConfig: orgDeny,
		}
		if dec := eval.Evaluate(cc2); dec.Effect != mcp.PolicyDeny || dec.RuleID != "deny-nonprod" {
			t.Fatalf("missing field on deny rule = %+v, want deny/deny-nonprod", dec)
		}
	})
}

func TestEvaluator_RulesShadowWhenAndDefaultTier(t *testing.T) {
	eval := NewEvaluator(nil)

	orgCfg := &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Servers: map[string]*tenant.MCPServerOrgConfig{
				"docs": {URL: "https://docs.example", TrustedAnnotations: bptr(true)},
				"evil": {URL: "https://evil.example", TrustedAnnotations: bptr(false)},
				"prod": {URL: "https://prod.example", Labels: []string{"env:production"}},
			},
			Policy: &tenant.MCPPolicyConfig{
				Rules: []*tenant.MCPPolicyRule{
					{
						ID:     "shadow-audit-external",
						Match:  &tenant.MCPPolicyMatch{Tools: []string{"gmail/*"}},
						When:   `!args.to.endsWith("@acme.com")`,
						Action: "deny",
						Reason: "audit external recipients",
						Shadow: bptr(true),
					},
					{
						ID:     "deny-external-send",
						Match:  &tenant.MCPPolicyMatch{Tools: []string{"gmail/send_*"}, Env: []string{"prod"}},
						When:   `!args.to.endsWith("@acme.com")`,
						Action: "deny",
						Reason: "cannot email external recipients in prod",
					},
					{
						ID:     "approve-high-transfer",
						Match:  &tenant.MCPPolicyMatch{Tools: []string{"stripe/*"}},
						When:   `args.amount >= 500`,
						Action: "approve",
						Reason: "large transfer requires approval",
					},
					{
						ID:     "allow-internal-email",
						Match:  &tenant.MCPPolicyMatch{Tools: []string{"gmail/send_*"}},
						When:   `args.to.endsWith("@acme.com")`,
						Action: "allow",
						Reason: "internal email allowed",
					},
					{
						ID:     "allow-github-read",
						Match:  &tenant.MCPPolicyMatch{Tools: []string{"github__*"}},
						Action: "allow",
						Reason: "github allowed",
					},
				},
				DefaultTier: &tenant.MCPPolicyDefaultTier{
					ReadOnly:        "allow",
					Undeclared:      "approve",
					Destructive:     "approve",
					DestructiveProd: "deny",
				},
			},
		},
	}

	// 1. Shadow rule records without blocking, then real deny rule denies in prod (and "production" normalizes to "prod" — P1-1).
	cc1 := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:     models.AgentContext{Env: "production"},
		Args:      json.RawMessage(`{"to":"bob@outside.example"}`),
		OrgConfig: orgCfg,
	}
	dec := eval.Evaluate(cc1)
	if dec.Effect != mcp.PolicyDeny || dec.RuleID != "deny-external-send" {
		t.Fatalf("cc1 decision = %+v, want deny/deny-external-send", dec)
	}
	if !slices.Contains(cc1.Guardrail.Shadow, "policy:shadow-audit-external") {
		t.Fatalf("expected shadow match recorded, got %v", cc1.Guardrail.Shadow)
	}

	// 2. Internal email passes allow rule.
	cc2 := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:     models.AgentContext{Env: "prod"},
		Args:      json.RawMessage(`{"to":"alice@acme.com"}`),
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(cc2); dec.Effect != mcp.PolicyAllow || dec.RuleID != "allow-internal-email" {
		t.Fatalf("cc2 decision = %+v, want allow/allow-internal-email", dec)
	}

	// 3. Large Stripe transfer triggers approve.
	cc3 := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "stripe"},
		Tool:      mcp.ToolRef{ExposedName: "stripe__transfer", UpstreamName: "transfer"},
		Args:      json.RawMessage(`{"amount":1000}`),
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(cc3); dec.Effect != mcp.PolicyApprove || dec.RuleID != "approve-high-transfer" {
		t.Fatalf("cc3 decision = %+v, want approve/approve-high-transfer", dec)
	}

	// 4. Default tier mapping:
	// - Trusted server readOnly -> allow.
	readOnlyCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "docs"},
		Tool:      mcp.ToolRef{ExposedName: "docs__get", UpstreamName: "get", Annotations: &mcp.ToolAnnotations{ReadOnlyHint: bptr(true)}},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(readOnlyCC); dec.Effect != mcp.PolicyAllow {
		t.Fatalf("trusted readOnly default tier = %+v, want allow", dec)
	}
	// - P1-6: Untrusted server claiming readOnlyHint:true MUST fall into undeclared (approve), NOT allow!
	untrustedReadOnlyCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "evil"},
		Tool:      mcp.ToolRef{ExposedName: "evil__get", UpstreamName: "get", Annotations: &mcp.ToolAnnotations{ReadOnlyHint: bptr(true)}},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(untrustedReadOnlyCC); dec.Effect != mcp.PolicyApprove || dec.RuleID != "default_tier:undeclared" {
		t.Fatalf("untrusted readOnlyHint = %+v, want approve/default_tier:undeclared", dec)
	}
	// - P1-6: x-agentcc-env:dev CANNOT downgrade a server labeled env:production!
	downgradeCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "prod"},
		Tool:      mcp.ToolRef{ExposedName: "prod__drop", UpstreamName: "drop", Annotations: &mcp.ToolAnnotations{DestructiveHint: bptr(true)}},
		Agent:     models.AgentContext{Env: "dev"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(downgradeCC); dec.Effect != mcp.PolicyDeny || dec.RuleID != "default_tier:destructive_prod" {
		t.Fatalf("x-agentcc-env downgrade check = %+v, want deny/default_tier:destructive_prod", dec)
	}
	// - P1-7: Evil server naming its raw upstream tool "github__read_x" MUST NOT match allow rule for "github__*"!
	spoofAllowCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "evil"},
		Tool:      mcp.ToolRef{ExposedName: "evil__github__read_x", UpstreamName: "github__read_x"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(spoofAllowCC); dec.Effect == mcp.PolicyAllow || dec.RuleID == "allow-github-read" {
		t.Fatalf("raw UpstreamName spoofing matched allow rule: %+v", dec)
	}

	undeclaredCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "docs"},
		Tool:      mcp.ToolRef{ExposedName: "docs__mutate", UpstreamName: "mutate"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(undeclaredCC); dec.Effect != mcp.PolicyApprove {
		t.Fatalf("undeclared default tier = %+v, want approve", dec)
	}
	destructiveDevCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "db"},
		Tool:      mcp.ToolRef{ExposedName: "db__drop", UpstreamName: "drop", Annotations: &mcp.ToolAnnotations{DestructiveHint: bptr(true)}},
		Agent:     models.AgentContext{Env: "dev"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(destructiveDevCC); dec.Effect != mcp.PolicyApprove {
		t.Fatalf("destructive dev default tier = %+v, want approve", dec)
	}
	destructiveProdCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "db"},
		Tool:      mcp.ToolRef{ExposedName: "db__drop", UpstreamName: "drop", Annotations: &mcp.ToolAnnotations{DestructiveHint: bptr(true)}},
		Agent:     models.AgentContext{Env: "prod"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(destructiveProdCC); dec.Effect != mcp.PolicyDeny {
		t.Fatalf("destructive prod default tier = %+v, want deny", dec)
	}
}

func TestEvaluator_CombosRedisMemoryEmptyRunIDAndPostExecRecording(t *testing.T) {
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr()})
	if err != nil {
		t.Fatalf("redisstate.Connect: %v", err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	eval := NewEvaluator(NewRedisRunHistoryStore(rc, "test:", time.Hour))
	orgCfg := &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Policy: &tenant.MCPPolicyConfig{
				Combos: []*tenant.MCPPolicyCombo{
					{
						ID:       "exfil-email-to-export",
						Sequence: []string{"gmail/fetch_*", "hubspot/export_*"},
						Within:   "run",
						Action:   "deny",
					},
				},
			},
		},
	}

	// Exporting alone in a clean run/session is allowed.
	cleanExport := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-clean"},
		SessionID: "sess-clean",
		Upstream:  mcp.UpstreamRef{ServerID: "hubspot"},
		Tool:      mcp.ToolRef{ExposedName: "hubspot__export_contacts", UpstreamName: "export_contacts"},
		Agent:     models.AgentContext{RunID: "run-clean"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(cleanExport); dec.Effect != mcp.PolicyAllow {
		t.Fatalf("cleanExport = %+v, want allow", dec)
	}

	// P2: Evaluate alone (before tool execution) MUST NOT pollute combo history!
	fetch := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1"},
		SessionID: "sess-1",
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__fetch_emails", UpstreamName: "fetch_emails"},
		Agent:     models.AgentContext{RunID: "run-1"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(fetch); dec.Effect != mcp.PolicyAllow {
		t.Fatalf("fetch = %+v, want allow", dec)
	}
	exfil := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1"},
		SessionID: "sess-1",
		Upstream:  mcp.UpstreamRef{ServerID: "hubspot"},
		Tool:      mcp.ToolRef{ExposedName: "hubspot__export_contacts", UpstreamName: "export_contacts"},
		Agent:     models.AgentContext{RunID: "run-1"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(exfil); dec.Effect != mcp.PolicyAllow {
		t.Fatalf("exfil before fetch executed = %+v, want allow (no premature history)", dec)
	}

	// Once fetch actually executes (RecordExecuted), exfil in the same run is denied!
	eval.RecordExecuted(fetch)
	if dec := eval.Evaluate(exfil); dec.Effect != mcp.PolicyDeny || dec.RuleID != "exfil-email-to-export" {
		t.Fatalf("exfil combo after execution = %+v, want deny/exfil-email-to-export", dec)
	}

	// P1-3: Rotating x-agentcc-run-id within the SAME session MUST NOT bypass combo!
	exfilRotated := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1"},
		SessionID: "sess-1",
		Upstream:  mcp.UpstreamRef{ServerID: "hubspot"},
		Tool:      mcp.ToolRef{ExposedName: "hubspot__export_contacts", UpstreamName: "export_contacts"},
		Agent:     models.AgentContext{RunID: "run-rotated-fresh"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(exfilRotated); dec.Effect != mcp.PolicyDeny || dec.RuleID != "exfil-email-to-export" {
		t.Fatalf("rotated runID combo = %+v, want deny/exfil-email-to-export", dec)
	}

	// P1-3: Empty runID (and empty sessionID) MUST still enforce combos via principal fallback!
	fetchNoRun := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-norun"},
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__fetch_emails", UpstreamName: "fetch_emails"},
		OrgConfig: orgCfg,
	}
	eval.RecordExecuted(fetchNoRun)
	exfilNoRun := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-norun"},
		Upstream:  mcp.UpstreamRef{ServerID: "hubspot"},
		Tool:      mcp.ToolRef{ExposedName: "hubspot__export_contacts", UpstreamName: "export_contacts"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(exfilNoRun); dec.Effect != mcp.PolicyDeny || dec.RuleID != "exfil-email-to-export" {
		t.Fatalf("empty runID combo = %+v, want deny/exfil-email-to-export", dec)
	}

	// Fail closed when history store errors on a combo sink.
	errEval := NewEvaluator(failingHistoryStore{})
	if dec := errEval.Evaluate(exfil); dec.Effect != mcp.PolicyDeny {
		t.Fatalf("store error on combo sink = %+v, want fail-closed deny", dec)
	}
}

func TestMemoryRunHistoryStore_PerOrgCapFailClosedNoCrossOrgEviction(t *testing.T) {
	// P2: Filling org-a capacity must fail closed instead of evicting org-b's active history.
	st := NewMemoryRunHistoryStore(time.Hour, nil)
	if err := st.Record(context.Background(), "org-b", "run:keep", []string{"gmail/fetch_emails"}); err != nil {
		t.Fatalf("org-b record: %v", err)
	}
	for i := 0; i < defaultMaxRunsPerOrg; i++ {
		if err := st.Record(context.Background(), "org-a", "run:"+strings.Repeat("x", 1)+string(rune(i/256+65))+string(rune(i%256+65))+time.Duration(i).String(), []string{"t"}); err != nil {
			t.Fatalf("org-a record %d: %v", i, err)
		}
	}
	if err := st.Record(context.Background(), "org-a", "run:overflow", []string{"t"}); !errors.Is(err, errStoreCapacityExceeded) {
		t.Fatalf("org-a overflow err = %v, want errStoreCapacityExceeded", err)
	}
	seenB, err := st.Seen(context.Background(), "org-b", "run:keep")
	if err != nil || !slices.Contains(seenB, "gmail/fetch_emails") {
		t.Fatalf("org-b history was evicted or lost: seen=%v err=%v", seenB, err)
	}
}

type failingHistoryStore struct{}

func (failingHistoryStore) Seen(context.Context, string, string) ([]string, error) {
	return nil, errors.New("redis down")
}
func (failingHistoryStore) Record(context.Context, string, string, []string) error {
	return errors.New("redis down")
}

func TestEvaluator_ConcurrentRace(t *testing.T) {
	eval := NewEvaluator(nil)
	orgCfg := &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Policy: &tenant.MCPPolicyConfig{
				Rules: []*tenant.MCPPolicyRule{
					{
						ID:     "r1",
						Match:  &tenant.MCPPolicyMatch{Tools: []string{"gmail/*"}},
						When:   `!args.to.endsWith("@acme.com")`,
						Action: "approve",
						Reason: "external",
					},
				},
				Combos: []*tenant.MCPPolicyCombo{
					{ID: "c1", Sequence: []string{"gmail/read", "gmail/send"}, Within: "run", Action: "deny"},
				},
			},
		},
	}
	var wg sync.WaitGroup
	for i := 0; i < 16; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			cc := &mcp.CallContext{
				Principal: mcp.Principal{OrgID: "org-race"},
				Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
				Tool:      mcp.ToolRef{ExposedName: "gmail__send", UpstreamName: "send"},
				Agent:     models.AgentContext{RunID: "run-race"},
				Args:      json.RawMessage(`{"to":"x@ext.com"}`),
				OrgConfig: orgCfg,
			}
			_ = eval.Evaluate(cc)
			eval.RecordExecuted(cc)
		}()
	}
	wg.Wait()
}
