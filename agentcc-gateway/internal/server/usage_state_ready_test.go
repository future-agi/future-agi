package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http/httptest"
	"testing"
)

// A replica that never reached the Redis with the usage pauses would refuse
// every request, so it must not replace one that serves. Once it has answered,
// an outage is reported and does not take all replicas out together.
func TestReadyWaitsForTheFirstAnswerOfTheUsageState(t *testing.T) {
	var state error
	s := &Server{}
	s.ready.Store(true)
	s.SetUsageState(func(context.Context) error { return state })

	for _, step := range []struct {
		name   string
		state  error
		code   int
		status string
		usage  any
	}{
		{"never answered", errors.New("no server"), 503, "not_ready", nil},
		{"answers", nil, 200, "ready", nil},
		{"outage later", errors.New("no server"), 200, "ready", "degraded"},
		{"answers again", nil, 200, "ready", nil},
	} {
		state = step.state
		w := httptest.NewRecorder()
		s.readyHandler(w, httptest.NewRequest("GET", "/readyz", nil))
		var body map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
			t.Fatalf("%s: %v", step.name, err)
		}
		if w.Code != step.code || body["status"] != step.status || body["usage_state"] != step.usage {
			t.Errorf("%s: %d %s", step.name, w.Code, w.Body)
		}
	}
}

// A gateway that does not find the platform's usage pauses serves, and says so.
func TestReadySaysThatTheUsagePausesAreNotFound(t *testing.T) {
	missing := true
	s := &Server{}
	s.ready.Store(true)
	s.SetUsageStateMissing(func() bool { return missing })
	for _, want := range []any{"not_found", nil} {
		w := httptest.NewRecorder()
		s.readyHandler(w, httptest.NewRequest("GET", "/readyz", nil))
		var body map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
			t.Fatal(err)
		}
		if w.Code != 200 || body["status"] != "ready" || body["usage_state"] != want {
			t.Errorf("not found %v: %d %s", missing, w.Code, w.Body)
		}
		missing = false
	}
}
