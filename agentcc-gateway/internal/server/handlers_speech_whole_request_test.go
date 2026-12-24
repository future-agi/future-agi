package server

import (
	"context"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// wholeRequestPlugin hands over the context that a plugin takes for the one of
// the whole request.
type wholeRequestPlugin struct{ got chan context.Context }

func (p wholeRequestPlugin) Name() string  { return "whole-request" }
func (p wholeRequestPlugin) Priority() int { return 997 }
func (p wholeRequestPlugin) ProcessRequest(ctx context.Context, _ *models.RequestContext) pipeline.PluginResult {
	p.got <- models.WholeRequest(ctx)
	return pipeline.ResultContinue()
}
func (p wholeRequestPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// The time to connect to the voice provider is limited, the session is not: a
// plugin that waits for the end of the request must not take one for the other.
func TestSpeechRelayTellsPluginsHowLongTheSessionIs(t *testing.T) {
	upstream, _ := startRecordingSpeechUpstream(t)
	off := false
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "voice", Key: "sk-voice", Owner: "platform", KeyType: "internal"}}
	cfg.Providers["deepgram"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "platform-key", APIFormat: "deepgram", AutoDiscover: &off}
	plugin := wholeRequestPlugin{got: make(chan context.Context, 1)}
	_, gateway := newSpeechBYOKGateway(t, cfg, tenant.NewStore(), plugin)

	conn, _, err := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		http.Header{"Authorization": {"Token sk-voice"}})
	if err != nil {
		t.Fatal(err)
	}
	session := <-plugin.got
	if deadline, limited := session.Deadline(); limited || session.Err() != nil {
		t.Fatalf("the session is open, and its context ends at %v (%v)", deadline, session.Err())
	}
	conn.Close()
	select {
	case <-session.Done():
	case <-time.After(5 * time.Second):
		t.Fatal("the session ended, and its context did not")
	}
}
