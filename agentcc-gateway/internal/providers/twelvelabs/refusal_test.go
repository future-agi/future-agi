package twelvelabs

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// Pegasus cannot call tools, so a request that declares tools or a
// tool_choice is refused before anything is sent, with the gateway's tool
// refusal, instead of being answered as if the tools were not there.
func TestToolsAndToolChoiceAreRefusedBeforeAnyUpstreamCall(t *testing.T) {
	cases := map[string]func(*models.ChatCompletionRequest){
		"tools": func(req *models.ChatCompletionRequest) {
			req.Tools = []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "lookup"}}}
		},
		"tool_choice": func(req *models.ChatCompletionRequest) {
			req.ToolChoice = json.RawMessage(`"auto"`)
		},
	}
	for name, withTools := range cases {
		t.Run(name, func(t *testing.T) {
			srv, hits := countingServer(t)
			p := newTestProvider(t, srv.URL)
			req := videoRequest(t)
			withTools(req)

			_, err := p.ChatCompletion(context.Background(), req)
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("error = %v, want an APIError", err)
			}
			if apiErr.Status != http.StatusBadRequest || apiErr.Code != "unsupported_tool_policy" || !apiErr.IsToolRefusal() {
				t.Errorf("got status %d code %q refusal=%v, want a marked 400 unsupported_tool_policy",
					apiErr.Status, apiErr.Code, apiErr.IsToolRefusal())
			}
			if strings.Contains(apiErr.Message, "lookup") {
				t.Errorf("message %q repeats request content", apiErr.Message)
			}

			chunks, errs := p.StreamChatCompletion(context.Background(), req)
			for range chunks {
			}
			if streamErr := <-errs; streamErr == nil {
				t.Error("the streamed request was not refused")
			}
			if got := hits.Load(); got != 0 {
				t.Errorf("the server received %d request(s) for a refused request", got)
			}
		})
	}
}

// A tool_choice of JSON null is an absent one, as elsewhere in the gateway, so
// it does not stop an ordinary Pegasus request.
func TestNullToolChoiceIsNotATool(t *testing.T) {
	_, err := translateAnalyzeRequest(func() *models.ChatCompletionRequest {
		req := videoRequest(t)
		req.ToolChoice = json.RawMessage(`null`)
		return req
	}())
	if err != nil {
		t.Errorf("a request with tool_choice null was refused: %v", err)
	}
}

// A redirect would carry the x-api-key header to the host the upstream names,
// so the provider does not follow one.
func TestRedirectsAreNotFollowed(t *testing.T) {
	var keyed atomic.Int32
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("x-api-key") != "" {
			keyed.Add(1)
		}
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(target.Close)
	origin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL+r.URL.Path, http.StatusTemporaryRedirect)
	}))
	t.Cleanup(origin.Close)

	p := newTestProvider(t, origin.URL)
	for call, callErr := range outboundCalls(t, p) {
		if callErr == nil {
			t.Errorf("%s succeeded through a redirect", call)
		} else if !errors.Is(callErr, netguard.ErrRedirectRefused) && !strings.Contains(callErr.Error(), "redirect") {
			t.Errorf("%s failed with %v, want the redirect refusal", call, callErr)
		}
	}
	if got := keyed.Load(); got != 0 {
		t.Errorf("the redirect target received the API key %d time(s)", got)
	}
}

// An upstream error message is passed on to the caller, so its length is
// bounded whether or not the body is TwelveLabs' JSON envelope.
func TestUpstreamErrorMessagesAreBounded(t *testing.T) {
	long := strings.Repeat("x", 5*maxErrorMessage)
	envelope, _ := json.Marshal(map[string]string{"code": "bad_request", "message": long})
	for name, body := range map[string][]byte{"json": envelope, "text": []byte(long)} {
		t.Run(name, func(t *testing.T) {
			apiErr := parseError(http.StatusBadRequest, body)
			if got, limit := len(apiErr.Message), maxErrorMessage+64; got > limit {
				t.Errorf("message is %d bytes, want at most %d", got, limit)
			}
		})
	}
}
