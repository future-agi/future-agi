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

func TestExpr_P1_A_GlobBoundExceededFailsClosed(t *testing.T) {
	// P1-A: Padding an argument past maxGlobInputLen must return errGlobBoundExceeded
	// (never silently false) so deny rules DENY and allow rules DO NOT ALLOW.
	eval := NewEvaluator(nil)
	paddedCmd := strings.Repeat("a", maxGlobInputLen+32) + " rm -rf /"

	if ok, err := MatchGlobChecked("*rm -rf*", paddedCmd); ok || !errors.Is(err, errGlobBoundExceeded) {
		t.Fatalf("MatchGlobChecked(padded) = (%v, %v), want (false, errGlobBoundExceeded)", ok, err)
	}

	// (a) Padded deny when args.command matches "*rm -rf*" -> DENY!
	denyCfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		Policy: &tenant.MCPPolicyConfig{
			Rules: []*tenant.MCPPolicyRule{{
				ID:     "deny-rm",
				Match:  &tenant.MCPPolicyMatch{Tools: []string{"sh/*"}},
				When:   `args.command matches "*rm -rf*"`,
				Action: "deny",
			}},
		},
	}}
	rawDenyArgs, _ := json.Marshal(map[string]any{"command": paddedCmd})
	ccDeny := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "sh"},
		Tool:      mcp.ToolRef{ExposedName: "sh__exec", UpstreamName: "exec"},
		Args:      rawDenyArgs,
		OrgConfig: denyCfg,
	}
	if dec := eval.Evaluate(ccDeny); dec.Effect != mcp.PolicyDeny || dec.RuleID != "deny-rm" {
		t.Fatalf("padded deny matches = %+v, want deny/deny-rm", dec)
	}

	// Method-call form args.command.matches(...) also fails closed!
	denyMethodCfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		Policy: &tenant.MCPPolicyConfig{
			Rules: []*tenant.MCPPolicyRule{{
				ID:     "deny-rm-method",
				Match:  &tenant.MCPPolicyMatch{Tools: []string{"sh/*"}},
				When:   `args.command.matches("*rm -rf*")`,
				Action: "deny",
			}},
		},
	}}
	ccDenyM := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "sh"},
		Tool:      mcp.ToolRef{ExposedName: "sh__exec", UpstreamName: "exec"},
		Args:      rawDenyArgs,
		OrgConfig: denyMethodCfg,
	}
	if dec := eval.Evaluate(ccDenyM); dec.Effect != mcp.PolicyDeny || dec.RuleID != "deny-rm-method" {
		t.Fatalf("padded deny .matches() = %+v, want deny/deny-rm-method", dec)
	}

	// (b) Padded allow when !(args.body matches "*secret*") MUST NOT allow (falls through to deny)!
	allowCfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		Policy: &tenant.MCPPolicyConfig{
			Rules: []*tenant.MCPPolicyRule{
				{
					ID:     "allow-non-secret",
					Match:  &tenant.MCPPolicyMatch{Tools: []string{"mail/*"}},
					When:   `!(args.body matches "*secret*")`,
					Action: "allow",
				},
				{
					ID:     "deny-fallback",
					Match:  &tenant.MCPPolicyMatch{Tools: []string{"mail/*"}},
					Action: "deny",
				},
			},
		},
	}}
	rawAllowArgs, _ := json.Marshal(map[string]any{"body": strings.Repeat("b", maxGlobInputLen+32) + " secret"})
	ccAllow := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "mail"},
		Tool:      mcp.ToolRef{ExposedName: "mail__send", UpstreamName: "send"},
		Args:      rawAllowArgs,
		OrgConfig: allowCfg,
	}
	if dec := eval.Evaluate(ccAllow); dec.Effect != mcp.PolicyDeny || dec.RuleID != "deny-fallback" {
		t.Fatalf("padded allow !(matches) = %+v, want deny/deny-fallback", dec)
	}
}

