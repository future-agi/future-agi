package mcp

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// numberCases are the cross-language number cases the console's tests read
// too (futureagi agentcc/tests/test_mcp_approvals_number_spelling.py): the
// same arguments, the same canonical bytes and args_hash on both sides.
type numberCases struct {
	Cases []struct {
		Name       string `json:"name"`
		Arguments  string `json:"arguments"`
		Canonical  string `json:"canonical"`
		ArgsHash   string `json:"args_hash"`
		Approvable bool   `json:"approvable"`
	} `json:"cases"`
}

func loadNumberCases(t *testing.T) numberCases {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "api_contracts", "gateway", "mcp-approval-number-cases.json"))
	if err != nil {
		t.Fatal(err)
	}
	var cases numberCases
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases.Cases) == 0 {
		t.Fatal("no number cases")
	}
	return cases
}

// TestCanonicalApprovalBytesSpellsNumbersAsTheConsoleReadsThem: a number is
// respelled to the console's spelling of exactly its value (10.50 as 10.5,
// 1e2 as 100.0, -0 as 0), so the console's fingerprint of the stored call is
// the approval's args_hash; a number whose console spelling is another value
// keeps its own spelling, so it can only be denied.
func TestCanonicalApprovalBytesSpellsNumbersAsTheConsoleReadsThem(t *testing.T) {
	for _, c := range loadNumberCases(t).Cases {
		t.Run(c.Name, func(t *testing.T) {
			got, err := CanonicalApprovalBytes(json.RawMessage(c.Arguments))
			if err != nil {
				t.Fatal(err)
			}
			if string(got) != c.Canonical {
				t.Fatalf("CanonicalApprovalBytes(%s) = %s; want %s", c.Arguments, got, c.Canonical)
			}
			if h, _ := CanonicalApprovalArgs(json.RawMessage(c.Arguments)); h != c.ArgsHash {
				t.Fatalf("CanonicalApprovalArgs(%s) = %s; want %s", c.Arguments, h, c.ArgsHash)
			}
			// Canonical bytes are their own canonical form: a retry with
			// them, or with the stored call, binds the same args_hash.
			again, err := CanonicalApprovalBytes(got)
			if err != nil || string(again) != string(got) {
				t.Fatalf("canonical bytes %s respelled again as %s, %v", got, again, err)
			}
		})
	}
}

// TestCanonicalNumberNeverChangesAValue: every respelling is the same
// decimal value, an integer is never parsed as a float, and a number that
// has no exact console spelling is kept as written.
func TestCanonicalNumberNeverChangesAValue(t *testing.T) {
	for tok, want := range map[string]string{
		"9007199254740993":               "9007199254740993",
		"-9223372036854775809":           "-9223372036854775809",
		"123456789012345678901234567890": "123456789012345678901234567890",
		"-0":                             "0",
		"0":                              "0",
		"10.50":                          "10.5",
		"-0.0e5":                         "0.0",
		"0.30000000000000004":            "0.30000000000000004",
		"0.3000000000000000444":          "0.3000000000000000444",
		"9007199254740993.0":             "9007199254740993.0",
		"1e-1000000000000000000000":      "1e-1000000000000000000000",
		"1e+999999999999":                "1e+999999999999",
		"0.1e1":                          "1.0",
		"100e-2":                         "1.0",
		"1e15":                           "1000000000000000.0",
		"1e-4":                           "0.0001",
		"5e-324":                         "5e-324",
		"1.7976931348623157e308":         "17976931348623157" + strings.Repeat("0", 292),
		"1e-100":                         "1e-100",
	} {
		got, err := CanonicalApprovalBytes(json.RawMessage(`{"n":` + tok + `}`))
		if err != nil || string(got) != `{"n":`+want+`}` {
			t.Errorf("CanonicalApprovalBytes({\"n\":%s}) = %s, %v; want {\"n\":%s}", tok, got, err, want)
		}
	}
}

// TestApprovedCallSendsTheRespelledNumbers: a held call whose numbers the
// console respells is approved and retried as the model spelled it; the
// upstream gets the canonical bytes, with the numbers as the console showed
// them, and those bytes hash to the approval's args_hash.
func TestApprovedCallSendsTheRespelledNumbers(t *testing.T) {
	f := newSendFixture(t)
	raw := `{"to":["ann@example.test"],"amount":10.50,"n":1e2,"z":-0,"big":12345678901234567890}`
	want := `{"amount":10.5,"big":12345678901234567890,"n":100.0,"to":["ann@example.test"],"z":0}`
	id, argsHash := f.pendingApproval(t, f.callRaw(t, "mail__send", raw, ""))
	if argsHash != argsDigest(want) {
		t.Fatalf("args_hash %s is not the SHA-256 of %s", argsHash, want)
	}
	if _, err := f.approval.Decide(context.Background(), id, ApprovalDecision{OrgID: f.principal.OrgID, Decision: "approve", Actor: "synthetic-admin", ArgsHash: argsHash}); err != nil {
		t.Fatal(err)
	}
	if d := denial(t, f.callRaw(t, "mail__send", raw, id)); d != nil {
		t.Fatalf("the approved retry was refused: %+v", d)
	}
	got := f.sentArguments(t, "send")
	if len(got) != 1 || got[0] != want || argsDigest(got[0]) != argsHash {
		t.Fatalf("the upstream got %q; want one call with %s", got, want)
	}
}
