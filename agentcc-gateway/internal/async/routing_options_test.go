package async

import (
	"context"
	"encoding/json"
	"slices"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestJobSnapshotAndJSONPreserveRoutingOptions(t *testing.T) {
	store := NewStore()
	origRouting := &models.RoutingOptions{
		Provider: &models.ProviderPrefs{
			Only:   []string{"openai"},
			Ignore: []string{"anthropic"},
			Order:  []string{"openai", "azure"},
		},
		Models:     []string{"gpt-4o", "gpt-4o-mini"},
		Route:      "fallback",
		Plugins:    json.RawMessage(`[{"id":"web"}]`),
		Transforms: json.RawMessage(`["middle-out"]`),
	}
	job := &Job{
		ID:           "job-routing-opts",
		Status:       StatusQueued,
		EndpointType: "chat",
		Routing:      origRouting,
		CreatedAt:    time.Now().UTC(),
		ExpiresAt:    time.Now().UTC().Add(time.Hour),
	}
	store.Put(job)

	snap := store.Get(job.ID)
	if snap == nil || snap.Routing == nil || snap.Routing.Provider == nil {
		t.Fatal("expected job snapshot with routing options")
	}
	if !slices.Equal(snap.Routing.Provider.Only, []string{"openai"}) {
		t.Fatalf("snapshot Provider.Only = %v, want [openai]", snap.Routing.Provider.Only)
	}
	if !slices.Equal(snap.Routing.Models, []string{"gpt-4o", "gpt-4o-mini"}) {
		t.Fatalf("snapshot Models = %v, want [gpt-4o gpt-4o-mini]", snap.Routing.Models)
	}

	// Mutating the snapshot must not alias the stored job's routing options.
	snap.Routing.Provider.Only[0] = "mutated"
	snap2 := store.Get(job.ID)
	if !slices.Equal(snap2.Routing.Provider.Only, []string{"openai"}) {
		t.Fatalf("stored Provider.Only mutated via snapshot: %v", snap2.Routing.Provider.Only)
	}

	// JSON round-trip preserves routing for cross-replica shared stores.
	encoded, err := json.Marshal(snap2)
	if err != nil {
		t.Fatalf("marshal job: %v", err)
	}
	var decoded Job
	if err := json.Unmarshal(encoded, &decoded); err != nil {
		t.Fatalf("unmarshal job: %v", err)
	}
	if decoded.Routing == nil || decoded.Routing.Provider == nil {
		t.Fatal("decoded job missing routing options")
	}
	if !slices.Equal(decoded.Routing.Provider.Only, []string{"openai"}) {
		t.Fatalf("decoded Provider.Only = %v, want [openai]", decoded.Routing.Provider.Only)
	}
	if !slices.Equal(decoded.Routing.Provider.Ignore, []string{"anthropic"}) {
		t.Fatalf("decoded Provider.Ignore = %v, want [anthropic]", decoded.Routing.Provider.Ignore)
	}
	if decoded.Routing.Route != "fallback" {
		t.Fatalf("decoded Route = %q, want fallback", decoded.Routing.Route)
	}
	if string(decoded.Routing.Plugins) != `[{"id":"web"}]` {
		t.Fatalf("decoded Plugins = %s, want [{\"id\":\"web\"}]", decoded.Routing.Plugins)
	}
	if string(decoded.Routing.Transforms) != `["middle-out"]` {
		t.Fatalf("decoded Transforms = %s, want [\"middle-out\"]", decoded.Routing.Transforms)
	}
}

func TestWorkerPassesRoutingOptionsInContext(t *testing.T) {
	store := NewStore()
	gotCh := make(chan *models.RoutingOptions, 2)
	execFn := func(ctx context.Context) (*Execution, error) {
		gotCh <- RoutingOptionsFromContext(ctx)
		routing := RoutingOptionsFromContext(ctx)
		if routing != nil && routing.Provider != nil && len(routing.Provider.Only) > 0 {
			routing.Provider.Only[0] = "mutated"
			if reRead := RoutingOptionsFromContext(ctx); reRead == nil || reRead.Provider == nil || reRead.Provider.Only[0] == "mutated" {
				t.Errorf("RoutingOptionsFromContext aliased backing struct: %+v", reRead)
			}
		}
		return &Execution{Response: &models.ChatCompletionResponse{ID: "resp-1", Model: "gpt-4o"}}, nil
	}
	worker := NewWorker(store, WorkerConfig{MaxWorkers: 1})
	worker.Start()
	defer worker.Stop()

	worker.Submit(&Job{
		ID:           "job-with-routing",
		Status:       StatusQueued,
		EndpointType: "chat",
		Request:      &models.ChatCompletionRequest{Model: "gpt-4o"},
		Routing: &models.RoutingOptions{
			Provider: &models.ProviderPrefs{Only: []string{"openai"}},
			Route:    "fallback",
		},
		Exec:      execFn,
		CreatedAt: time.Now(),
		ExpiresAt: time.Now().Add(time.Hour),
	})

	select {
	case got := <-gotCh:
		if got == nil || got.Provider == nil || !slices.Equal(got.Provider.Only, []string{"openai"}) {
			t.Fatalf("worker routing Provider.Only = %+v, want [openai]", got)
		}
		if got.Route != "fallback" {
			t.Fatalf("worker routing Route = %q, want fallback", got.Route)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for job with routing options")
	}
}
