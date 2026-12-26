package toolperm

import (
	"context"
	"encoding/json"
	"path"
	"slices"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/testutil/toolentries"
)

func listed(patterns []string, name string) bool {
	return slices.ContainsFunc(patterns, func(p string) bool { ok, _ := path.Match(p, name); return ok })
}

// Whatever a provider can take an entry for, a list of allowed tools has it and a list of
// denied ones has not. An entry passes that no list of an earlier version let through only
// where a custom tool, or one of type builtin_function, has a name that the list allows.
func TestAListHoldsForEachFormOfAnEntry(t *testing.T) {
	entries := toolentries.Entries()
	if len(entries) < 2720 {
		t.Fatalf("%d entries", len(entries))
	}
	for _, rule := range []struct {
		mode  string
		names []string
	}{
		{"allowlist", []string{"get_weather"}},
		{"allowlist", []string{"get_*"}},
		{"allowlist", []string{"web_search"}},
		{"allowlist", []string{"$web_search"}},
		{"allowlist", []string{"custom"}},
		{"allowlist", []string{"builtin_function"}},
		{"denylist", []string{"delete_all"}},
		{"denylist", []string{"$web_search"}},
		{"denylist", []string{"custom"}},
		{"denylist", []string{"delete_all", "web_search", "builtin_function"}},
	} {
		names := make([]any, len(rule.names))
		for i, name := range rule.names {
			names[i] = name
		}
		check := New("tools", map[string]any{"mode": rule.mode, "tools": names, "apply_to": "request"})
		passed := 0
		for _, entry := range entries {
			req := requestWithTools(t, "["+entry+"]")
			got := check.Check(context.Background(), &guardrails.CheckInput{Request: req})
			sent, _ := json.Marshal(req.Tools[0])
			allow := rule.mode == "allowlist"
			before, _ := toolentries.Read([]byte(entry), false, true)
			known := before.Type
			if known == "" || known == "function" {
				known = before.Name
			}
			if !got.Pass {
				// What was sent before and harms nothing goes on, but for an entry that says two
				// things or, under a list of allowed ones, has its type in other letters.
				readings, clear := req.Tools[0].Readings()
				if listed(rule.names, known) == allow && clear && !slices.ContainsFunc(readings, func(tool models.Tool) bool {
					return tool.ContradictsItsType() || listed(rule.names, tool.Capability()) != allow || !allow && listed(rule.names, tool.OwnName())
				}) {
					t.Errorf("%s %v refuses %s: %s", rule.mode, rule.names, entry, got.Message)
				}
				continue
			}
			passed++
			for _, tool := range toolentries.Readings(sent) {
				named := listed(rule.names, tool.Name) || tool.Type != "" && tool.Type != "function" && listed(rule.names, tool.Type)
				if named != allow {
					t.Errorf("%s %v sends %s, which can be %+v", rule.mode, rule.names, sent, tool)
				}
			}
			if exact, _ := toolentries.Read(sent, true, true); listed(rule.names, known) != allow && exact.Type != "custom" && exact.Type != "builtin_function" {
				t.Errorf("%s %v sends %s, which was refused before", rule.mode, rule.names, sent)
			}
		}
		if passed == 0 {
			t.Errorf("%s %v lets nothing through", rule.mode, rule.names)
		}
	}
}

// An audit writes down what it finds and stops nothing.
func TestAnAuditOfAnEntryWithAMemberTwice(t *testing.T) {
	audit := New("tools", map[string]any{"mode": "audit", "tools": "delete_all"})
	got := audit.Check(context.Background(), &guardrails.CheckInput{Request: requestWithTools(t, `[{"type":"custom","custom":{"name":"get_weather","Name":"delete_all"}}]`)})
	if matched, _ := got.Details["matched_tools"].([]string); !got.Pass || !slices.Equal(matched, []string{"delete_all"}) {
		t.Errorf("%+v", got)
	}
}

// An entry with very many members is refused at once, and a request that has ended is not
// read on.
func TestAnEntryWithVeryManyMembers(t *testing.T) {
	check := New("tools", map[string]any{"mode": "denylist", "tools": "delete_all"})
	input := &guardrails.CheckInput{Request: requestWithTools(t, "["+toolentries.Large(200_000)+"]")}
	started := time.Now()
	if got := check.Check(context.Background(), input); got.Pass || time.Since(started) > 20*time.Second {
		t.Errorf("%+v after %s", got, time.Since(started))
	}
	audit := New("tools", map[string]any{"mode": "audit", "tools": "delete_all"})
	if got := audit.Check(context.Background(), input); !got.Pass || time.Since(started) > 40*time.Second {
		t.Errorf("an audit: %+v after %s", got, time.Since(started))
	}
	ended, end := context.WithCancel(context.Background())
	end()
	if got := check.Check(ended, &guardrails.CheckInput{Request: requestWithTools(t, `[{"type":"custom","custom":{"name":"a"}}]`)}); got.Pass || got.Err == nil {
		t.Errorf("after the end of the request: %+v", got)
	}
}
