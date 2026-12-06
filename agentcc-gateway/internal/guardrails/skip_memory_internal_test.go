package guardrails

import (
	"bytes"
	"encoding/json"
	"fmt"
	"log/slog"
	"strings"
	"testing"
)

// An admitted misconfigured check (fail_open warn, a monitor policy, or a
// check whose action does not block) is counted with reason="admitted" only;
// its name, which the organization chooses, is in the log line, capped.
func TestAdmittedReportLabelsAReasonAndCapsTheName(t *testing.T) {
	var buf bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&buf, nil)))
	t.Cleanup(func() { slog.SetDefault(previous) })
	sink := &misconfiguredSink{}

	reportMisconfigured(sink, "synthetic-org", strings.Repeat("n", 300), MisconfiguredWarn)

	if calls := sink.snapshot(); len(calls) != 1 || calls[0] != misconfiguredCounter+"{reason=admitted}" {
		t.Fatalf("counter calls = %v, want one labelled reason=admitted only", calls)
	}
	var record map[string]any
	if err := json.Unmarshal(bytes.TrimSpace(buf.Bytes()), &record); err != nil {
		t.Fatalf("log line is not one JSON record: %q", buf.String())
	}
	if record["guardrail"] != strings.Repeat("n", maxLoggedNameLen) {
		t.Fatalf("logged name %v, want the first %d bytes", record["guardrail"], maxLoggedNameLen)
	}
}

// The skipped-report memory reports a check once per org config revision. A
// newer revision (an edit, a disable and re-enable, a revert to an earlier
// config: the store gives each a new, larger revision) forgets that org's
// checks, and only that org's. An older revision, from a request that read the
// config before a change, reports nothing and changes nothing.
func TestSkipMemoryForgetsAnOrgOnARevisionChange(t *testing.T) {
	m := newMisconfiguredPolicy(MisconfiguredWarn)
	steps := []struct {
		org, check string
		revision   uint64
		want       bool
	}{
		{"org-a", "check", 1, true},
		{"org-a", "check", 1, false},
		{"org-a", "other", 1, true},
		{"org-b", "check", 7, true},
		{"org-a", "check", 2, true},  // the config changed
		{"org-a", "other", 2, true},  // every check of the org is reported again
		{"org-a", "check", 2, false}, // once
		{"org-a", "check", 1, false}, // a late request at the older revision
		{"org-a", "third", 1, false}, // ...reports nothing, not even a new name
		{"org-a", "other", 2, false}, // and leaves revision 2's history alone
		{"org-a", "check", 3, true},  // a revert gets a new revision
		{"org-b", "check", 7, false}, // another org keeps its memory
	}
	for i, s := range steps {
		if got := m.firstSkip(s.org, s.check, s.revision); got != s.want {
			t.Fatalf("step %d (%s/%s rev %d): firstSkip = %v, want %v", i, s.org, s.check, s.revision, got, s.want)
		}
	}
	// org-a holds "check" under revision 3, org-b holds "check": two entries.
	if m.skippedN != 2 {
		t.Fatalf("remembered %d checks, want 2", m.skippedN)
	}
}

// A late request cannot roll an org's report memory back through the plugin
// either: after a config change, a request still holding the old revision
// reports nothing, and the new revision's checks are not reported again.
func TestSkipMemoryIgnoresAnOlderRevisionThroughReports(t *testing.T) {
	records := misconfiguredRecords(t)
	m := newMisconfiguredPolicy(MisconfiguredWarn)
	m.reportSkipped("org", "check", 2)
	m.skipUnknownProvider("org", "provider-check", 2)
	m.reportSkipped("org", "check", 1)
	m.skipUnknownProvider("org", "provider-check", 1)
	m.reportSkipped("org", "check", 2)
	m.skipUnknownProvider("org", "provider-check", 2)
	if names := records(); len(names) != 2 {
		t.Fatalf("reported %v, want each check once", names)
	}
}

// At maxSkippedEntries remembered checks the memory is cleared before the next
// one is added, so it stays bounded and an earlier check is reported again.
func TestSkipMemoryIsClearedAtItsCap(t *testing.T) {
	m := newMisconfiguredPolicy(MisconfiguredWarn)
	for i := range maxSkippedEntries {
		if !m.firstSkip("org", fmt.Sprintf("check-%d", i), 1) {
			t.Fatalf("check %d reported as already seen", i)
		}
	}
	if m.skippedN != maxSkippedEntries {
		t.Fatalf("remembered %d checks, want %d", m.skippedN, maxSkippedEntries)
	}
	if m.firstSkip("org", "check-1", 1) {
		t.Fatal("a remembered check was reported again before the cap was passed")
	}
	if !m.firstSkip("org", "check-new", 1) {
		t.Fatal("a new check past the cap was not reported")
	}
	if m.skippedN != 1 || len(m.skipped) != 1 {
		t.Fatalf("after the cap: %d checks in %d orgs, want 1 in 1", m.skippedN, len(m.skipped))
	}
	if !m.firstSkip("org", "check-0", 1) {
		t.Fatal("a check from before the clear was not reported again")
	}
}

// The memory keeps hashes, not the names it was given.
func TestSkipMemoryKeepsNoNames(t *testing.T) {
	m := newMisconfiguredPolicy(MisconfiguredWarn)
	m.firstSkip("synthetic-org", "synthetic-check", 1)
	org := m.skipped[skipHash("synthetic-org")]
	if org == nil {
		t.Fatal("the org is not remembered under its hash")
	}
	if _, ok := org.checks[skipHash("synthetic-check")]; !ok || len(org.checks) != 1 {
		t.Fatalf("checks = %v, want the check's hash only", org.checks)
	}
}
