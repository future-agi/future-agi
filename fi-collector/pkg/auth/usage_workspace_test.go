package auth

import (
	"context"
	"encoding/json"
	"log/slog"
	"strings"
	"testing"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

const goldenOrg = "00000000-0000-4000-8000-0000000000a1"

func newTestEmitter(t *testing.T) (*UsageEmitter, *redis.Client, *miniredis.Miniredis) {
	t.Helper()
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	return NewUsageEmitter(rdb, nil, slog.Default(), 0), rdb, mr
}

func streamFields(t *testing.T, rdb *redis.Client) []map[string]string {
	t.Helper()
	msgs, err := rdb.XRange(context.Background(), usageStreamKey, "-", "+").Result()
	if err != nil {
		t.Fatal(err)
	}
	out := make([]map[string]string, len(msgs))
	for i, m := range msgs {
		out[i] = map[string]string{}
		for k, v := range m.Values {
			out[i][k] = v.(string)
		}
	}
	return out
}

// Every event a request can make names the workspace of the key that sent it,
// and is otherwise the event of a request without one.
func TestUsageEventsNameTheWorkspaceOfTheKey(t *testing.T) {
	const workspace = "22222222-2222-4222-8222-222222222222"
	owner := UsageOwner{OrgID: goldenOrg, WorkspaceID: workspace}
	emits := map[string]func(u *UsageEmitter, owner UsageOwner){
		"plain": func(u *UsageEmitter, owner UsageOwner) { u.EmitIngestionFor(owner, 2, 3, 500, "trace") },
	}
	for _, mode := range []string{"storage", "tracing_events"} {
		for name, emit := range emits {
			t.Run(mode+"/"+name, func(t *testing.T) {
				event := func(owner UsageOwner) (map[string]string, map[string]any) {
					t.Helper()
					u, rdb, _ := newTestEmitter(t)
					setTracingMode(t, rdb, goldenOrg, mode)
					emit(u, owner)
					events := streamFields(t, rdb)
					if len(events) != 1 {
						t.Fatalf("%d events, want 1", len(events))
					}
					var properties map[string]any
					if err := json.Unmarshal([]byte(events[0]["properties"]), &properties); err != nil {
						t.Fatalf("properties %q: %v", events[0]["properties"], err)
					}
					return events[0], properties
				}
				with, properties := event(owner)
				without, before := event(UsageOwner{OrgID: goldenOrg})
				if properties["workspace_id"] != workspace {
					t.Fatalf("workspace_id = %v, want %s", properties["workspace_id"], workspace)
				}
				if _, named := before["workspace_id"]; named || strings.Contains(without["properties"], "workspace") {
					t.Fatalf("a request without a workspace names one: %s", without["properties"])
				}
				if got := strings.Replace(with["properties"], `,"workspace_id":"`+workspace+`"`, "", 1); got != without["properties"] {
					t.Fatalf("the workspace changed other properties: %s, without it %s", got, without["properties"])
				}
				for _, field := range []string{"event_id", "org_id", "event_type", "amount"} {
					if with[field] != without[field] {
						t.Fatalf("%s = %q with a workspace, %q without", field, with[field], without[field])
					}
				}
			})
		}
	}
}

func TestWithWorkspaceKeepsTheJSONValid(t *testing.T) {
	for _, id := range []string{"plain", `quote " and \ backslash`, "line\nend", "\u00e4"} {
		var properties map[string]any
		if err := json.Unmarshal([]byte(withWorkspace(`{"spans":1}`, id)), &properties); err != nil || properties["workspace_id"] != id || properties["spans"] != 1.0 {
			t.Fatalf("%q: %v, %v", id, properties, err)
		}
	}
}
