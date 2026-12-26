package inclusive

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestGenerationCostSaysNumberNotYetOrNever(t *testing.T) {
	const ok = http.StatusOK
	for name, tc := range map[string]struct {
		status int
		body   string
		micros int64
		failed bool
		never  bool
		slower bool
	}{
		"a cost":                {status: ok, body: `{"data":{"id":"gen-1","model":"m","total_cost":0.0860004}}`, micros: 86000},
		"half a micro":          {status: ok, body: `{"data":{"id":"gen-1","model":"m","total_cost":0.0000095}}`, micros: 10},
		"zero":                  {status: ok, body: `{"data":{"id":"gen-1","model":"m","total_cost":0}}`},
		"no cost yet":           {status: ok, body: `{"data":{"id":"gen-1","model":"m","total_cost":null}}`, failed: true},
		"cost left out":         {status: ok, body: `{"data":{"id":"gen-1","model":"m"}}`, failed: true},
		"empty record":          {status: ok, body: `{"data":{}}`, failed: true},
		"negative cost":         {status: ok, body: `{"data":{"id":"gen-1","model":"m","total_cost":-1}}`, failed: true},
		"not JSON":              {status: ok, body: `<html>`, failed: true},
		"not found":             {status: http.StatusNotFound, failed: true},
		"too many requests":     {status: http.StatusTooManyRequests, failed: true, slower: true},
		"provider down":         {status: http.StatusBadGateway, failed: true},
		"redirect":              {status: http.StatusFound, failed: true},
		"key refused":           {status: http.StatusUnauthorized, failed: true, never: true},
		"key may not read it":   {status: http.StatusForbidden, failed: true, never: true},
		"id not accepted":       {status: http.StatusBadRequest, failed: true, never: true},
		"another generation":    {status: ok, body: `{"data":{"id":"gen-2","model":"m","total_cost":1}}`, failed: true, never: true},
		"another one, no model": {status: ok, body: `{"data":{"id":"gen-2","total_cost":1}}`, failed: true, never: true},
	} {
		t.Run(name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if got := r.URL.Query().Get("id"); got != "gen-1" {
					t.Errorf("asked for %q", got)
				}
				w.WriteHeader(tc.status)
				fmt.Fprint(w, tc.body)
			}))
			defer srv.Close()
			a := HTTPAdapters{GenerationURL: srv.URL, GenerationToken: func() string { return "synthetic" }}
			micros, err := a.GenerationCost(context.Background(), "gen-1")
			if micros != tc.micros || (err != nil) != tc.failed || errors.Is(err, ErrNoCost) != tc.never || errors.As(err, &TooManyLookupsError{}) != tc.slower {
				t.Fatalf("got %d micros, error %v; want %d, failed %t, never %t", micros, err, tc.micros, tc.failed, tc.never)
			}
		})
	}
}

func TestGenerationCostNotYetWithoutAnAnswer(t *testing.T) {
	srv := httptest.NewServer(http.NotFoundHandler())
	srv.Close()
	a := HTTPAdapters{GenerationURL: srv.URL, GenerationToken: func() string { return "synthetic" }}
	if _, err := a.GenerationCost(context.Background(), "gen-1"); err == nil || errors.Is(err, ErrNoCost) {
		t.Fatalf("got %v, want an error that allows another try", err)
	}
}

func TestGenerationCostPassesRetryAfterOn(t *testing.T) {
	for header, want := range map[string]time.Duration{"": 0, "7": 7 * time.Second, "0": 0, "-1": 0, "soon": 0, "99999999999": 0} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Retry-After", header)
			w.WriteHeader(http.StatusTooManyRequests)
		}))
		a := HTTPAdapters{GenerationURL: srv.URL, GenerationToken: func() string { return "synthetic" }}
		_, err := a.GenerationCost(context.Background(), "gen-1")
		srv.Close()
		var tooMany TooManyLookupsError
		if !errors.As(err, &tooMany) || tooMany.RetryAfter != want {
			t.Errorf("Retry-After %q: %v, waits %s, want %s", header, err, tooMany.RetryAfter, want)
		}
	}
}
