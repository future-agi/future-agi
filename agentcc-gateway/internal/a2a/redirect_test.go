package a2a

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// agentCardPath is where FetchCards looks for an agent's card.
const agentCardPath = "/.well-known/agent.json"

// completedTaskAnswer is a JSON-RPC answer that holds a completed task.
const completedTaskAnswer = `{"jsonrpc":"2.0","id":1,"result":{"id":"task-1","status":{"state":"completed"}}}`

var redirectStatuses = []int{
	http.StatusMovedPermanently,
	http.StatusFound,
	http.StatusSeeOther,
	http.StatusTemporaryRedirect,
	http.StatusPermanentRedirect,
}

// agentCredentials is each kind of agent auth and the header it is sent in.
var agentCredentials = []struct {
	name   string
	auth   A2AAuth
	header string
	value  string
}{
	{"api key", A2AAuth{Type: "api_key", Header: "X-Agent-Key", Key: "synthetic-agent-key"}, "X-Agent-Key", "synthetic-agent-key"},
	{"bearer", A2AAuth{Type: "bearer", Token: "synthetic-agent-token"}, "Authorization", "Bearer synthetic-agent-token"},
}

// clientCalls is each client method that sends the agent's credentials.
var clientCalls = []struct {
	name string
	call func(context.Context, *Client) (*Task, error)
}{
	{"SendMessage", func(ctx context.Context, c *Client) (*Task, error) {
		return c.SendMessage(ctx, TextMessage("user", "hi"))
	}},
	{"GetTask", func(ctx context.Context, c *Client) (*Task, error) {
		return c.GetTask(ctx, "task-1")
	}},
}

// startRecordingServer starts a server that records the headers of each request
// it gets and then answers with handler.
func startRecordingServer(t *testing.T, handler http.HandlerFunc) (string, <-chan http.Header) {
	t.Helper()
	requests := make(chan http.Header, 16)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests <- r.Header.Clone()
		handler(w, r)
	}))
	t.Cleanup(srv.Close)
	return srv.URL, requests
}

// startRedirectingAgent starts an agent that answers every request with a
// redirect to a second server, which would answer any request it got. Both
// listen on 127.0.0.1, where net/http forwards even an Authorization header.
func startRedirectingAgent(t *testing.T, status int) (string, <-chan http.Header, <-chan http.Header) {
	t.Helper()
	targetURL, targetRequests := startRecordingServer(t, func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, completedTaskAnswer)
	})
	agentURL, agentRequests := startRecordingServer(t, func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, targetURL+"/capture", status)
	})
	return agentURL, agentRequests, targetRequests
}

// registeredAgent returns the only agent of a new registry.
func registeredAgent(t *testing.T, name, url string, auth A2AAuth) (*Registry, *Agent) {
	t.Helper()
	reg := NewRegistry(map[string]AgentConfig{name: {URL: url, Auth: auth}})
	agent, ok := reg.Get(name)
	if !ok {
		t.Fatalf("agent %q is not in the registry", name)
	}
	return reg, agent
}

// requireOneRequest checks that a server got one request with the credential.
func requireOneRequest(t *testing.T, requests <-chan http.Header, header, value string) {
	t.Helper()
	if n := len(requests); n != 1 {
		t.Fatalf("the agent got %d requests, want 1", n)
	}
	if got := (<-requests).Get(header); got != value {
		t.Errorf("the agent got %s = %q, want %q", header, got, value)
	}
}

// requireNoRequest checks that a redirect's target got nothing.
func requireNoRequest(t *testing.T, requests <-chan http.Header, header string) {
	t.Helper()
	if n := len(requests); n != 0 {
		t.Errorf("the redirect target got %d requests, want 0; the first had %s = %q", n, header, (<-requests).Get(header))
	}
}

