package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestKeyHandlersDoesNotRaceAKeyUpdate(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{})
	key, _ := ks.Create("initial", "initial", []string{"model"}, []string{"provider"}, map[string]string{"label": "initial"})
	h := NewKeyHandlers(ks, "admin")
	start := make(chan struct{})
	var wg sync.WaitGroup
	for worker := 0; worker < 4; worker++ {
		wg.Add(1)
		go func(worker int) {
			defer wg.Done()
			<-start
			for i := 0; i < 100; i++ {
				if worker == 0 {
					value := fmt.Sprint(i)
					if _, err := ks.Update(key.ID, &value, &value, []string{"model"}, []string{"provider"}, map[string]string{"label": value}); err != nil {
						t.Error(err)
						return
					}
					continue
				}
				method, handler, body := http.MethodGet, h.GetKey, ""
				if worker == 2 {
					handler = h.ListKeys
				}
				if worker == 3 {
					method, handler, body = http.MethodPut, h.UpdateKey, `{"name":"updated","owner":"updated","metadata":{"label":"updated"}}`
				}
				req := httptest.NewRequest(method, "/-/keys?key_id="+key.ID, strings.NewReader(body))
				req.Header.Set("Authorization", "Bearer admin")
				rec := httptest.NewRecorder()
				handler(rec, req)
				if rec.Code != http.StatusOK || !json.Valid(rec.Body.Bytes()) {
					t.Errorf("admin response: %d %s", rec.Code, rec.Body.String())
				}
			}
		}(worker)
	}
	close(start)
	wg.Wait()
}