func TestExpr_P2_1_MixedTypeEqNeqAndIn(t *testing.T) {
	// P2-1: null vs non-null in ==/!= (when not literal null) and mixed types in "in" return errTypeMismatch.
	cNullLit, err := CompileExpr(`args.x == null`)
	if err != nil {
		t.Fatalf("CompileExpr(== null): %v", err)
	}
	if got, err := cNullLit.Eval(EvalContext{Args: map[string]any{"x": nil}}); err != nil || !got {
		t.Fatalf("args.x == null (nil) = (%v, %v), want (true, nil)", got, err)
	}
	if got, err := cNullLit.Eval(EvalContext{Args: map[string]any{"x": "ok"}}); err != nil || got {
		t.Fatalf("args.x == null (str) = (%v, %v), want (false, nil)", got, err)
	}

	cNeqStr, _ := CompileExpr(`args.env != "prod"`)
	if _, err := cNeqStr.Eval(EvalContext{Args: map[string]any{"env": nil}}); !errors.Is(err, errTypeMismatch) {
		t.Fatalf(`null != "prod" err = %v, want errTypeMismatch`, err)
	}

	cIn, _ := CompileExpr(`args.code in ["123", "456"]`)
	if _, err := cIn.Eval(EvalContext{Args: map[string]any{"code": json.Number("123")}}); !errors.Is(err, errTypeMismatch) {
		t.Fatalf(`123 in ["123","456"] err = %v, want errTypeMismatch`, err)
	}
	if _, err := cIn.Eval(EvalContext{Args: map[string]any{"code": nil}}); !errors.Is(err, errTypeMismatch) {
		t.Fatalf(`null in ["123","456"] err = %v, want errTypeMismatch`, err)
	}
	if got, err := cIn.Eval(EvalContext{Args: map[string]any{"code": "123"}}); err != nil || !got {
		t.Fatalf(`"123" in ["123","456"] = (%v, %v), want (true, nil)`, got, err)
	}
}

func TestEvaluator_P1_B_StatelessEndUserHeaderKeyConsistency(t *testing.T) {
	// P1-B: Step 6 Evaluate runs before cc.EndUser is populated (only EndUserHeader is set);
	// Step 18 RecordExecuted runs after cc.EndUser is populated. Both must compute the same key!
	eval := NewEvaluator(nil)
	orgCfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		Policy: &tenant.MCPPolicyConfig{
			Combos: []*tenant.MCPPolicyCombo{{
				ID:       "exfil-combo",
				Sequence: []string{"gmail/fetch_*", "hubspot/export_*"},
				Within:   "run",
				Action:   "deny",
			}},
		},
	}}

	step18Fetch := &mcp.CallContext{
		Principal:     mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-eu"},
		EndUserHeader: "cust_42",
		EndUser:       "cust_42",
		Upstream:      mcp.UpstreamRef{ServerID: "gmail"},
		Tool:          mcp.ToolRef{ExposedName: "gmail__fetch_emails", UpstreamName: "fetch_emails"},
		OrgConfig:     orgCfg,
	}
	if d := eval.RecordExecuted(step18Fetch); d != nil {
		t.Fatalf("RecordExecuted(fetch) = %+v, want nil", d)
	}

	step6Export := &mcp.CallContext{
		Principal:     mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-eu"},
		EndUserHeader: "cust_42",
		EndUser:       "",
		Agent:         models.AgentContext{RunID: "rotated-run"},
		Upstream:      mcp.UpstreamRef{ServerID: "hubspot"},
		Tool:          mcp.ToolRef{ExposedName: "hubspot__export_contacts", UpstreamName: "export_contacts"},
		OrgConfig:     orgCfg,
	}
	if dec := eval.Evaluate(step6Export); dec.Effect != mcp.PolicyDeny || dec.RuleID != "exfil-combo" {
		t.Fatalf("P1-B stateless EndUserHeader combo = %+v, want deny/exfil-combo", dec)
	}
}