// An agent that answers with a redirect gets its credential and nothing goes to
// the redirect's target. The caller gets the redirect's status as an error, and
// the agent, which did answer, stays healthy.
func TestClientNeverFollowsARedirect(t *testing.T) {
	for _, method := range clientCalls {
		for _, cred := range agentCredentials {
			for _, status := range redirectStatuses {
				t.Run(fmt.Sprintf("%s/%s/%d", method.name, cred.name, status), func(t *testing.T) {
					agentURL, agentRequests, targetRequests := startRedirectingAgent(t, status)
					_, agent := registeredAgent(t, "helper", agentURL, cred.auth)
					ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
					defer cancel()

					task, err := method.call(ctx, NewClient(agent))
					requireNoRequest(t, targetRequests, cred.header)
					requireOneRequest(t, agentRequests, cred.header, cred.value)
					if task != nil {
						t.Errorf("task = %+v, want none", task)
					}
					var statusErr *httpStatusError
					if !errors.As(err, &statusErr) || statusErr.statusCode != status {
						t.Errorf("error = %v, want an agent status error of %d", err, status)
					}
					if !agent.Healthy() {
						t.Error("the redirect marked the agent unhealthy")
					}
				})
			}
		}
	}
}

// A card request answered with a redirect sends nothing to the redirect's
// target. It is logged with its status, and it leaves the agent with no card
// but still healthy.
func TestFetchCardsNeverFollowsARedirect(t *testing.T) {
	for _, cred := range agentCredentials {
		for _, status := range redirectStatuses {
			t.Run(fmt.Sprintf("%s/%d", cred.name, status), func(t *testing.T) {
				logs := &agentLogBuffer{}
				prev := slog.Default()
				slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
				t.Cleanup(func() { slog.SetDefault(prev) })

				agentURL, agentRequests, targetRequests := startRedirectingAgent(t, status)
				reg, agent := registeredAgent(t, "redirecting-helper", agentURL, cred.auth)
				reg.FetchCards(context.Background())
				// Every way a card fetch ends logs the agent's name.
				for deadline := time.Now().Add(5 * time.Second); !strings.Contains(logs.String(), "agent=redirecting-helper"); time.Sleep(5 * time.Millisecond) {
					if time.Now().After(deadline) {
						t.Fatal("the card fetch did not finish")
					}
				}

				requireNoRequest(t, targetRequests, cred.header)
				requireOneRequest(t, agentRequests, cred.header, cred.value)
				if out := logs.String(); !strings.Contains(out, "a2a: agent card non-200") || !strings.Contains(out, fmt.Sprintf("status=%d", status)) {
					t.Errorf("the log does not give the redirect's status %d: %s", status, out)
				}
				if card := agent.Card(); card != nil {
					t.Errorf("card = %+v, want none", card)
				}
				if !agent.Healthy() {
					t.Error("the redirect marked the agent unhealthy")
				}
			})
		}
	}
}

// An agent that answers directly gets its credential, and its task and card are
// returned.
func TestAgentAnswersWithoutARedirect(t *testing.T) {
	for _, cred := range agentCredentials {
		t.Run(cred.name, func(t *testing.T) {
			agentURL, requests := startRecordingServer(t, func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == agentCardPath {
					fmt.Fprint(w, `{"name":"helper","version":"1.0"}`)
					return
				}
				fmt.Fprint(w, completedTaskAnswer)
			})
			reg, agent := registeredAgent(t, "helper", agentURL, cred.auth)
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()

			for _, method := range clientCalls {
				task, err := method.call(ctx, NewClient(agent))
				if err != nil {
					t.Fatalf("%s: %v", method.name, err)
				}
				if task.ID != "task-1" || task.Status.State != TaskStatusCompleted {
					t.Errorf("%s = %+v, want the completed task-1", method.name, task)
				}
				requireOneRequest(t, requests, cred.header, cred.value)
			}

			reg.FetchCards(ctx)
			for deadline := time.Now().Add(5 * time.Second); agent.Card() == nil; time.Sleep(5 * time.Millisecond) {
				if time.Now().After(deadline) {
					t.Fatal("the agent card was not stored")
				}
			}
			if name := agent.Card().Name; name != "helper" {
				t.Errorf("card name = %q, want helper", name)
			}
			requireOneRequest(t, requests, cred.header, cred.value)
		})
	}
}
