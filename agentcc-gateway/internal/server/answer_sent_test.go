package server

import (
	"bytes"
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

// writeProbe calls probe before the client gets the first byte.
type writeProbe struct {
	*httptest.ResponseRecorder
	probe func()
}

func (p *writeProbe) Write(b []byte) (int, error) {
	if p.probe != nil {
		p.probe()
		p.probe = nil
	}
	return p.ResponseRecorder.Write(b)
}

// A slow client keeps only what it still has to read, on the routes that pass an answer
// on as the provider sent it too.
func TestAPassedOnAnswerGivesItsMemoryBackBeforeTheClientReads(t *testing.T) {
	const size, last = 900_000, 10<<20 + 1 // last is what others leave for a new caller
	large := func(text string) string { return text + strings.Repeat(" ", size-len(text)) }
	reply := func(text string) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, large(text))
		}
	}
	audio := func(t *testing.T, r *http.Request) (*Server, *http.Request) {
		srv, _ := newOpenAIAudioTestServer(t, reply(`{"text":"words","duration":1}`), func(p *config.ProviderConfig) { p.Models = append(p.Models, "tts-1") })
		r.Header.Set("Authorization", "Bearer sk-openai-audio")
		return srv, r
	}
	assistants := func(t *testing.T, path string) (*Server, *http.Request) {
		r := httptest.NewRequest(http.MethodGet, path, nil)
		r.Header.Set("Authorization", "Bearer "+rnsAsstKey)
		return rnsAssistantsGateway(t, func(*http.Request) string { return large(rnsList(rnsFailedStep("words"))) }), r
	}
	for name, route := range map[string]struct {
		sent    int64 // bytes for each byte of the answer
		request func(t *testing.T) (*Server, *http.Request)
	}{
		"transcription": {3, func(t *testing.T) (*Server, *http.Request) {
			return audio(t, buildMultipartAudioRequest(t, "/v1/audio/transcriptions", "whisper-1", "clip.mp3", []byte("ID3-mp3-payload")))
		}},
		"translation": {3, func(t *testing.T) (*Server, *http.Request) {
			return audio(t, buildMultipartAudioRequest(t, "/v1/audio/translations", "whisper-1", "clip.mp3", []byte("ID3-mp3-payload")))
		}},
		"speech": {1, func(t *testing.T) (*Server, *http.Request) {
			r := httptest.NewRequest(http.MethodPost, "/v1/audio/speech", strings.NewReader(`{"model":"tts-1","input":"words","voice":"alloy"}`))
			r.Header.Set("Content-Type", "application/json")
			return audio(t, r)
		}},
		"decision": {3, func(t *testing.T) (*Server, *http.Request) {
			g := newDecisionGateway(t, decisionGatewayOptions{})
			g.upstream.reply = reply(decisionAnswer)
			r := httptest.NewRequest(http.MethodPost, "/v1/systemone", strings.NewReader(decisionSysBody))
			r.Header.Set("Authorization", "Bearer "+keyByok)
			r.Header.Set("Content-Type", "application/json")
			return g.srv, r
		}},
		"assistants": {3, func(t *testing.T) (*Server, *http.Request) {
			return assistants(t, "/v1/threads/thread_rns/runs/run_rns/steps")
		}},
		"a tool": {3, func(t *testing.T) (*Server, *http.Request) {
			srv := toolGateway(nil)(t, &toolUpstream{text: strings.Repeat("a", size)})
			return srv, mcpRequest(callTool)(t, srv, t.Context())
		}},
		"a tool on a stream to the client": {3, func(t *testing.T) (*Server, *http.Request) {
			srv := toolGateway(nil)(t, &toolUpstream{text: strings.Repeat("a", size)})
			srv.MCP().SetProtocol(streamAtOnce)
			return srv, mcpRequest(callTool)(t, srv, t.Context())
		}},
		"vector stores": {3, func(t *testing.T) (*Server, *http.Request) { return assistants(t, "/v1/vector_stores") }},
	} {
		t.Run(name, func(t *testing.T) {
			srv, r := route.request(t)
			memory := answer.NewMemory(1)
			defer fillWork(t, memory)()
			w := &writeProbe{ResponseRecorder: httptest.NewRecorder()}
			w.probe = func() {
				const text = 128 << 10
				need := int64(last) - route.sent*size - 128<<10
				ctx, done := answer.WithMemory(context.Background(), memory, "new", answer.Weight{Work: need / text})
				got := make(chan struct{})
				go func() {
					defer close(got)
					defer done()
					_, _ = answer.Read(ctx, &http.Response{Body: io.NopCloser(bytes.NewReader(make([]byte, text))), ContentLength: text}, text+1)
				}()
				select {
				case <-got:
				case <-time.After(2 * time.Second):
					t.Error("the answer holds the memory for the work on it while the client reads")
				}
			}
			answersTakeMemory(memory)(srv.httpServer.Handler).ServeHTTP(w, r)
			if w.Code != http.StatusOK || w.Body.Len() < size || w.probe != nil {
				t.Fatalf("answer = %d, %d bytes: %.200s", w.Code, w.Body.Len(), w.Body)
			}
		})
	}
}