type writeFailingHistoryStore struct{}

func (*writeFailingHistoryStore) Seen(context.Context, string, string) ([]string, error) {
	return nil, nil
}
func (*writeFailingHistoryStore) Record(context.Context, string, string, []string) error {
	return errors.New("redis write timeout")
}

func TestEvaluator_P1_C_FailClosedOnComboHistoryWriteFailureAndCapacity(t *testing.T) {
	orgCfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		Policy: &tenant.MCPPolicyConfig{
			Combos: []*tenant.MCPPolicyCombo{{
				ID:       "exfil-email-to-export",
				Sequence: []string{"gmail/fetch_*", "hubspot/export_*"},
				Within:   "run",
				Action:   "deny",
			}},
		},
	}}

	t.Run("redis write error withholds result and degrades scope fail-closed", func(t *testing.T) {
		eval := NewEvaluator(&writeFailingHistoryStore{})
		fetch := &mcp.CallContext{
			Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-1"},
			SessionID: "sess-wf",
			Agent:     models.AgentContext{RunID: "run-wf"},
			Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
			Tool:      mcp.ToolRef{ExposedName: "gmail__fetch_emails", UpstreamName: "fetch_emails"},
			OrgConfig: orgCfg,
		}
		if d := eval.RecordExecuted(fetch); d == nil || d.Code != mcp.CodePolicyUnavailable {
			t.Fatalf("RecordExecuted on Redis write failure = %+v, want policy_unavailable", d)
		}
		export := &mcp.CallContext{
			Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-1"},
			SessionID: "sess-wf",
			Agent:     models.AgentContext{RunID: "run-wf"},
			Upstream:  mcp.UpstreamRef{ServerID: "hubspot"},
			Tool:      mcp.ToolRef{ExposedName: "hubspot__export_contacts", UpstreamName: "export_contacts"},
			OrgConfig: orgCfg,
		}
		if dec := eval.Evaluate(export); dec.Effect != mcp.PolicyDeny || dec.RuleID != "exfil-email-to-export" {
			t.Fatalf("Evaluate on degraded scope = %+v, want deny/exfil-email-to-export", dec)
		}
	})

	t.Run("in-memory per-org capacity exhaustion fails closed without affecting other orgs", func(t *testing.T) {
		st := NewMemoryRunHistoryStore(time.Hour, nil)
		st.maxPerOrg = 2
		eval := NewEvaluator(st)

		_ = st.Record(context.Background(), "org-a", "run:fill-1", []string{"docs/get"})
		_ = st.Record(context.Background(), "org-a", "run:fill-2", []string{"docs/get"})

		fetchA := &mcp.CallContext{
			Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-a", KeyID: "k-a"},
			SessionID: "sess-a",
			Agent:     models.AgentContext{RunID: "run-a-overflow"},
			Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
			Tool:      mcp.ToolRef{ExposedName: "gmail__fetch_emails", UpstreamName: "fetch_emails"},
			OrgConfig: orgCfg,
		}
		if d := eval.RecordExecuted(fetchA); d == nil || d.Code != mcp.CodePolicyUnavailable {
			t.Fatalf("RecordExecuted at capacity = %+v, want policy_unavailable", d)
		}
		exportA := &mcp.CallContext{
			Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-a", KeyID: "k-a"},
			SessionID: "sess-a-other",
			Agent:     models.AgentContext{RunID: "run-a-fresh"},
			Upstream:  mcp.UpstreamRef{ServerID: "hubspot"},
			Tool:      mcp.ToolRef{ExposedName: "hubspot__export_contacts", UpstreamName: "export_contacts"},
			OrgConfig: orgCfg,
		}
		if dec := eval.Evaluate(exportA); dec.Effect != mcp.PolicyDeny || dec.RuleID != "exfil-email-to-export" {
			t.Fatalf("Evaluate in degraded org-a = %+v, want deny/exfil-email-to-export", dec)
		}
		exportB := &mcp.CallContext{
			Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-b", KeyID: "k-b"},
			SessionID: "sess-b",
			Agent:     models.AgentContext{RunID: "run-b"},
			Upstream:  mcp.UpstreamRef{ServerID: "hubspot"},
			Tool:      mcp.ToolRef{ExposedName: "hubspot__export_contacts", UpstreamName: "export_contacts"},
			OrgConfig: orgCfg,
		}
		if dec := eval.Evaluate(exportB); dec.Effect != mcp.PolicyAllow {
			t.Fatalf("org-b affected by org-a capacity exhaustion: %+v", dec)
		}
	})
}

