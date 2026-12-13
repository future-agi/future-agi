package mcp

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/meter"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// TestRedactedRecordDoesNotHashToItsApproval: with an org redactor on, the
// tool-call record keeps the approval-gated call's canonical arguments with
// their strings redacted, so the stored arguments no longer hash to the
// approval's args_hash. The console then shows them as not matching the
// fingerprint and offers only Deny. A redactor that changes no string
// leaves the record hashing to the approval.
func TestRedactedRecordDoesNotHashToItsApproval(t *testing.T) {
	raw := json.RawMessage(`{"to":["ann@example.test"],"subject":"Hi <team>","amount":10.5,"big":12345678901234567890}`)
	canonical, err := CanonicalApprovalBytes(raw)
	if err != nil {
		t.Fatal(err)
	}
	argsHash := approvalHash(canonical)

	emails := privacy.New(privacy.ModePatterns, []privacy.PatternConfig{{Name: "email", Pattern: `[a-z]+@example\.test`}})
	full := privacy.New(privacy.ModeFull, nil)
	for name, r := range map[string]*privacy.Redactor{"patterns": emails, "full": full} {
		stored := meter.Content(canonical, meter.ModeFull, r)
		if !strings.Contains(string(stored), "[REDACTED") {
			t.Fatalf("%s: the record was not redacted: %s", name, stored)
		}
		if h, err := CanonicalApprovalArgs(stored); err != nil || h == argsHash {
			t.Fatalf("%s: the redacted record %s hashes to the approval's args_hash (%s, %v)", name, stored, h, err)
		}
	}

	unmatched := privacy.New(privacy.ModePatterns, []privacy.PatternConfig{{Name: "sk", Pattern: `sk-[a-z0-9]+`}})
	stored := meter.Content(canonical, meter.ModeFull, unmatched)
	if h, err := CanonicalApprovalArgs(stored); err != nil || h != argsHash {
		t.Fatalf("a redactor that changed nothing made the record %s hash to %s, not %s (%v)", stored, h, argsHash, err)
	}
}
