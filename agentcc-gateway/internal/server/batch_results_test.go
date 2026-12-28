package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"runtime/debug"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// resultsGateway keeps batches in memory, which has room for the results of two.
type resultsGateway struct {
	t    *testing.T
	srv  *Server
	held chan struct{} // an item with the text "hold" runs until it closes, also after a cancel
}

func withResultsGateway(t *testing.T, test func(t *testing.T, g resultsGateway)) {
	synctest.Test(t, func(t *testing.T) {
		srv, _ := newSharedStoreReplica(t, "http://provider.invalid", nil, "", func(cfg *config.Config) { cfg.Server.MaxInFlightBodyBytes = 1 << 20 })
		srv.batchProcessor.Stop()
		held := make(chan struct{})
		srv.batchProcessor = batch.NewProcessor(func(_ context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			if string(req.Messages[0].Content) == `"hold"` {
				<-held
			}
			text, _ := json.Marshal(strings.Repeat("x", 108<<10))
			return &models.ChatCompletionResponse{ID: "c", Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: text}}}}, nil, nil
		}, batch.WithKeyStore(srv.keyStore, true))
		defer srv.batchProcessor.Stop()
		srv.bodyBudget.ResultsMayUse(1, 1<<30, 1<<30, 0)
		test(t, resultsGateway{t, srv, held})
	})
}

