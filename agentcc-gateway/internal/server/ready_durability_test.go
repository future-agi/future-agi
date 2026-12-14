package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

func TestReadyHandler_StateStoreDurabilityDetail(t *testing.T) {
	s := &Server{}
	s.ready.Store(true)

	// Without durability probe set: preserves legacy minimal response.
	w := httptest.NewRecorder()
	s.readyHandler(w, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if w.Code != http.StatusOK {
		t.Fatalf("default /readyz = %d %q", w.Code, w.Body.String())
	}
	var defaultPayload struct {
		Status     string                       `json:"status"`
		StateStore *redisstate.DurabilityReport `json:"state_store"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &defaultPayload); err != nil {
		t.Fatalf("decode default /readyz: %v (body=%s)", err, w.Body.String())
	}
	if defaultPayload.Status != "ready" || defaultPayload.StateStore != nil {
		t.Fatalf("default /readyz = %d %q", w.Code, w.Body.String())
	}

	// With durability probe set: includes state_store detail and preserves readiness status code.
	report := &redisstate.DurabilityReport{
		Durable:                 false,
		Status:                  redisstate.DurabilitySnapshotOnly,
		Reason:                  "rdb_only_without_aof",
		Stores:                  redisstate.DependentStores(false),
		MaxMemoryPolicy:         "noeviction",
		AOFEnabled:              false,
		RDBLastBGSaveStatus:     "ok",
		RDBChangesSinceLastSave: 3,
		RDBLastSaveTime:         1700000000,
		ProbeSource:             "info+config",
	}
	s.SetStateStoreDurability(report)

	w2 := httptest.NewRecorder()
	s.readyHandler(w2, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if w2.Code != http.StatusOK {
		t.Fatalf("ready /readyz status = %d, want 200", w2.Code)
	}
	var payload struct {
		Status     string                       `json:"status"`
		StateStore *redisstate.DurabilityReport `json:"state_store"`
	}
	if err := json.Unmarshal(w2.Body.Bytes(), &payload); err != nil {
		t.Fatalf("decode /readyz: %v (body=%s)", err, w2.Body.String())
	}
	if payload.Status != "ready" || payload.StateStore == nil {
		t.Fatalf("unexpected payload: %+v", payload)
	}
	if payload.StateStore.Status != redisstate.DurabilitySnapshotOnly || payload.StateStore.Durable {
		t.Fatalf("unexpected state_store: %+v", payload.StateStore)
	}
	if len(payload.StateStore.Stores) != 5 {
		t.Fatalf("expected 5 dependent stores, got %v", payload.StateStore.Stores)
	}
}
