package mcp

import (
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp/meter"
)

func resultHas(raw json.RawMessage, part string) bool { return strings.Contains(string(raw), part) }

func TestLongCallsPlaces(t *testing.T) {
	l := newLongCalls(3, 2)
	enter := func(org, want string) func() {
		t.Helper()
		leave, full := l.enter(org)
		if full != want || (leave == nil) != (want != "") {
			t.Fatalf("%s: %q, want %q", org, full, want)
		}
		return leave
	}
	first := enter("a", "")
	enter("a", "")
	enter("a", "This gateway lets 2 tool calls of an organization take longer at once")
	other := enter("b", "") // a's calls do not take b's
	enter("c", "This gateway lets 3 tool calls take longer at once")
	first()
	enter("c", "")
	other()
	enter("a", "")
	enter("a", "This gateway lets 2 tool calls of an organization take longer at once")
}

func TestATimeLimitInWords(t *testing.T) {
	for d, want := range map[time.Duration]string{
		102 * time.Millisecond: "0.1 seconds", 3 * time.Millisecond: "0.1 seconds", time.Second: "1 second",
		30*time.Second + 40*time.Millisecond: "30 seconds", 290 * time.Second: "290 seconds", 12345 * time.Second: "12345 seconds",
	} {
		if got := inWords(d); got != want {
			t.Errorf("%s reads %q, want %q", d, got, want)
		}
	}
}

// A call whose time nobody set goes on while it has a place. One without a place ends
// at the limit and says why, and so does each call whose time is set.
func TestACallGoesOnWhileItHasAPlace(t *testing.T) {
	const limit = 200 * time.Millisecond
	const late = "tool call failed: the server gave no answer within 0.2 seconds. Its work may still be going on there"
	answer := make(chan struct{})
	slow := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.onCall = func(fakeRequest, func(any)) (any, *RPCError) {
			<-answer
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "report"}}}, nil
		}
	})
	start := func(cfg ClientConfig) (*Server, string) {
		s, session := gatewayWith(t, "slow", slow, cfg, 0)
		s.toolTimeout, s.long = limit, newLongCalls(4, 1)
		return s, session
	}
	refused := func(s *Server, session, want string) {
		t.Helper()
		_, obj := denialOf(t, callGateway(t, s, session, "slow_echo", "", nil))
		if obj.Message != want || obj.Metadata.(map[string]any)["attribution"] != "timeout" {
			t.Errorf("a call over its time: %+v, want attribution timeout and %q", obj, want)
		}
	}

	s, session := start(ClientConfig{})
	got := make(chan *Message, 1)
	go func() { got <- callGateway(t, s, session, "slow_echo", "", nil) }()
	running := func() int {
		s.long.mu.Lock()
		defer s.long.mu.Unlock()
		return s.long.running
	}
	for began := time.Now(); running() != 1; time.Sleep(5 * time.Millisecond) {
		if time.Since(began) > 10*time.Second {
			t.Fatal("the call took no place after its limit")
		}
	}
	refused(s, session, late+". This gateway lets one tool call of an organization take longer at once")

	set, setSession := start(ClientConfig{Call: CallSettings{Timeout: limit}})
	refused(set, setSession, late)
	operators, operatorsSession := gatewayWith(t, "slow", slow, ClientConfig{}, limit)
	refused(operators, operatorsSession, late)

	close(answer)
	if resp := <-got; resp.Error != nil || !resultHas(resp.Result, `"report"`) || resultHas(resp.Result, `"isError":true`) {
		t.Errorf("the call with a place got %s %+v, want the tool's answer", resp.Result, resp.Error)
	}
	if n := running(); n != 0 {
		t.Errorf("%d places are left after the calls", n)
	}

	unset, unsetSession := start(ClientConfig{Call: CallSettings{Timeout: limit, TimeoutDefault: true}})
	unset.long.ofOrg = 0
	if resp := callGateway(t, unset, unsetSession, "slow_echo", "", nil); !resultHas(resp.Result, `"report"`) {
		t.Errorf("a call in time got %s, want the tool's answer", resp.Result)
	}
}

// An organization's server without timeout_ms has the default time in its own settings.
func TestACallOfAServerWithTheDefaultTimeGoesOn(t *testing.T) {
	slow := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) { f.onCall = slowCall(600 * time.Millisecond) })
	cfg := ClientConfig{Call: CallSettings{Timeout: 200 * time.Millisecond, TimeoutDefault: true}}
	s, session := gatewayWith(t, "slow", slow, cfg, 0)
	s.long = newLongCalls(1, 1)
	if resp := callGateway(t, s, session, "slow_echo", "", nil); !resultHas(resp.Result, "slow ok") {
		t.Errorf("got %s, want the tool's answer", resp.Result)
	}
}

// A call that went on past its time and then failed is recorded with its own cause, and
// one that found no place as a timeout.
func TestTheRecordOfACallThatWentOn(t *testing.T) {
	h := newMeterHarness(t)
	h.onHook(attribute("full"))
	h.s.toolTimeout = time.Nanosecond
	for _, tc := range []struct {
		places int
		tool   string
		want   meter.Class
	}{
		{1, "up_broken", meter.Class{Outcome: OutcomeError, ErrorClass: "unknown", ErrorOrigin: "upstream", ErrorCode: "upstream_error"}},
		// It answers only after the call has ended: an answer in time is recorded as it.
		{0, "up_slow", meter.Class{Outcome: OutcomeTimeout, ErrorClass: "timeout", ErrorOrigin: "upstream", ErrorCode: "upstream_error"}},
	} {
		h.sink.reset()
		h.s.long = newLongCalls(tc.places, tc.places)
		h.call(t, tc.tool, nil)
		rec := h.sink.only(t)
		got := meter.Class{Outcome: rec.Outcome, ErrorClass: string(rec.ErrorClass), ErrorOrigin: string(rec.ErrorOrigin), ErrorCode: rec.ErrorCode}
		if got != tc.want {
			t.Errorf("%d places: recorded as %+v (%s), want %+v", tc.places, got, rec.ErrorMessage, tc.want)
		}
	}
}
