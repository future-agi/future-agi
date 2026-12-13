package mcp

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// refusedGuard refuses every call before it is dispatched, as a guardrail
// that blocks the call's arguments does.
type refusedGuard struct{ m11Guard }

func (refusedGuard) CheckPre(string, string, map[string]interface{}) string {
	return "blocked by the test guardrail"
}

// refusedArgs are the arguments every refused call below sends; their
// canonical JSON is refusedArgsCanonical, written out by hand.
var refusedArgs = map[string]any{"q": "synthetic refused argument", "n": 2, "z": map[string]any{"b": true, "a": nil}}

const refusedArgsCanonical = `{"n":2,"q":"synthetic refused argument","z":{"a":null,"b":true}}`

// testDigestKey is the key the tests below install in refusedArgumentsDigestKey.
var testDigestKey = []byte("synthetic-digest-key")

// setDigestKey installs key for the test and restores the previous one after.
func setDigestKey(t *testing.T, key []byte) {
	t.Helper()
	prev := refusedArgumentsDigestKey
	refusedArgumentsDigestKey = key
	t.Cleanup(func() { refusedArgumentsDigestKey = prev })
}

// hmacHex is the contract's keyed digest of canonical, written out apart from
// the product code: subkey = HMAC(key, purpose), digest = HMAC(subkey, canonical).
func hmacHex(key []byte, purpose, canonical string) string {
	sub := hmac.New(sha256.New, key)
	sub.Write([]byte(purpose))
	mac := hmac.New(sha256.New, sub.Sum(nil))
	mac.Write([]byte(canonical))
	return hex.EncodeToString(mac.Sum(nil))
}

func refusedArgsHMAC(key []byte) string {
	return hmacHex(key, "mcp-refused-arguments-v1", refusedArgsCanonical)
}

// wantRefusedMarker is the exact marker a refused call carries in the
// effective content mode: the digest only under full with a key configured.
func wantRefusedMarker(mode string) string {
	if mode == "full" && refusedArgumentsDigestKey != nil {
		return `{"withheld":"refused","hmac_sha256":"` + refusedArgsHMAC(refusedArgumentsDigestKey) + `"}`
	}
	return `{"withheld":"refused"}`
}

// digestKeyCases run a test with a test key set and with none (production).
var digestKeyCases = []struct {
	name string
	key  []byte
}{{"key", testDigestKey}, {"nokey", nil}}

// TestRefusedArgumentsGoldenVectors: the gateway's canonical JSON and keyed
// digest reproduce every shared case the backend also reproduces.
func TestRefusedArgumentsGoldenVectors(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "api_contracts", "gateway", "mcp-refused-arguments-hash-cases.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Purpose string
		TestKey string `json:"test_key"`
		Cases   []struct {
			Name, Arguments, Canonical string
			HMAC                       string `json:"hmac_sha256"`
		}
	}
	if err := json.Unmarshal(raw, &doc); err != nil || len(doc.Cases) == 0 || doc.TestKey == "" {
		t.Fatalf("golden vectors unreadable: %v", err)
	}
	if doc.Purpose != "mcp-refused-arguments-v1" {
		t.Fatalf("purpose %q", doc.Purpose)
	}
	key := []byte(doc.TestKey)
	for _, c := range doc.Cases {
		got, ok := CanonicalArgumentsJSON(json.RawMessage(c.Arguments))
		if !ok || string(got) != c.Canonical {
			t.Errorf("%s: canonical %q (ok=%v), want %q", c.Name, got, ok, c.Canonical)
		}
		if want := hmacHex(key, doc.Purpose, c.Canonical); want != c.HMAC {
			t.Errorf("%s: vector hmac_sha256 is not the keyed digest of its canonical text", c.Name)
		}
		if h := ArgumentsHMAC(key, json.RawMessage(c.Arguments)); h != c.HMAC {
			t.Errorf("%s: hmac_sha256 %s, want %s", c.Name, h, c.HMAC)
		}
	}
}