func TestEvaluator_P2_7_EnvTighteningCannotEvadeStagingDeny(t *testing.T) {
	// P2-7: Raising X-Agentcc-Env to "prod" on a server labeled "staging" must
	// NEVER bypass a deny/approve rule scoped to env=["staging"].
	eval := NewEvaluator(nil)
	orgCfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		Servers: map[string]*tenant.MCPServerOrgConfig{
			"stage_db": {URL: "https://stage.internal", Labels: []string{"env:staging"}},
		},
		Policy: &tenant.MCPPolicyConfig{
			Rules: []*tenant.MCPPolicyRule{
				{
					ID:     "deny-staging-reset",
					Match:  &tenant.MCPPolicyMatch{Tools: []string{"stage_db/*"}, Env: []string{"staging"}},
					Action: "deny",
				},
				{
					ID:     "allow-staging-read",
					Match:  &tenant.MCPPolicyMatch{Tools: []string{"stage_db/read"}, Env: []string{"staging"}},
					Action: "allow",
				},
			},
		},
	}}

	ccDeny := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "stage_db"},
		Tool:      mcp.ToolRef{ExposedName: "stage_db__reset", UpstreamName: "reset"},
		Agent:     models.AgentContext{Env: "prod"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(ccDeny); dec.Effect != mcp.PolicyDeny || dec.RuleID != "deny-staging-reset" {
		t.Fatalf("P2-7 staging deny evaded by X-Agentcc-Env=prod: %+v", dec)
	}
}

type ctxCheckingHistoryStore struct {
	mu          sync.Mutex
	recordCalls int
	inner       *MemoryRunHistoryStore
}

func (s *ctxCheckingHistoryStore) Seen(ctx context.Context, orgID, scopeID string) ([]string, error) {
	return s.inner.Seen(ctx, orgID, scopeID)
}

func (s *ctxCheckingHistoryStore) Record(ctx context.Context, orgID, scopeID string, toolNames []string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	s.mu.Lock()
	s.recordCalls++
	s.mu.Unlock()
	return s.inner.Record(ctx, orgID, scopeID, toolNames)
}

