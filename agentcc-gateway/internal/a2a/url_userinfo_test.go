package a2a

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

// Pieces of an agent URL's userinfo written without percent-encoding. Each is
// long and appears nowhere else.
const (
	agentUserinfoFirst  = "agentFirstQ7m2x9k4"
	agentUserinfoSecond = "agentSecondR8n3y1j5"
	agentUserinfoDigits = "739182645074"
)

// agentURLWithUserinfo is an agent URL whose userinfo has no clean split from
// the rest of it, and the pieces of that userinfo.
type agentURLWithUserinfo struct {
	name      string
	url       string
	fragments []string
}

func agentURLsWithAmbiguousUserinfo(host string) []agentURLWithUserinfo {
	both := []string{agentUserinfoFirst, agentUserinfoSecond}
	digits := []string{agentUserinfoDigits, agentUserinfoSecond}
	return []agentURLWithUserinfo{
		{"a space in the password", "http://agent:" + agentUserinfoFirst + " " + agentUserinfoSecond + "@" + host, both},
		{"a slash in the password", "http://agent:" + agentUserinfoFirst + "/" + agentUserinfoSecond + "@" + host, both},
		{"a question mark in the user", "http://" + agentUserinfoFirst + "?" + agentUserinfoSecond + "@" + host, both},
		{"digits and a hash", "http://agent:" + agentUserinfoDigits + "#" + agentUserinfoSecond + "@" + host, digits},
		{"digits and a slash", "http://agent:" + agentUserinfoDigits + "/" + agentUserinfoSecond + "@" + host, digits},
		{"digits and a question mark", "http://agent:" + agentUserinfoDigits + "?" + agentUserinfoSecond + "@" + host, digits},
		{"two at signs", "http://agent:" + agentUserinfoFirst + "@" + agentUserinfoSecond + "/rest@" + host, both},
	}
}

// The agent list keeps each agent's host and path but none of a userinfo that
// has no clean split from the rest of its URL.
func TestListAgentsOmitsAmbiguousUserinfo(t *testing.T) {
	for _, v := range agentURLsWithAmbiguousUserinfo("helper.example.test/a2a") {
		t.Run(v.name, func(t *testing.T) {
			s := NewServer(CardConfig{Name: "test"}, NewRegistry(map[string]AgentConfig{"helper": {URL: v.url}}))
			defer s.Close()

			w := httptest.NewRecorder()
			s.ListAgents(w, httptest.NewRequest("GET", "/v1/agents", nil))
			body := w.Body.String()
			for _, fragment := range v.fragments {
				if strings.Contains(body, fragment) {
					t.Errorf("the agent list kept part of the userinfo: %s", strings.ReplaceAll(body, fragment, "<userinfo>"))
				}
			}
			_, rest, _ := strings.Cut(v.url, "://")
			queryBeforeAt := strings.IndexAny(rest, "?#") >= 0 && strings.IndexAny(rest, "?#") < strings.LastIndexByte(rest, '@')
			if !queryBeforeAt && !strings.Contains(body, "helper.example.test/a2a") {
				t.Errorf("the agent list lost the agent's host and path: %s", body)
			}
		})
	}
}

// An agent URL whose query value holds an '@' keeps none of the query
// credentials after it in the agent list.
func TestListAgentsOmitsQueryCredentialAfterAtSign(t *testing.T) {
	token := "agentquerytok" + strings.Repeat("R8", 8)
	s := NewServer(CardConfig{Name: "test"}, NewRegistry(map[string]AgentConfig{
		"helper": {URL: "https://agent.example/rpc?tenant=svc@corp.example&tok=" + token},
	}))
	defer s.Close()

	w := httptest.NewRecorder()
	s.ListAgents(w, httptest.NewRequest("GET", "/v1/agents", nil))
	if body := w.Body.String(); strings.Contains(body, token) {
		t.Errorf("the agent list kept the query credential: %s", strings.ReplaceAll(body, token, "<token>"))
	}
}

// An agent URL that does not parse gives the client's fixed error, which
// quotes none of the URL.
func TestClientUnparseableAgentURLReturnsTheFixedError(t *testing.T) {
	secret := "a2a-unparseable-url-secret-" + strings.Repeat("q", 12)
	for name, agentURL := range map[string]string{
		"a slash in the password": "http://agent:" + secret + "/rest@agent.example.test/a2a",
		"a space in the password": "http://agent:" + secret + " rest@agent.example.test/a2a",
	} {
		t.Run(name, func(t *testing.T) {
			client := NewClient(&Agent{Name: "helper", URL: agentURL})
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()

			_, sendErr := client.SendMessage(ctx, TextMessage("user", "hi"))
			_, getErr := client.GetTask(ctx, "task-1")
			for method, err := range map[string]error{"SendMessage": sendErr, "GetTask": getErr} {
				if !errors.Is(err, errUnparseableAgentURL) {
					t.Errorf("%s error = %v, want the fixed unparseable-URL error", method, err)
					continue
				}
				if strings.Contains(err.Error(), secret) {
					t.Errorf("%s error kept the URL password", method)
				}
			}
		})
	}
}

// An agent URL with no clean userinfo split that still parses can have digits
// from its password taken for the port. A failed request then names that port
// outside the URL; the client's error shows none of it. A port above 65535 is
// refused before any lookup or connection.
func TestClientRequestErrorOmitsMisreadUserinfo(t *testing.T) {
	checked := 0
	for _, v := range agentURLsWithAmbiguousUserinfo("helper.example.test/a2a") {
		if !strings.Contains(v.url, agentUserinfoDigits) {
			continue
		}
		checked++
		t.Run(v.name, func(t *testing.T) {
			client := NewClient(&Agent{Name: "helper", URL: v.url})
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()

			_, sendErr := client.SendMessage(ctx, TextMessage("user", "hi"))
			_, getErr := client.GetTask(ctx, "task-1")
			for method, err := range map[string]error{"SendMessage": sendErr, "GetTask": getErr} {
				if err == nil {
					t.Errorf("%s succeeded", method)
					continue
				}
				for _, fragment := range v.fragments {
					if strings.Contains(err.Error(), fragment) {
						t.Errorf("%s error kept part of the userinfo: %s", method, strings.ReplaceAll(err.Error(), fragment, "<userinfo>"))
					}
				}
			}
		})
	}
	if checked == 0 {
		t.Fatal("no agent URL in the set holds digits")
	}
}

// agentLogBuffer is a log destination the card fetch goroutines can write to
// while the test reads it.
type agentLogBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *agentLogBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *agentLogBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// A card request that cannot be built because the agent URL does not parse is
// logged without any of that URL.
func TestAgentCardRequestLogOmitsUnparseableURL(t *testing.T) {
	logs := &agentLogBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })

	r := NewRegistry(map[string]AgentConfig{
		"spaced":  {URL: "http://agent:" + agentUserinfoFirst + " " + agentUserinfoSecond + "@agent.example.test"},
		"slashed": {URL: "http://agent:" + agentUserinfoFirst + "/" + agentUserinfoSecond + "@agent.example.test"},
	})
	r.FetchCards(context.Background())

	const logged = "a2a: failed to create card request"
	for deadline := time.Now().Add(5 * time.Second); strings.Count(logs.String(), logged) < 2; time.Sleep(10 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("the failed card requests were not both logged: %s", logs.String())
		}
	}
	out := logs.String()
	for _, fragment := range []string{agentUserinfoFirst, agentUserinfoSecond} {
		if strings.Contains(out, fragment) {
			t.Errorf("the card request log kept part of the userinfo: %s", strings.ReplaceAll(out, fragment, "<userinfo>"))
		}
	}
}
