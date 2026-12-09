package mcp

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
)

// Every run guard refusal (a stopped run, a run over its tool-call limit with
// on_breach stop, downgrade or pause) answers with ONE error type,
// payment_required, the type error-402-v1 lists agent_run_stopped under and
// the model path's agent_run_stopped already carries, and the same in-band
// answer (no JSON-RPC code, no status of its own).
func TestRunGuardRefusalsShareOneErrorType(t *testing.T) {
	cases := map[string]struct {
		code     string
		envelope string
		prior    bool
		stopped  bool
	}{
		"stopped run":        {code: "agent_run_stopped", stopped: true},
		"envelope stop":      {code: CodeEnvelopeExceeded, envelope: `{"defaults":{"max_calls":1},"on_breach":"stop"}`, prior: true},
		"envelope downgrade": {code: CodeEnvelopeExceeded, envelope: `{"defaults":{"max_calls":1},"on_breach":"downgrade"}`, prior: true},
		"envelope pause":     {code: CodeRunPaused, envelope: `{"defaults":{"max_calls":1},"on_breach":"pause"}`, prior: true},
		"zero cap pause":     {code: CodeRunPaused, envelope: `{"defaults":{"max_calls":0},"on_breach":"pause"}`},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			states := &rgStates{}
			if tc.stopped {
				states.stopped = map[string]string{"org-1/run-1": "operator"}
			}
			g := rgGuard(states, newRGCounter())
			org := rgOrg(t, tc.envelope, "")
			if tc.prior {
				first := rgCall(org, "run-1", "tc_1")
				if d := g.Check(first); d != nil {
					t.Fatal(d)
				}
				rgFinish(first, true)
			}
			d := g.Check(rgCall(org, "run-1", "tc_2"))
			if d == nil || d.Code != tc.code {
				t.Fatalf("denial = %+v, want %s", d, tc.code)
			}
			if d.Type != models.ErrTypePaymentRequired {
				t.Errorf("%s type = %q, want %q", tc.code, d.Type, models.ErrTypePaymentRequired)
			}
			if !d.InBand() || d.HTTPStatus != 0 || d.RetryAfterSec != 0 {
				t.Errorf("%s answer = rpc %d, status %d, retry-after %d; want the in-band answer", tc.code, d.RPCCode, d.HTTPStatus, d.RetryAfterSec)
			}
		})
	}
}

// The model path's stopped-run refusal is the same type, status 402.
func TestRunGuardModelPathStoppedRunIsTheSameType(t *testing.T) {
	e := agentbudget.ErrRunStopped("run-1", "operator")
	if e.Status != http.StatusPaymentRequired || e.Type != models.ErrTypePaymentRequired {
		t.Fatalf("model path agent_run_stopped = %d %s", e.Status, e.Type)
	}
}
