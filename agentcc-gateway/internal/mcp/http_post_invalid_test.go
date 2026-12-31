package mcp

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// A message with an id that is neither a request nor a response is an invalid
// request, and an answer to a badly typed one does not show Go's own types.
func TestPostRefusesAMessageThatIsNoRequestOrResponse(t *testing.T) {
	s := newTestServer(t)
	t.Cleanup(s.Close)
	for _, tc := range []struct {
		body string
		code int    // of the JSON-RPC error; 0: accepted
		id   string // of the error, "" for none
	}{
		{`{"jsonrpc":"2.0","id":1}`, ErrCodeInvalidRequest, "1"},
		{`{"jsonrpc":"2.0","id":"a","params":{}}`, ErrCodeInvalidRequest, `"a"`},
		{`{"jsonrpc":"2.0","id":1,"method":5}`, ErrCodeParse, ""},
		{`{"jsonrpc":2,"id":1,"method":"ping"}`, ErrCodeParse, ""},
		{`{"jsonrpc":"2.0","id":1,"result":{}}`, 0, ""},
		{`{"jsonrpc":"2.0","id":1,"result":null}`, 0, ""},
		{`{"jsonrpc":"2.0","id":1,"error":{"code":-32601,"message":"no"}}`, 0, ""},
	} {
		r := httptest.NewRequest(http.MethodPost, "/mcp", strings.NewReader(tc.body))
		r.Header.Set("Content-Type", "application/json")
		r.Header.Set("Accept", "application/json, text/event-stream")
		w := httptest.NewRecorder()
		s.HandlePost(w, r)
		if tc.code == 0 {
			if w.Code != http.StatusAccepted {
				t.Errorf("%s: status = %d, want 202: %s", tc.body, w.Code, w.Body.String())
			}
			continue
		}
		var got struct {
			ID    json.RawMessage `json:"id"`
			Error *RPCError       `json:"error"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil || got.Error == nil {
			t.Errorf("%s: status %d, no JSON-RPC error: %s", tc.body, w.Code, w.Body.String())
			continue
		}
		if got.Error.Code != tc.code || string(got.ID) != tc.id {
			t.Errorf("%s: error %d for id %s, want %d for %s", tc.body, got.Error.Code, got.ID, tc.code, tc.id)
		}
		for _, internal := range []string{"Go struct", "Go value", "Message.", "unmarshal"} {
			if strings.Contains(got.Error.Message, internal) {
				t.Errorf("%s: the message shows %q: %s", tc.body, internal, got.Error.Message)
			}
		}
	}
}
