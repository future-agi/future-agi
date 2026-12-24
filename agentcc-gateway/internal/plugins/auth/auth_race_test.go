package auth

import (
	"context"
	"fmt"
	"sync"
	"testing"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

func TestProcessRequestDoesNotRaceAKeyUpdate(t *testing.T) {
	ks := authpkg.NewKeyStore(config.AuthConfig{})
	key, raw := ks.Create("initial", "initial", []string{"model"}, []string{"provider"}, map[string]string{"label": "initial"})
	p := New(ks, true)
	start := make(chan struct{})
	var wg sync.WaitGroup
	for worker := 0; worker < 8; worker++ {
		wg.Add(1)
		go func(writer bool) {
			defer wg.Done()
			<-start
			for i := 0; i < 500; i++ {
				if writer {
					value := fmt.Sprint(i)
					if _, err := ks.Update(key.ID, &value, &value, []string{"model"}, []string{"provider"}, map[string]string{"label": value}); err != nil {
						t.Error(err)
						return
					}
				} else {
					rc := models.AcquireRequestContext()
					rc.Model = "model"
					rc.Metadata["authorization"] = "Bearer " + raw
					result := p.ProcessRequest(context.Background(), rc)
					if result.Action != pipeline.Continue {
						t.Errorf("auth failed: %+v", result)
					}
					if rc.Metadata["auth_key_name"] == "" || rc.Metadata["auth_key_owner"] == "" || rc.Metadata["key_label"] == "" || rc.Metadata["auth_allowed_providers"] != "provider" {
						t.Error("missing request identity or ACL")
					}
					if rc.Metadata["auth_key_name"] != rc.Metadata["auth_key_owner"] || rc.Metadata["auth_key_name"] != rc.Metadata["key_label"] {
						t.Error("request mixed key updates")
					}
					rc.Release()
				}
			}
		}(worker%2 == 0)
	}
	close(start)
	wg.Wait()
}

// The checks of a fallback's model and provider read the key's lists while an
// update replaces them. Run with -race.
func TestFallbackAdmissionDoesNotRaceAKeyUpdate(t *testing.T) {
	ks := authpkg.NewKeyStore(config.AuthConfig{})
	key, raw := ks.Create("k", "o", []string{"model"}, []string{"provider"}, nil)
	p := New(ks, true)
	scheduled, ok := ks.BindScheduledKey(context.Background(), ks.Lookup(raw).ScheduledIdentity())
	if !ok {
		t.Fatal("the scheduled key was not bound")
	}
	for name, ctx := range map[string]context.Context{
		"request":       context.Background(),
		"scheduled job": scheduled,
	} {
		t.Run(name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata["auth_key_id"] = key.ID
			done := make(chan struct{})
			go func() {
				defer close(done)
				for i := 0; i < 500; i++ {
					if _, err := ks.Update(key.ID, nil, nil, []string{"model"}, []string{"provider"}, map[string]string{"n": fmt.Sprint(i)}); err != nil {
						t.Error(err)
						return
					}
				}
			}()
			for i := 0; i < 500; i++ {
				if err := p.AdmitModel(ctx, rc, "model"); err != nil {
					t.Fatalf("allowed model refused: %v", err)
				}
				if err := p.AdmitProvider(ctx, rc, "provider"); err != nil {
					t.Fatalf("allowed provider refused: %v", err)
				}
				if p.AdmitModel(ctx, rc, "other") == nil || p.AdmitProvider(ctx, rc, "other") == nil {
					t.Fatal("a model or provider outside the key's lists was admitted")
				}
			}
			<-done
		})
	}
}
