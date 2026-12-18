package mcp

import (
	"context"
	"encoding/json"
	"slices"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"
)

type memoryApprovalStore struct {
	mu      sync.Mutex
	records map[string][]byte
}

func newMemoryApprovalStore() *memoryApprovalStore {
	return &memoryApprovalStore{records: make(map[string][]byte)}
}

func (m *memoryApprovalStore) Create(_ context.Context, _, id string, raw []byte, _ time.Duration) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	cp := make([]byte, len(raw))
	copy(cp, raw)
	m.records[id] = cp
	return nil
}

func (m *memoryApprovalStore) Load(_ context.Context, id string) ([]byte, bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	raw, ok := m.records[id]
	if !ok {
		return nil, false, nil
	}
	cp := make([]byte, len(raw))
	copy(cp, raw)
	return cp, true, nil
}

func (m *memoryApprovalStore) CompareSwap(_ context.Context, id string, expected, updated []byte, _ time.Time) (bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	cur, ok := m.records[id]
	if !ok || string(cur) != string(expected) {
		return false, nil
	}
	cp := make([]byte, len(updated))
	copy(cp, updated)
	m.records[id] = cp
	return true, nil
}

func (m *memoryApprovalStore) List(_ context.Context, _ string) ([][]byte, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	out := make([][]byte, 0, len(m.records))
	for _, raw := range m.records {
		cp := make([]byte, len(raw))
		copy(cp, raw)
		out = append(out, cp)
	}
	return out, nil
}

func (m *memoryApprovalStore) ListPage(_ context.Context, _, _ string, limit int) ([][]byte, string, error) {
	all, err := m.List(context.Background(), "")
	if err != nil {
		return nil, "", err
	}
	if limit > 0 && len(all) > limit {
		return all[:limit], "", nil
	}
	return all, "", nil
}

// TestVirtualBundleMembersOnlyAndWritePendingApproval verifies the runtime
// contract for a persisted Virtual MCP bundle at /mcp/v/<slug>:
// 1. tools/list returns ONLY tools from bundle members (excluding unbundled org servers).
// 2. A read-only tool on a trusted server executes without requiring approval.
// 3. A write tool is held as pending approval ("approval_required") without reaching upstream.
func TestVirtualBundleMembersOnlyAndWritePendingApproval(t *testing.T) {
	yes, no := true, false
	f := newVSFixture(t, "")
	f.Registry().RegisterServer("github", []Tool{
		{
			Name:        "list_repos",
			Description: "List repositories",
			InputSchema: json.RawMessage(`{"type":"object"}`),
			Annotations: &ToolAnnotations{ReadOnlyHint: &yes, DestructiveHint: &no},
		},
		{
			Name:        "create_issue",
			Description: "Create repository issue",
			InputSchema: json.RawMessage(`{"type":"object"}`),
			Annotations: &ToolAnnotations{ReadOnlyHint: &no, DestructiveHint: &no},
		},
	})
	f.Registry().RegisterServer("linear", []Tool{
		{
			Name:        "list_issues",
			Description: "List issues",
			InputSchema: json.RawMessage(`{"type":"object"}`),
			Annotations: &ToolAnnotations{ReadOnlyHint: &yes, DestructiveHint: &no},
		},
	})
	// Connected in the org, but deliberately excluded from the bundle members.
	f.Registry().RegisterServer("slack", []Tool{
		{
			Name:        "post_message",
			Description: "Post message to Slack",
			InputSchema: json.RawMessage(`{"type":"object"}`),
			Annotations: &ToolAnnotations{ReadOnlyHint: &no, DestructiveHint: &no},
		},
	})

	store := newMemoryApprovalStore()
	codec, err := NewStateCodec([]string{"synthetic-virtual-bundle-state-key-material"}, false)
	if err != nil {
		t.Fatal(err)
	}
	mgr := NewApprovalManager(store, codec, nil)
	deps := *f.Deps()
	deps.Approvals = mgr
	f.SetDeps(deps)

	reachedUpstream := map[string]int{}
	f.hookObserver = func(hook string, cc *CallContext) {
		if hook == hookCallUpstream && cc.Tool.ExposedName != "" {
			reachedUpstream[cc.Tool.ExposedName]++
		}
	}

	raw, err := json.Marshal(map[string]any{
		"mcp": map[string]any{
			"enabled": true,
			"servers": map[string]any{
				"github": map[string]any{"url": "https://api.github.com/mcp", "trusted_annotations": true},
				"linear": map[string]any{"url": "https://mcp.linear.app/mcp", "trusted_annotations": true},
				"slack":  map[string]any{"url": "https://mcp.slack.com/mcp", "trusted_annotations": true},
			},
			"virtual_servers": map[string]any{
				"ops-bundle": map[string]any{
					"id":          "vs_01M4ZEB9E0J3AADR85Z4T4499A",
					"title":       "Ops Bundle",
					"description": "Virtual MCP bundle composing github, linear",
					"members":     []string{"github", "linear"},
					"mode":        "direct",
					"naming":      "prefixed",
					"access":      map[string]any{"default_for_org": true},
					"approval":    map[string]any{"require": "write", "validity": "once"},
				},
			},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	f.cfg = orgConfig(t, string(raw))

	// 1. tools/list on /mcp/v/ops-bundle exposes only chosen members.
	names := f.toolNames(t, "ops-bundle", nil)
	sort.Strings(names)
	want := []string{"github__create_issue", "github__list_repos", "linear__list_issues"}
	if !slices.Equal(names, want) {
		t.Fatalf("tools/list on /mcp/v/ops-bundle = %v, want %v (must exclude unbundled slack)", names, want)
	}

	// Unbundled server's tool must be rejected cleanly.
	requireUnknownTool(t, f.callResult(t, "ops-bundle", "slack__post_message", nil), "slack__post_message")
	if reachedUpstream["slack__post_message"] != 0 {
		t.Fatalf("unbundled tool reached upstream: %d", reachedUpstream["slack__post_message"])
	}

	// 2. Read-only tool on trusted member bypasses approval and reaches upstream hook.
	_ = f.callResult(t, "ops-bundle", "github__list_repos", nil)
	if reachedUpstream["github__list_repos"] != 1 {
		t.Fatalf("read-only tool upstream count = %d, want 1", reachedUpstream["github__list_repos"])
	}

	// 3. Write tool is blocked behind pending approval (does not reach upstream).
	writeResp := f.callResult(t, "ops-bundle", "github__create_issue", nil)
	if reachedUpstream["github__create_issue"] != 0 {
		t.Fatalf("write tool reached upstream without approval: %d", reachedUpstream["github__create_issue"])
	}
	obj := denial(t, writeResp)
	if obj == nil || obj.Code != "approval_required" {
		t.Fatalf("write call denial = %+v, want approval_required", obj)
	}
	pending, err := store.List(context.Background(), f.principal.OrgID)
	if err != nil || len(pending) != 1 {
		t.Fatalf("expected 1 pending approval record, got len=%d err=%v", len(pending), err)
	}
	if !strings.Contains(string(pending[0]), `"status":"pending"`) {
		t.Fatalf("expected pending approval record, got %s", string(pending[0]))
	}
}
