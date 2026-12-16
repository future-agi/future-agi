package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
)

// When the provider's audio stream fails after a streamed speech response has
// started, the client gets an error event with a fixed message, and the
// operator log keeps the read error with its credentials removed. The read
// error here names a URL with a user and password in it, as a transport
// failure can.
func TestSpeechStreamReadFailureSendsFixedText(t *testing.T) {
	const upstreamPath = "/v1/audio/speech"
	const audio = "RIFF\x00synthetic-stream-audio\xff"
	const user = "synthetic-user"
	const password = "synthetic-pass-1234"
	const host = "speech-stream.invalid"
	const readDetail = "read failed"
	readFailure := fmt.Errorf(readDetail+" at https://"+user+":"+password+"@"+host+"/fixture: %w", io.ErrUnexpectedEOF)

	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost { // Ignore the registry's connectivity probe.
			http.NotFound(w, r)
			return
		}
		if r.URL.Path != upstreamPath {
			t.Error("unexpected upstream POST path")
			http.NotFound(w, r)
			return
		}
		// One byte short of the declared length: the gateway reads the audio,
		// then an unexpected EOF.
		w.Header().Set("Content-Type", "audio/wav")
		w.Header().Set("Content-Length", strconv.Itoa(len(audio)+1))
		io.WriteString(w, audio)
	}))
	defer up.Close()
	srv := createTestServer(t, up.URL)
	defer srv.asyncWorker.Stop()

	var body *observedSpeechBody
	provider, _ := srv.registry.GetProvider("openai")
	srv.registry.RegisterProvider("openai", &observedSpeechProvider{provider, func(_ context.Context, upstream io.ReadCloser) io.ReadCloser {
		body = &observedSpeechBody{ReadCloser: upstream, readError: func(err error) error {
			if !errors.Is(err, io.ErrUnexpectedEOF) {
				t.Errorf("expected a truncated upstream body, got %v", err)
				return err
			}
			return readFailure
		}}
		return body
	}}, []string{"tts-1"})

	logs := &safeBuffer{}
	old, out, flags, prefix := slog.Default(), log.Writer(), log.Flags(), log.Prefix()
	slog.SetDefault(slog.New(slog.NewJSONHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer func() {
		slog.SetDefault(old)
		log.SetOutput(out)
		log.SetFlags(flags)
		log.SetPrefix(prefix)
	}()
	r := httptest.NewRequestWithContext(t.Context(), http.MethodPost, "/v1/audio/speech/stream", strings.NewReader(`{"model":"tts-1","input":"fixture","voice":"alloy"}`))
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)

	if body == nil {
		t.Fatal("the speech stream did not read from the wrapped provider body")
	}
	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want the 200 the stream started with: %s", w.Code, w.Body.String())
	}

	// The client sees only the fixed message, and nothing of the read error.
	response := w.Body.String()
	if code, message := streamError(t, response); !strings.Contains(message, "failed to read speech stream") {
		t.Errorf("stream error = %s %q, want the fixed read failure message", code, message)
	}
	for _, marker := range []string{password, host, user, readDetail} {
		if strings.Contains(response, marker) {
			t.Errorf("client stream carries %q from the upstream read error", marker)
		}
	}

	// The operator log keeps the read error, without its password.
	capturedLogs := logs.String()
	if strings.Contains(capturedLogs, password) {
		t.Error("the upstream read error's password reached the logs")
	}
	found := false
	var logged string
	for _, line := range strings.Split(capturedLogs, "\n") {
		var record map[string]any
		if json.Unmarshal([]byte(line), &record) != nil || record["msg"] != "error reading audio stream" {
			continue
		}
		found = true
		logged, _ = record["error"].(string)
	}
	if !found {
		t.Fatal(`no "error reading audio stream" warning in the logs`)
	}
	if strings.Contains(logged, password) {
		t.Errorf("logged read error = %q, want its password removed", logged)
	}
	if !strings.Contains(logged, readDetail) || !strings.Contains(logged, host) {
		t.Errorf("logged read error = %q, want its text and host kept", logged)
	}
}