// requireWithheld fails unless the record carries exactly the marker the
// effective mode calls for (wantRefusedMarker) and no argument text.
func requireWithheld(t *testing.T, rec ToolCallRecord, mode string) {
	t.Helper()
	event := wireRecord(t, rec)
	if event["outcome"] != "denied" || event["content_mode"] != mode {
		t.Fatalf("outcome=%v content_mode=%v, want denied/%s", event["outcome"], event["content_mode"], mode)
	}
	if want := wantRefusedMarker(mode); string(rec.Arguments) != want {
		t.Fatalf("%s refused call arguments=%s, want %s (commit 19fbe7fe's unkeyed sha256 marker is gone)", mode, rec.Arguments, want)
	}
	raw, _ := json.Marshal(event)
	if strings.Contains(string(raw), "synthetic refused argument") || strings.Contains(string(raw), `"sha256"`) {
		t.Fatalf("%s refused call record keeps argument text or a bare digest: %s", mode, raw)
	}
	assertGolden(t, rec)
}

// TestRefusedCallRecordWithholdsArgumentsInEveryMode: a call refused before
// its tool is called (ACL, policy, guardrail) keeps only the marker and the
// arguments hash, under content modes full, metadata and none alike.
func TestRefusedCallRecordWithholdsArgumentsInEveryMode(t *testing.T) {
	for _, kc := range digestKeyCases {
		setDigestKey(t, kc.key)
		for _, mode := range []string{"full", "metadata", "none"} {
			t.Run(kc.name+"/acl/"+mode, func(t *testing.T) {
				h := newMeterHarness(t)
				h.onHook(attribute(mode))
				h.call(t, "up_fail", refusedArgs, "Authorization: Bearer k-deny")
				requireWithheld(t, h.sink.only(t), mode)
			})
			t.Run(kc.name+"/policy/"+mode, func(t *testing.T) {
				h := newMeterHarness(t)
				h.onHook(attribute(mode))
				deps := h.s.Deps()
				deps.ToolPolicy = &fakePolicy{decide: func(*CallContext) PolicyDecision {
					return PolicyDecision{Effect: PolicyDeny, RuleID: "fixture-rule"}
				}}
				h.s.SetDeps(*deps)
				h.call(t, "up_ok", refusedArgs)
				requireWithheld(t, h.sink.only(t), mode)
			})
			t.Run(kc.name+"/guardrail/"+mode, func(t *testing.T) {
				h := newMeterHarness(t)
				h.onHook(attribute(mode))
				h.s.SetGuard(refusedGuard{})
				h.call(t, "up_ok", refusedArgs)
				rec := h.sink.only(t)
				if rec.ErrorCode != "tool_call_blocked" {
					t.Fatalf("error_code=%q, want tool_call_blocked", rec.ErrorCode)
				}
				requireWithheld(t, rec, mode)
			})
		}
	}
}

// TestRefusedCallRetentionTightenedMarkerHasNoDigest: org content mode full
// tightened to metadata by terms retention is not an effective full mode, so
// the marker has no digest even with a key set.
func TestRefusedCallRetentionTightenedMarkerHasNoDigest(t *testing.T) {
	setDigestKey(t, testDigestKey)
	for _, ret := range []TermsRetention{RetentionMetadataOnly, RetentionHashed} {
		h := newMeterHarness(t)
		h.onHook(func(hook string, cc *CallContext) {
			attribute("full")(hook, cc)
			if hook == hookResolveTenant { // applyTerms never runs for a call refused before dispatch
				cc.Terms.Retention = ret
			}
		})
		h.s.SetGuard(refusedGuard{})
		h.call(t, "up_ok", refusedArgs)
		rec := h.sink.only(t)
		if rec.ContentMode != "metadata" || string(rec.Arguments) != `{"withheld":"refused"}` {
			t.Fatalf("retention %q: content_mode=%s arguments=%s, want metadata and the no-digest marker", ret, rec.ContentMode, rec.Arguments)
		}
	}
}

