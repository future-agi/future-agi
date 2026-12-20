package lifecycle

import (
	"context"
	"errors"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	provider "github.com/futureagi/agentcc-gateway/internal/providers/video"
	"github.com/futureagi/agentcc-gateway/internal/providers/video/videotest"
	"github.com/futureagi/agentcc-gateway/internal/video"
	"github.com/futureagi/agentcc-gateway/internal/video/artifacts"
	"github.com/futureagi/agentcc-gateway/internal/video/capability"
)

func TestInternalKeyProviderListVideoAccept(t *testing.T) {
	cfg := config.DefaultConfig().Video
	cfg.Enabled = true
	cfg.Store = "memory"
	cfg.Submit.SyncWait = 0
	cfg.Limits.OrgMaxActiveJobs = 100
	cfg.Providers = map[string]config.VideoProviderConfig{
		"byteplus": {
			Enabled:        true,
			Models:         []string{modelID},
			Region:         "ap-southeast-1",
			AccountRef:     "test-account",
			TariffRevision: capability.BytePlusRevision,
			Limits:         config.VideoProviderLimits{SubmitRPM: 1000, PollQPS: 1000, MaxActiveTasks: 100},
			Deadlines:      config.VideoProviderDeadlines{Submit: time.Second, Read: time.Second, Run: time.Hour, Reconcile: time.Second},
			Poll:           config.VideoProviderPoll{BaseInterval: time.Second},
		},
	}

	script := videotest.Script{
		Capabilities: capability.BytePlus(),
		Submit:       videotest.JSONReply(provider.SubmitResult{ProviderJobID: "upstream-1", ProviderState: "queued", Normalized: provider.StateQueued}),
	}
	script.Capabilities.PollMinInterval = time.Second
	fake := videotest.NewFakeProvider(script)
	t.Cleanup(fake.Close)

	adapters := provider.NewRegistry()
	if err := adapters.Register(fake.Adapter()); err != nil {
		t.Fatal(err)
	}
	blobs, err := artifacts.NewDisk(t.TempDir(), cfg.Artifacts.MaxBytes)
	if err != nil {
		t.Fatal(err)
	}
	clock := &testClock{now: time.Now().UTC().Truncate(time.Second)}
	s, err := New(Options{
		Config:    cfg,
		Store:     video.NewMemoryStoreWithOptions(video.StoreOptions{Now: clock.Now}),
		Adapters:  adapters,
		Artifacts: blobs,
		Clock:     clock,
	})
	if err != nil {
		t.Fatal(err)
	}

	req := provider.Request{
		Model:  "byteplus/" + modelID,
		Prompt: "a sunrise over mountains",
	}

	t.Run("denied internal key", func(t *testing.T) {
		rc := &models.RequestContext{
			Metadata: map[string]string{
				"org_id":                 "org-video-acl",
				"key_type":               "internal",
				"auth_allowed_providers": "other-video",
			},
		}
		_, err := s.Accept(context.Background(), rc, req, "idem-denied-1", nil)
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || apiErr.Status != http.StatusForbidden || apiErr.Code != "provider_not_allowed" {
			t.Fatalf("Accept err = %v, want 403 provider_not_allowed", err)
		}
	})

	for _, tc := range []struct {
		name string
		meta map[string]string
	}{
		{"allowed internal key", map[string]string{"org_id": "org-video-acl", "key_type": "internal", "auth_allowed_providers": "byteplus"}},
		{"unrestricted internal key", map[string]string{"org_id": "org-video-acl", "key_type": "internal"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := &models.RequestContext{Metadata: tc.meta}
			res, err := s.Accept(context.Background(), rc, req, "idem-pass-"+tc.name, nil)
			if err != nil {
				t.Fatalf("Accept err = %v, want nil", err)
			}
			if res.Job.ID == "" {
				t.Fatal("expected created video job ID")
			}
		})
	}
}