// submit is the id of a new batch, or the refusal. It has 11 results of 108 KB: those of two
// batches fill the room, and only after the last item of the second one.
func (g resultsGateway) submit(idempotencyKey string) (id string, w *httptest.ResponseRecorder) {
	g.t.Helper()
	item := `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`
	w = doReplicaHTTP(g.srv, http.MethodPost, "/v1/batches", replicaOwnerToken, strings.NewReader(`{"requests":[`+strings.Repeat(item+",", 10)+item+`]}`), map[string]string{"Idempotency-Key": idempotencyKey})
	var accepted struct {
		ID string `json:"batch_id"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &accepted)
	synctest.Wait() // it has ended
	return accepted.ID, w
}

func (g resultsGateway) fill() (ids [2]string) {
	g.t.Helper()
	for i := range ids {
		if ids[i], _ = g.submit([]string{"a", "b"}[i]); ids[i] == "" {
			g.t.Fatalf("batch %d was refused", i+1)
		}
	}
	return ids
}

func (g resultsGateway) read(route, token, id string) int {
	return doReplicaHTTP(g.srv, http.MethodGet, route+id, token, nil, nil).Code
}

func (g resultsGateway) refused(when string) {
	g.t.Helper()
	id, w := g.submit("")
	if id != "" || w.Code != http.StatusServiceUnavailable || w.Header().Get("Retry-After") != "30" || !strings.Contains(w.Body.String(), "keeps the results of earlier batches") {
		g.t.Errorf("%s: %d, Retry-After %q, %.300s; want 503 with 30", when, w.Code, w.Header().Get("Retry-After"), w.Body)
	}
}

// One worker polls and reads twice, while another one with the same key submits.
func TestResultsStayAMinuteAfterTheyWereRead(t *testing.T) {
	withResultsGateway(t, func(t *testing.T, g resultsGateway) {
		ids := g.fill()
		g.refused("nobody has read the results")
		g.read("/v1/batches/", replicaOwnerToken, ids[0])
		time.Sleep(50 * time.Second)
		g.refused("read 50 s ago")
		if code := g.read("/v1/batches/", replicaOwnerToken, ids[0]); code != http.StatusOK {
			t.Errorf("the second read: %d", code)
		}
		time.Sleep(20 * time.Second)
		g.refused("read again 20 s ago")
		time.Sleep(30 * time.Second) // Retry-After
		g.refused("read again 50 s ago")
		time.Sleep(30 * time.Second)
		if id, w := g.submit("a"); id != ids[0] {
			t.Errorf("a repeat of the batch that can go: %d %.300s", w.Code, w.Body)
		}
		if id, w := g.submit(""); id == "" {
			t.Fatalf("after Retry-After: %d %.300s", w.Code, w.Body)
		}
		for i, want := range []int{http.StatusNotFound, http.StatusOK} {
			if code := g.read("/v1/batches/", replicaOwnerToken, ids[i]); code != want {
				t.Errorf("batch %d reads %d, want %d", i+1, code, want)
			}
		}
		if _, w := g.submit("a"); w.Code != http.StatusConflict {
			t.Errorf("the key of a batch that is gone: %d %.300s, want 409", w.Code, w.Body)
		}
	})
}

// cutWriter fails from its write number cut on.
type cutWriter struct {
	*httptest.ResponseRecorder
	writes, cut int
}

func (w *cutWriter) Write(p []byte) (int, error) {
	if w.writes++; w.writes == w.cut {
		return 0, errors.New("the client is gone")
	}
	return w.ResponseRecorder.Write(p)
}

func TestAReadThatDidNotArriveDoesNotCount(t *testing.T) {
	withResultsGateway(t, func(t *testing.T, g resultsGateway) {
		ids := g.fill()
		get := func(id string, cut int) (writes int) {
			w := &cutWriter{ResponseRecorder: httptest.NewRecorder(), cut: cut}
			defer func() {
				_ = recover() // http.ErrAbortHandler
				if writes = w.writes; w.Code != http.StatusOK || cut > 0 && writes != cut {
					t.Errorf("the read answers %d in %d writes", w.Code, writes)
				}
			}()
			r := httptest.NewRequest(http.MethodGet, "/v1/batches/"+id, nil)
			r.Header.Set("Authorization", "Bearer "+replicaOwnerToken)
			g.srv.httpServer.Handler.ServeHTTP(w, r)
			return
		}
		last := get(ids[0], 0)
		time.Sleep(time.Minute)
		if id, w := g.submit(""); id == "" {
			t.Fatalf("a read to the end does not count: %d %.300s", w.Code, w.Body)
		}
		for _, cut := range []int{2, last} {
			get(ids[1], cut)
			time.Sleep(time.Minute)
			g.refused(fmt.Sprintf("cut in write %d of %d", cut, last))
		}
		get(ids[1], 0)
		time.Sleep(50 * time.Second)
		get(ids[1], 2)
		time.Sleep(50 * time.Second)
		g.refused("cut in a second read")
		time.Sleep(10 * time.Second)
		if id, w := g.submit(""); id == "" {
			t.Errorf("a minute after the second read: %d %.300s", w.Code, w.Body)
		}
	})
}

func TestAReadOfTheConsoleDoesNotCount(t *testing.T) {
	withResultsGateway(t, func(t *testing.T, g resultsGateway) {
		ids := g.fill()
		for _, id := range ids {
			if code := g.read("/-/batches/", replicaAdminToken, id+"?org_id=alpha"); code != http.StatusOK {
				t.Fatalf("the control plane reads %d", code)
			}
		}
		time.Sleep(10 * time.Minute)
		g.refused("only the control plane has read them")
	})
}

// Items that wait for one of the places of all batches got the memory for their results
// before that. The results of those that ran meanwhile count when a place is free.
func TestItemsThatWaitForAPlaceDoNotFillTheMemory(t *testing.T) {
	withResultsGateway(t, func(t *testing.T, g resultsGateway) {
		const atOnce, result int64 = 4, 113 << 10
		answer, _ := json.Marshal(strings.Repeat("x", 100<<10))
		var done atomic.Int64
		g.srv.batchProcessor = batch.NewProcessor(func(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			time.Sleep(time.Second)
			done.Add(1)
			return &models.ChatCompletionResponse{ID: "c", Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: answer}}}}, nil, nil
		}, batch.WithKeyStore(g.srv.keyStore, true), batch.WithItemLimit(int(atOnce), 0))
		defer g.srv.batchProcessor.Stop()
		ids := make([]string, 6)
		for i := range ids {
			var w *httptest.ResponseRecorder
			if ids[i], w = g.submit(""); w.Code != http.StatusAccepted {
				t.Fatalf("batch %d = %d %s", i, w.Code, w.Body)
			}
		}
		time.Sleep(5 * time.Minute)
		ended := 0
		for _, id := range ids {
			if b, _ := g.srv.batchProcessor.Get(id); b.GetCompletedAt() != nil {
				ended++
			}
			g.srv.batchProcessor.Cancel(id) // else its items wait after the test
		}
		// The results have half of 1 MiB, five times: what each byte of a body plans for.
		if most := (5<<20)/2/result + 1 + atOnce; done.Load() > most || ended == 0 {
			t.Errorf("%d results are in memory and %d batches have ended, want at most %d and at least 1", done.Load(), ended, most)
		}
	})
}

// The memory of the gateway decides how much its batches may keep. The last items of a batch
// that needs more end with an error, which says what to do.
func TestResultsHaveTheRoomThatTheMemoryLeaves(t *testing.T) {
	for memory, all := range map[int64]bool{200 << 20: false, 4 << 30: true} {
		before := debug.SetMemoryLimit(memory)
		srv := batchReplica(t, nil, "", func(cfg *config.Config) { cfg.Server.MaxInFlightBodyBytes = 1 << 20 })
		debug.SetMemoryLimit(before) // it is read once, when the server is made
		b, _ := srv.batchProcessor.Get(submitBatch(t, srv, slices.Repeat([]string{"size 700000"}, 45)...))
		noRoom := 0
		for _, r := range b.Results {
			if strings.Contains(r.Error, "Send the remaining requests as smaller batches") {
				noRoom++
			}
		}
		if noRoom != b.FailedCount() || (noRoom == 0) != all || b.CompletedCount() == 0 {
			t.Errorf("with %d MiB, %d of 45 items are answered and %d failed, %d for want of memory", memory>>20, b.CompletedCount(), b.FailedCount(), noRoom)
		}
	}
}

// A cancelled batch has an answer while an item of it still runs. That read does not have
// all results.
func TestAReadBeforeTheLastItemEndedDoesNotCount(t *testing.T) {
	withResultsGateway(t, func(t *testing.T, g resultsGateway) {
		g.srv.bodyBudget.ResultsMayUse(64<<20, 1<<30, 1<<30, 0) // no item waits
		item := `{"model":"gpt-4o","messages":[{"role":"user","content":"%s"}]}`
		w := doReplicaHTTP(g.srv, http.MethodPost, "/v1/batches", replicaOwnerToken, strings.NewReader(`{"requests":[`+strings.Repeat(fmt.Sprintf(item, "hi")+",", 11)+fmt.Sprintf(item, "hold")+`]}`), nil)
		var cancelled struct {
			ID string `json:"batch_id"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &cancelled); err != nil || cancelled.ID == "" {
			t.Fatalf("submit: %d %s", w.Code, w.Body)
		}
		synctest.Wait()
		if w := doReplicaHTTP(g.srv, http.MethodPost, "/v1/batches/"+cancelled.ID+"/cancel", replicaOwnerToken, nil, nil); w.Code != http.StatusOK {
			t.Fatalf("cancel: %d %s", w.Code, w.Body)
		}
		if id, w := g.submit(""); id == "" {
			t.Fatalf("the second batch: %d %s", w.Code, w.Body)
		}
		g.srv.bodyBudget.ResultsMayUse(1, 1<<30, 1<<30, 0)
		read := func() {
			w := doReplicaHTTP(g.srv, http.MethodGet, "/v1/batches/"+cancelled.ID, replicaOwnerToken, nil, nil)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"status":"cancelled"`) || !strings.Contains(w.Body.String(), `"results":[`) {
				t.Fatalf("read: %d %.300s", w.Code, w.Body)
			}
			time.Sleep(time.Minute)
		}
		read()
		g.refused("one item still runs")
		close(g.held)
		synctest.Wait()
		g.refused("all have ended, and nobody has read that")
		read()
		if id, w := g.submit(""); id == "" {
			t.Errorf("a minute after the read of all: %d %.300s", w.Code, w.Body)
		}
	})
}

// The console repeats a batch under its key without room for a new one, as API keys do.
func TestTheConsoleRepeatsABatchWithoutRoom(t *testing.T) {
	s := asyncNetworkTestServer(t, config.IPACLConfig{Enabled: true, Allow: []string{"192.0.2.10"}}, nil, nil, false)
	s.batchProcessor.Stop()
	text, _ := json.Marshal(strings.Repeat("x", 100<<10))
	s.batchProcessor = batch.NewProcessor(func(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		return &models.ChatCompletionResponse{ID: "c", Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: text}}}}, nil, nil
	}, batch.WithKeyStore(s.keyStore, true))
	t.Cleanup(s.batchProcessor.Stop)
	s.bodyBudget = middleware.NewBodyBudget(1<<20, 0, 0, 0)
	s.bodyBudget.ResultsMayUse(1, 1<<30, 1<<30, 0)
	body := `{"requests":[` + strings.Repeat(`{"model":"m"},`, 39) + `{"model":"m"}]}`
	code, first := postBatch(t, s, "order-1", body)
	id, _ := first["batch_id"].(string)
	if code != http.StatusAccepted || id == "" {
		t.Fatalf("the first batch: %d %v", code, first)
	}
	for end := time.Now().Add(20 * time.Second); ; time.Sleep(5 * time.Millisecond) {
		if b, ok := s.batchProcessor.Get(id); ok && b.GetCompletedAt() != nil {
			break
		}
		if time.Now().After(end) {
			t.Fatal("the batch does not end")
		}
	}
	if code, got := postBatch(t, s, "order-2", body); code != http.StatusServiceUnavailable {
		t.Errorf("another key: %d %v, want 503", code, got)
	}
	if code, again := postBatch(t, s, "order-1", body); code != http.StatusAccepted || again["batch_id"] != id {
		t.Errorf("the same key: %d %v, want %s", code, again, id)
	}
}