// TestRefusedCallEffectiveFullCarriesKeyedDigest: effective full with a key
// carries the keyed digest, and the exact expected value is checked.
func TestRefusedCallEffectiveFullCarriesKeyedDigest(t *testing.T) {
	setDigestKey(t, testDigestKey)
	h := newMeterHarness(t)
	h.onHook(attribute("full"))
	h.call(t, "up_fail", refusedArgs, "Authorization: Bearer k-deny")
	want := `{"withheld":"refused","hmac_sha256":"` + hmacHex(testDigestKey, "mcp-refused-arguments-v1", refusedArgsCanonical) + `"}`
	if got := string(h.sink.only(t).Arguments); got != want {
		t.Fatalf("arguments=%s, want %s", got, want)
	}
}

// TestAllowedCallRecordKeepsArguments: a call that reached its tool is
// recorded as before: its arguments under full, none under metadata.
func TestAllowedCallRecordKeepsArguments(t *testing.T) {
	for _, mode := range []string{"full", "metadata"} {
		h := newMeterHarness(t)
		h.onHook(attribute(mode))
		h.call(t, "up_ok", refusedArgs)
		rec := h.sink.only(t)
		if rec.Outcome != OutcomeSuccess {
			t.Fatalf("%s: outcome %q, want success", mode, rec.Outcome)
		}
		want := ""
		if mode == "full" {
			want = refusedArgsCanonical
		}
		if string(rec.Arguments) != want {
			t.Fatalf("%s allowed call arguments=%s, want %q", mode, rec.Arguments, want)
		}
	}
}

// TestRefusedCallRule: only a denial before dispatch is refused; a call held
// for a person's approval, a dispatched call and an upstream failure are not.
func TestRefusedCallRule(t *testing.T) {
	cases := []struct {
		name       string
		outcome    string
		dispatched bool
		decision   *Denial
		want       bool
	}{
		{"denied before dispatch", OutcomeDenied, false, &Denial{Code: "tool_denied"}, true},
		{"held for approval", OutcomeDenied, false, &Denial{Code: "approval_required", heldApprovalID: "apr_1"}, false},
		{"refused approval retry", OutcomeDenied, false, &Denial{Code: "approval_mismatch", heldApprovalID: "apr_1"}, true},
		{"result blocked after dispatch", OutcomeDenied, true, &Denial{Code: "tool_result_blocked"}, false},
		{"upstream error", OutcomeError, true, &Denial{Code: "upstream_error"}, false},
		{"success", OutcomeSuccess, true, nil, false},
	}
	for _, c := range cases {
		cc := &CallContext{Dispatched: c.dispatched, Decision: c.decision}
		if got := refusedCall(cc, c.outcome); got != c.want {
			t.Errorf("%s: refused=%v, want %v", c.name, got, c.want)
		}
	}
}

// TestRefusedArgumentsMarkerNeverCarriesBareDigest: the refused-arguments key
// is unset in production, and a record's marker never has a sha256 field.
func TestRefusedArgumentsMarkerNeverCarriesBareDigest(t *testing.T) {
	if refusedArgumentsDigestKey != nil {
		t.Fatal("refusedArgumentsDigestKey is set outside a test")
	}
	out := withheldArguments(&CallContext{Args: json.RawMessage(`{"q":"x"}`)}, "full")
	if string(out) != `{"withheld":"refused"}` {
		t.Fatalf("marker=%s", out)
	}
}

func TestSetRefusedArgumentsDigestKeyWiresProductionHMAC(t *testing.T) {
	key := []byte("prod-hmac-secret-key-0123456789abcdef")
	SetRefusedArgumentsDigestKey(key)
	t.Cleanup(func() { SetRefusedArgumentsDigestKey(nil) })

	args := json.RawMessage(`{"b":2,"a":1}`)
	out := withheldArguments(&CallContext{Args: args}, "full")
	var w WithheldArguments
	if err := json.Unmarshal(out, &w); err != nil {
		t.Fatalf("unmarshal marker: %v", err)
	}
	if w.Withheld != ArgumentsWithheldRefused {
		t.Fatalf("withheld=%q, want %q", w.Withheld, ArgumentsWithheldRefused)
	}
	wantHMAC := ArgumentsHMAC(key, args)
	if w.HMACSHA256 != wantHMAC || wantHMAC == "" {
		t.Fatalf("hmac_sha256=%q, want %q", w.HMACSHA256, wantHMAC)
	}
}
