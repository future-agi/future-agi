package server

import (
	"bytes"
	"context"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/oklog/ulid/v2"
)

// The console's store (futureagi agentcc/services/mcp_tool_call_ingestion.py,
// _sanitize_text) rewrites a NUL to U+FFFD in every key and value of a held
// call's arguments. The stored call then no longer hashes to the approval's
// args_hash and the console offers deny only, so the admin route refuses an
// approve of such a call as not shown, whether the NUL is in a key or a value,
// at the top or deeper; a deny still works.

// reviewApprovalRows is an in-memory approval store for one test.
type reviewApprovalRows struct {
	mu   sync.Mutex
	rows map[string][]byte
}

func (s *reviewApprovalRows) Create(_ context.Context, key, _ string, raw []byte, _ time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.rows == nil {
		s.rows = map[string][]byte{}
	}
	s.rows[key] = append([]byte(nil), raw...)
	return nil
}

func (s *reviewApprovalRows) Load(_ context.Context, key string) ([]byte, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	raw, ok := s.rows[key]
	return raw, ok, nil
}

func (s *reviewApprovalRows) CompareSwap(_ context.Context, key string, old, next []byte, _ time.Time) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !bytes.Equal(s.rows[key], old) {
		return false, nil
	}
	s.rows[key] = append([]byte(nil), next...)
	return true, nil
}

func (s *reviewApprovalRows) List(context.Context, string) ([][]byte, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var out [][]byte
	for _, raw := range s.rows {
		out = append(out, raw)
	}
	return out, nil
}

func (s *reviewApprovalRows) ListPage(ctx context.Context, idx, _ string, _ int) ([][]byte, string, error) {
	rows, err := s.List(ctx, idx)
	return rows, "", err
}

// reviewMemGateway is w5Gateway with its approvals kept in memory: the same
// gateway, the same loopback MCP upstream serving mock__delete_repo behind
// an approval, and the same admin decision route.
func reviewMemGateway(t *testing.T) *w5HTTPFixture {
	t.Helper()
	org := "w5-http-" + ulid.Make().String()
	up, upURL := w5MockUpstream(t)
	s := newTenancyServer(t, nil)
	s.MCP().Registry().SetOrgSource(func(orgID string) mcp.MemberSource {
		_, pool, err := s.MCP().Tenancy().Resolve(orgID)
		if err != nil {
			return nil
		}
		return mcp.PoolMembers(pool, s.MCP().Registry().Separator())
	})
	codec, err := mcp.NewStateCodec([]string{"synthetic-review-state-material-not-a-real-secret"}, false)
	if err != nil {
		t.Fatal(err)
	}
	manager := mcp.NewApprovalManager(&reviewApprovalRows{}, codec, nil)
	deps := *s.MCP().Deps()
	deps.ClientFactory = func(cfg mcp.ClientConfig) (mcp.UpstreamClient, error) {
		if cfg.URL != upURL {
			return nil, errors.New("only the synthetic loopback MCP upstream is allowed")
		}
		return mcp.DefaultClientFactory(cfg)
	}
	deps.Approvals = manager
	deps.BearerVerifier = w5Bearer{org}
	deps.Pins = mcp.OrgPins{}
	s.MCP().SetDeps(deps)
	s.MCP().SetKeyAuth(w5Keys{org})
	f := &w5HTTPFixture{s: s, up: up, upURL: upURL, org: org, manager: manager}
	f.configure(t, "")
	deadline := time.Now().Add(3 * time.Second)
	for {
		w := serve(s, "GET", "/-/mcp/tools?org_id="+org, "", "Bearer mcp-admin")
		if strings.Contains(w.Body.String(), "delete_repo") {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("pool not ready: %s", w.Body.String())
		}
		time.Sleep(10 * time.Millisecond)
	}
	return f
}

// A NUL in an argument's key, at the top or nested in an object or in a
// list's object, is rewritten by the console's store: the admin route
// refuses the approve as not shown, and a deny still works.
func TestAdminRouteRefusesAnApproveOfAKeyTheConsoleStoreRewrites(t *testing.T) {
	for _, tc := range []struct {
		name string
		args map[string]any
	}{
		{"top-level key", map[string]any{"repo": "synthetic", "na\x00me": "x"}},
		{"nested key", map[string]any{"repo": "synthetic", "options": map[string]any{"na\x00me": "x"}}},
		{"key in a list's object", map[string]any{"repo": "synthetic", "items": []any{map[string]any{"\x00": "x"}}}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := reviewMemGateway(t)
			session := f.session(t, reviewPath, "w5-owner")
			id := f.reviewCall(t, session, tc.args, nil)
			hash, _ := f.reviewRecord(t, id)["args_hash"].(string)
			reviewRefused(t, f, id, f.reviewDecide(id, "approve", hash), "approval_args_not_shown")
			reviewDenies(t, f, id)
		})
	}
}

// A NUL in a nested value is rewritten by the console's store as well: the
// approve is refused as not shown, and a deny still works.
func TestAdminRouteRefusesAnApproveOfANestedValueTheConsoleStoreRewrites(t *testing.T) {
	f := reviewMemGateway(t)
	session := f.session(t, reviewPath, "w5-owner")
	id := f.reviewCall(t, session, map[string]any{"repo": "synthetic", "options": map[string]any{"name": "a\x00b"}}, nil)
	hash, _ := f.reviewRecord(t, id)["args_hash"].(string)
	reviewRefused(t, f, id, f.reviewDecide(id, "approve", hash), "approval_args_not_shown")
	reviewDenies(t, f, id)
}

// Keys the console's store keeps as they are stay approvable on the admin
// route: ASCII, accented, an emoji, U+FFFD itself and a tab, which the
// console shows as its escape.
func TestAdminRouteApprovesKeysTheConsoleStoreKeeps(t *testing.T) {
	for _, tc := range []struct {
		name string
		args map[string]any
	}{
		{"ascii key", map[string]any{"repo": "synthetic", "options": map[string]any{"name": "x"}}},
		{"accented key", map[string]any{"repo": "synthetic", "café": "x"}},
		{"emoji key", map[string]any{"repo": "synthetic", "options": map[string]any{"\U0001F600": "x"}}},
		{"replacement character key", map[string]any{"repo": "synthetic", "\ufffd": "x"}},
		{"tab key", map[string]any{"repo": "synthetic", "a\tb": "x"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := reviewMemGateway(t)
			session := f.session(t, reviewPath, "w5-owner")
			id := f.reviewCall(t, session, tc.args, nil)
			hash, _ := f.reviewRecord(t, id)["args_hash"].(string)
			if w := f.reviewDecide(id, "approve", hash); w.Code != 200 || !strings.Contains(w.Body.String(), `"status":"approved"`) {
				t.Fatalf("approve = %d %s", w.Code, w.Body.String())
			}
		})
	}
}
