package lifecycle

import (
	"context"
	"encoding/json"
	"maps"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	provider "github.com/futureagi/agentcc-gateway/internal/providers/video"
	"github.com/futureagi/agentcc-gateway/internal/providers/video/videotest"
	"github.com/futureagi/agentcc-gateway/internal/video"
)

// A video leaves exactly its final cost in each budget, under the name it was
// reserved with: the short one in a config-file budget, the full one in an
// org's. A job that an older gateway reserved has only its full name.
func TestSettlementUsesTheNameOfTheReservation(t *testing.T) {
	const full = "byteplus/" + modelID
	for _, tc := range []struct {
		name   string
		tokens float64
		older  bool
	}{
		{"cheaper than reserved", 1000, false},
		{"dearer than reserved", 10_000_000, false},
		{"reserved by an older gateway", 1000, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			done := completed()
			done.Usage.Lines[0].Quantity = tc.tokens
			f := setup(t, videotest.Script{Poll: []videotest.Reply{videotest.JSONReply(done)}, Fetch: videotest.Reply{Body: videotest.MP4()}})
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.EndpointType = "video"
			rc.Metadata["org_id"], rc.Metadata["auth_key_id"], rc.Metadata["key_type"] = "org-a", "key-a", "byok"
			node, err := json.Marshal([]video.BudgetReservation{{Global: true, Level: "global_key", Key: "ci", Period: "total"}})
			if err != nil {
				t.Fatal(err)
			}
			rc.Metadata[models.MetadataVideoGlobalScopes] = string(node)
			r, err := f.s.Accept(ctx, rc, provider.Request{Model: full, Prompt: "x", DurationSeconds: 5}, video.NewID(), []video.BudgetReservation{{Level: "key", Key: "ci", Period: "total"}})
			if err != nil {
				t.Fatal(err)
			}
			inNode := modelID
			if tc.older {
				inNode = full
				reserved := r.Job.ReservedMicros
				keys, err := f.redis.Redis().Keys(ctx, f.prefix+"budget::global_key:*").Result()
				if err != nil || len(keys) != 1 {
					t.Fatal(keys, err)
				}
				f.redis.Redis().HDel(ctx, keys[0], "model:"+modelID)
				f.redis.Redis().HSet(ctx, keys[0], "model:"+full, reserved)
				if n, err := f.redis.Redis().HDel(ctx, f.prefix+"job:"+r.Job.ID, "budget_model").Result(); n != 1 || err != nil {
					t.Fatal(n, err)
				}
			}
			f.tick(t)
			f.clock.Advance(2 * time.Second)
			f.tick(t)
			j := f.job(t, r.Job.ID)
			if j.SettlementState != video.SettlementSettled || j.SettledMicros <= 0 || (j.SettledMicros > j.ReservedMicros) != (tc.name == "dearer than reserved") {
				t.Fatalf("state %s, reserved %d, settled %d", j.SettlementState, j.ReservedMicros, j.SettledMicros)
			}
			for _, b := range []struct{ org, level, model string }{{"org-a", "key", full}, {"", "global_key", inNode}} {
				total, spend, ok := f.budget.GetSpend(b.org, b.level, "ci", "total")
				want := map[string]float64{b.model: float64(j.SettledMicros) / 1e6}
				if !ok || !maps.Equal(spend, want) || total != want[b.model] {
					t.Errorf("%s: total %v, by model %v, want %v", b.level, total, spend, want)
				}
			}
		})
	}
}
