package byteplus

import (
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	video "github.com/futureagi/agentcc-gateway/internal/providers/video"
)

// The fetch budget is generous so that header delivery on a loaded runner can
// never consume it; the guard timeouts only bound a regression, they are not
// part of the assertion.
func TestFetch_BodyDeadlineReliable(t *testing.T) {
	flushed := make(chan struct{})
	a := testAdapter(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/warmup" {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		w.(http.Flusher).Flush()
		close(flushed)
		<-r.Context().Done()
	})
	raw := strings.TrimSuffix(a.base.String(), "/api/v3")

	// Establish TLS first so the handshake is not part of the fetch budget.
	warmCtx, stopWarmup := context.WithTimeout(context.Background(), 5*time.Second)
	defer stopWarmup()
	warmReq, err := http.NewRequestWithContext(warmCtx, http.MethodGet, raw+"/warmup", nil)
	if err != nil {
		t.Fatal(err)
	}
	warm, err := a.download.Do(warmReq)
	if err != nil {
		t.Fatal(err)
	}
	warm.Body.Close()
	if warm.StatusCode != http.StatusNoContent {
		t.Fatal(warm.StatusCode)
	}

	a.cfg.FetchTimeout = time.Second
	r, _, err := a.Fetch(context.Background(), video.ProviderRef{ProviderJobID: "cgt-test", Outputs: []video.OutputRef{{URL: raw}}}, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()

	// Headers were delivered, so the deadline must fire during the body read.
	select {
	case <-flushed:
	case <-time.After(5 * time.Second):
		t.Fatal("handler never flushed headers")
	}

	done := make(chan error, 1)
	go func() {
		_, readErr := io.ReadAll(r)
		done <- readErr
	}()
	select {
	case readErr := <-done:
		if !errors.Is(readErr, context.DeadlineExceeded) {
			t.Fatal(readErr)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("body read was not bounded by the fetch deadline")
	}
}
