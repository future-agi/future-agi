package cache

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/models"
	anthropictrans "github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
)

func TestMessagesEffortPartitionsCacheKey(t *testing.T) {
	req := makeReq("claude-sonnet-4", "explain caching")
	req.TranslatedFrom = "anthropic"

	keyFor := func(effort string) string {
		rc := models.AcquireRequestContext()
		t.Cleanup(rc.Release)
		rc.Model = req.Model
		rc.Request = req
		if effort != "" {
			rc.Metadata["messages_effort"] = effort
		}
		ns := namespaceWithRouting("default", rc)
		return BuildCacheKey(cache.NoOrgScope, ns, rc.Request)
	}

	noneKey := keyFor("")
	lowKey := keyFor("low")
	highKey := keyFor("high")

	if lowKey == highKey {
		t.Fatalf("different Messages effort levels shared cache key %q", lowKey)
	}
	if lowKey == noneKey || highKey == noneKey {
		t.Fatalf("effort-bearing Messages request shared cache key %q with unset effort", noneKey)
	}

	// Unset effort keeps the plain namespace unchanged.
	plain := BuildCacheKey(cache.NoOrgScope, "default", req)
	if noneKey != plain {
		t.Fatalf("unset effort changed plain cache key: got %q, want %q", noneKey, plain)
	}
}

func TestMessagesEffortExtractor(t *testing.T) {
	cases := []struct {
		name string
		body string
		want string
	}{
		{"none", `{"model":"claude-sonnet-4","max_tokens":64,"messages":[]}`, ""},
		{"effort low", `{"output_config":{"effort":"LOW"}}`, "low"},
		{"effort max", `{"output_config":{"effort":"max"}}`, "max"},
		{"thinking budget", `{"thinking":{"type":"enabled","budget_tokens":1024}}`, "low"},
		{"thinking high", `{"thinking":{"type":"enabled","budget_tokens":16384}}`, "high"},
	}
	for _, tc := range cases {
		if got := anthropictrans.MessagesEffort([]byte(tc.body)); got != tc.want {
			t.Errorf("%s: MessagesEffort = %q, want %q", tc.name, got, tc.want)
		}
	}
}
