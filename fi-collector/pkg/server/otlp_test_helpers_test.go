package server

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
)

const (
	testProjectID = "11111111-1111-4111-8111-111111111111"
	testOrgID     = "99999999-9999-4999-8999-999999999999"
)

// payloadUsage records EmitIngestion payload bytes.
type payloadUsage struct {
	mu    sync.Mutex
	bytes []int64
}

func (u *payloadUsage) EmitIngestion(_ string, _, _ int, b int64, _ string) {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.bytes = append(u.bytes, b)
}

func postTestOTLP(t *testing.T, srv *Server, orgID, projectID string, body []byte) {
	t.Helper()
	r := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(body))
	r.Header.Set("Content-Type", "application/x-protobuf")
	r = r.WithContext(auth.WithResolvedContext(r.Context(), &auth.ResolveResult{
		OrgID:       orgID,
		WorkspaceID: "88888888-8888-4888-8888-888888888888",
		Projects:    map[string]string{"agent-proj": projectID},
	}, "test-key"))
	w := httptest.NewRecorder()
	srv.handleHTTPTraces(w, r)
	if w.Code != http.StatusOK {
		t.Fatalf("POST /v1/traces status=%d body=%s", w.Code, w.Body.String())
	}
}
