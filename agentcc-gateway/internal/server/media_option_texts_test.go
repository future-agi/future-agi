package server

import (
	"context"
	"fmt"
	"net/http"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ownMedia is a provider that gets every option, and one that gets none.
var ownMedia = map[string]config.ProviderConfig{
	"own":   {APIFormat: "openai", Models: []string{"takes-all"}, PassUnknownOptions: true},
	"other": {APIFormat: "openai", Models: []string{"takes-none"}},
}

var mediaTextRoutes = map[string]string{
	"/v1/audio/speech":        `{"model":%q,"input":"good day","voice":"alloy","x":[%s]}`,
	"/v1/audio/speech/stream": `{"model":%q,"input":"good day","voice":"alloy","x":[%s]}`,
	"/v1/images/generations":  `{"model":%q,"prompt":"a ferry","x":[%s]}`,
}

// newMediaGateway is newRequestCheckGateway with ownMedia, whose upstream makes pictures and
// speech.
func newMediaGateway(t *testing.T, setup postBlockSetup) (*postBlockGateway, *upstreamCalls) {
	t.Helper()
	calls := &upstreamCalls{}
	setup.extraProviders = ownMedia
	setup.upstream = func(w http.ResponseWriter, r *http.Request) {
		calls.record(w, r)
		if strings.HasSuffix(r.URL.Path, "/images/generations") {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"created":1,"data":[{"b64_json":"QUJD"}]}`))
			return
		}
		w.Header().Set("Content-Type", "audio/mpeg")
		_, _ = w.Write([]byte("sound"))
	}
	return newPostBlockGateway(t, setup), calls
}

// The view of a speech request is made for a policy of its key and for a check that may
// read it, before the first plugin runs. Without one, its first reader makes it.
func TestTheViewOfASpeechRequestIsMadeForItsReader(t *testing.T) {
	enabled := func(name string) map[string]*tenant.GuardrailCheck {
		return map[string]*tenant.GuardrailCheck{name: {Enabled: true, Action: "block", ConfidenceThreshold: 0.1}}
	}
	reads, marked := &getsView{}, &requestOnlyCheck{}
	checks := map[string]guardrails.Guardrail{"reads": reads, "marked": marked, "secret-detection": secrets.New(nil)}
	for name, tc := range map[string]struct {
		setup postBlockSetup
		made  bool
	}{
		"no check":               {postBlockSetup{}, false},
		"the key's policy":       {postBlockSetup{keyPolicies: nativePolicy("enforce", requestCheck, "block")}, true},
		"a marked check":         {postBlockSetup{checks: checks, orgChecks: enabled("marked")}, false},
		"a check without a mark": {postBlockSetup{checks: checks, orgChecks: enabled("reads")}, true},
		"a rule without a mark":  {postBlockSetup{checks: checks, requestRule: "reads"}, true},
		"secret-detection":       {postBlockSetup{checks: checks, orgChecks: enabled("secret-detection")}, true},
	} {
		for _, path := range []string{"/v1/audio/speech", "/v1/audio/speech/stream"} {
			view := &madeView{}
			tc.setup.plugins = []pipeline.Plugin{view}
			reads.got, marked.got = false, false
			g, calls := newMediaGateway(t, tc.setup)
			if code, answer := g.do(t, path, fmt.Sprintf(mediaTextRoutes[path], "takes-all", `"say it"`)); code != http.StatusOK || calls.count() != 1 {
				t.Fatalf("%s, %s: HTTP %d after %d calls: %s", path, name, code, calls.count(), answer)
			}
			if view.there != tc.made || view.made != tc.made || !view.dropped || marked.got || reads.got != strings.Contains(name, "without a mark") {
				t.Errorf("%s, %s: there at the first plugin %v, made %v, want %v; its wait ended %v; the marked check got it %v, the other one %v", path, name, view.there, view.made, tc.made, view.dropped, marked.got, reads.got)
			}
		}
	}
}

// The texts in the options get room when a check of the caller reads them, and count only
// when they go to the provider.
func TestTheTextsOfOptionsGetRoom(t *testing.T) {
	const limit = 1 << 20
	for path, body := range mediaTextRoutes {
		for name, tc := range map[string]struct {
			setup   postBlockSetup
			model   string
			texts   int
			refused bool
		}{
			"a check reads them":           {postBlockSetup{orgRequestCheck: requestCheck}, "takes-all", 2000, false},
			"a check reads too many":       {postBlockSetup{orgRequestCheck: requestCheck}, "takes-all", 20_000, true},
			"a rule reads too many":        {postBlockSetup{requestRule: requestCheck}, "takes-all", 20_000, true},
			"a policy reads too many":      {postBlockSetup{keyPolicies: nativePolicy("enforce", requestCheck, "block")}, "takes-all", 20_000, true},
			"no check":                     {postBlockSetup{}, "takes-all", 20_000, false},
			"they do not go to a provider": {postBlockSetup{orgRequestCheck: requestCheck}, "takes-none", 20_000, false},
		} {
			if tc.setup.keyPolicies != nil && strings.Contains(path, "/images/") {
				continue // such a policy refuses each picture request
			}
			g, calls := newMediaGateway(t, tc.setup)
			g.srv.httpServer.Handler = middleware.MaxInFlightBodyBytes(limit, 0, 0, 0, 0)(g.srv.httpServer.Handler)
			code, answer := g.do(t, path, fmt.Sprintf(body, tc.model, strings.Repeat(`"say it",`, tc.texts-1)+`"say it"`))
			if refused := code == http.StatusRequestEntityTooLarge && strings.Contains(answer, `"too_many_entries"`) && strings.Contains(answer, "20000, and at most"); refused != tc.refused || calls.count() == 0 != tc.refused || !refused && code != http.StatusOK {
				t.Errorf("%s, %s: HTTP %d after %d calls: %.300s", path, name, code, calls.count(), answer)
			}
			if tc.refused {
				if got := g.entry(t)["error_code"]; got != "too_many_entries" {
					t.Errorf("%s, %s: the request log has the error %v", path, name, got)
				}
			}
		}
	}
}

// lateReader reads the view of a request after the guardrails, as its first reader.
type lateReader struct{ texts []string }

func (*lateReader) Name() string  { return "late-reader" }
func (*lateReader) Priority() int { return 1000 }
func (l *lateReader) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	l.texts = nil
	for _, message := range rc.SelectedGuardrailRequest().Messages {
		l.texts = append(l.texts, string(message.Content))
	}
	return pipeline.ResultContinue()
}
func (*lateReader) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// The view of a speech request is what the caller sent, also for a reader that comes after
// a check has rewritten the request.
func TestALateReaderOfASpeechRequestGetsWhatTheCallerSent(t *testing.T) {
	late := &lateReader{}
	g, calls := newMediaGateway(t, postBlockSetup{orgRequestCheck: requestCheck, requestAction: "redact", plugins: []pipeline.Plugin{late}})
	for _, path := range []string{"/v1/audio/speech", "/v1/audio/speech/stream"} {
		body := `{"model":"takes-all","input":"write to alice@example.com","voice":"alloy","x":["and to bob@example.com"]}`
		if code, answer := g.do(t, path, body); code != http.StatusOK {
			t.Fatalf("%s: HTTP %d: %s", path, code, answer)
		}
		if want := []string{`"write to alice@example.com"`, `"and to bob@example.com"`}; !slices.Equal(late.texts, want) {
			t.Errorf("%s: the reader got %q, want %q", path, late.texts, want)
		}
		if sent := calls.bodies[len(calls.bodies)-1]; strings.Contains(sent, "alice") || strings.Contains(sent, "bob") {
			t.Errorf("%s: the provider got %s", path, sent)
		}
	}
}