func TestEvaluator_P2_b_P2_d_P2_e_ComboScopeOnlyWithoutCancelWhenEnvAndDegradedPrune(t *testing.T) {
	// P2-b: Unrelated tools must NOT write to history store; cancelled request ctx must NOT fail RecordExecuted.
	st := &ctxCheckingHistoryStore{inner: NewMemoryRunHistoryStore(time.Hour, nil)}
	eval := NewEvaluator(st)
	comboCfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		Policy: &tenant.MCPPolicyConfig{
			Combos: []*tenant.MCPPolicyCombo{{
				ID:       "exfil",
				Sequence: []string{"gmail/fetch_*", "hubspot/export_*"},
				Within:   "run",
				Action:   "deny",
			}},
		},
	}}

	unrelated := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-1"},
		SessionID: "sess-1",
		Agent:     models.AgentContext{RunID: "run-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "docs"},
		Tool:      mcp.ToolRef{ExposedName: "docs__get", UpstreamName: "get"},
		OrgConfig: comboCfg,
	}
	if d := eval.RecordExecuted(unrelated); d != nil {
		t.Fatalf("RecordExecuted(unrelated) = %+v", d)
	}
	if st.recordCalls != 0 {
		t.Fatalf("P2-b unrelated tool recorded %d times into combo history, want 0", st.recordCalls)
	}

	// Cancelled client context must NOT abort combo history write (context.WithoutCancel).
	cancelledCtx, cancel := context.WithCancel(context.Background())
	cancel()
	fetchCancelled := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-1"},
		SessionID: "sess-cancel",
		Agent:     models.AgentContext{RunID: "run-cancel"},
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__fetch_emails", UpstreamName: "fetch_emails"},
		OrgConfig: comboCfg,
	}
	fetchCancelled.SetContext(cancelledCtx)
	if d := eval.RecordExecuted(fetchCancelled); d != nil {
		t.Fatalf("P2-b cancelled request ctx failed RecordExecuted: %+v", d)
	}
	if st.recordCalls == 0 {
		t.Fatal("P2-b combo source was not recorded under WithoutCancel")
	}

	// P2-d: deny when env == "staging" on staging server MUST still deny when caller sends X-Agentcc-Env=prod!
	whenEnvCfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		Servers: map[string]*tenant.MCPServerOrgConfig{
			"stage_db": {URL: "https://stage.internal", Labels: []string{"env:staging"}},
		},
		Policy: &tenant.MCPPolicyConfig{
			Rules: []*tenant.MCPPolicyRule{
				{
					ID:     "deny-when-staging",
					Match:  &tenant.MCPPolicyMatch{Tools: []string{"stage_db/reset"}},
					When:   `env == "staging"`,
					Action: "deny",
				},
				{
					ID:     "allow-when-staging",
					Match:  &tenant.MCPPolicyMatch{Tools: []string{"stage_db/read"}},
					When:   `env == "staging"`,
					Action: "allow",
				},
				{
					ID:     "deny-fallback",
					Match:  &tenant.MCPPolicyMatch{Tools: []string{"stage_db/read"}},
					Action: "deny",
				},
			},
		},
	}}
	ccDenyWhen := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "stage_db"},
		Tool:      mcp.ToolRef{ExposedName: "stage_db__reset", UpstreamName: "reset"},
		Agent:     models.AgentContext{Env: "prod"},
		OrgConfig: whenEnvCfg,
	}
	if dec := eval.Evaluate(ccDenyWhen); dec.Effect != mcp.PolicyDeny || dec.RuleID != "deny-when-staging" {
		t.Fatalf("P2-d deny when env==staging evaded by X-Agentcc-Env=prod: %+v", dec)
	}
	ccAllowWhen := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "stage_db"},
		Tool:      mcp.ToolRef{ExposedName: "stage_db__read", UpstreamName: "read"},
		Agent:     models.AgentContext{Env: "prod"},
		OrgConfig: whenEnvCfg,
	}
	if dec := eval.Evaluate(ccAllowWhen); dec.Effect != mcp.PolicyDeny || dec.RuleID != "deny-fallback" {
		t.Fatalf("P2-d allow when env==staging widened despite X-Agentcc-Env=prod: %+v", dec)
	}

	// P2-e: degradedOrgs prunes expired entries on write.
	now := time.Now()
	eval.now = func() time.Time { return now }
	eval.degradedTTL = time.Minute
	eval.markDegraded("org-stale", "", true)
	now = now.Add(2 * time.Minute)
	eval.markDegraded("org-fresh", "", true)
	eval.degradedMu.RLock()
	_, hasStale := eval.degradedOrgs["org-stale"]
	_, hasFresh := eval.degradedOrgs["org-fresh"]
	eval.degradedMu.RUnlock()
	if hasStale || !hasFresh {
		t.Fatalf("P2-e degradedOrgs did not prune expired entry: hasStale=%v hasFresh=%v", hasStale, hasFresh)
	}
}
