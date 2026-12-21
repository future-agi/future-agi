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
