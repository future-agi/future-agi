package middleware

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

func captureServiceAudit(t *testing.T) *bytes.Buffer {
	t.Helper()
	logs := new(bytes.Buffer)
	old := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(logs, nil)))
	t.Cleanup(func() { slog.SetDefault(old) })
	return logs
}

func requireServiceOutcome(t *testing.T, logs *bytes.Buffer, want string) {
	t.Helper()
	rows := 0
	for _, line := range strings.Split(strings.TrimSpace(logs.String()), "\n") {
		var row map[string]any
		if err := json.Unmarshal([]byte(line), &row); err != nil {
			t.Fatal(err)
		}
		if row["msg"] == "internal_service_request" {
			rows++
			if row["outcome"] != want {
				t.Fatalf("outcome=%v, want %s", row["outcome"], want)
			}
		}
	}
	if rows != 1 {
		t.Fatalf("got %d audit rows, want one", rows)
	}
}

func TestInternalServiceRotationRedactsEveryMatchedCredential(t *testing.T) {
	// Distinct and overlapping credentials both exercise replacement order.
	for _, next := range []string{"rotation-next-only-credential", "next-" + serviceTestBearer} {
		for _, form := range []string{"Authorization", "Token", "x-api-key", "x-goog-api-key", "key", "api_key"} {
			t.Run(next+"/"+form, func(t *testing.T) {
				a := serviceTestAuth(t, "127.0.0.1:9001", "")
				t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256_NEXT", serviceTestDigest(next))
				var err error
				a, err = NewInternalServiceAuth("127.0.0.1:9001", a.tenants)
				if err != nil {
					t.Fatal(err)
				}
				logs := captureServiceAudit(t)
				r := serviceTestRequest(serviceTestBearer, "org-one", "managed")
				r.Header.Set("X-Workspace-Id", serviceTestBearer+"-"+next)
				switch form {
				case "Authorization":
					r.Header.Add(form, "Bearer "+next)
				case "Token":
					r.Header.Add("Authorization", "Token "+next)
				case "key", "api_key":
					q := r.URL.Query()
					q.Add(form, next)
					r.URL.RawQuery = q.Encode()
				default:
					r.Header.Set(form, next)
				}
				w := httptest.NewRecorder()
				serviceTestChain(a, true, http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
					t.Fatal("ambiguous credentials admitted")
				})).ServeHTTP(w, r)
				if w.Code != http.StatusUnauthorized {
					t.Fatalf("status=%d", w.Code)
				}
				for _, secret := range []string{serviceTestBearer, next, serviceTestDigest(serviceTestBearer), serviceTestDigest(next)} {
					if strings.Contains(logs.String(), secret) || strings.Contains(w.Body.String(), secret) {
						t.Fatal("rotation credential escaped redaction")
					}
				}
				requireServiceOutcome(t, logs, "internal_service_unauthorized")
			})
		}
	}
}

func TestInternalServiceCredentialCannotBecomeWorkspaceEvidence(t *testing.T) {
	a := serviceTestAuth(t, "127.0.0.1:9001", "")
	for _, workspace := range []string{serviceTestBearer, serviceTestDigest(serviceTestBearer)} {
		r := serviceTestRequest(serviceTestBearer, "org-one", "managed")
		r.Header.Set("X-Workspace-Id", workspace)
		w := httptest.NewRecorder()
		serviceTestChain(a, true, http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
			t.Fatal("credential bytes reached request/settlement metadata")
		})).ServeHTTP(w, r)
		if w.Code != http.StatusForbidden || strings.Contains(w.Body.String(), workspace) {
			t.Fatal("credential-shaped workspace was not refused safely")
		}
	}
}

func TestInternalServiceStreamTerminalOutcomes(t *testing.T) {
	for _, outcome := range []string{"accepted", "refused", "failed", "cancelled"} {
		t.Run(outcome, func(t *testing.T) {
			a := serviceTestAuth(t, "127.0.0.1:9001", "")
			logs := captureServiceAudit(t)
			w := httptest.NewRecorder()
			serviceTestChain(a, true, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				rc := models.AcquireRequestContext()
				defer rc.Release()
				rc.IsStream = true
				ApplyInternalServiceIdentity(r.Context(), rc)
				if rc.RequestOrigin() != "fa_internal_service" || rc.Metadata["request_origin"] != "fa_internal_service" || rc.InternalService.WorkspaceID != "workspace-one" {
					t.Fatal("validated service identity was not applied to the request")
				}
				// The auth plugin repeats this; there must still be one audit.
				ApplyInternalServiceIdentity(r.Context(), rc)
				sse := streaming.NewSSEWriter(w, streaming.Stream{})
				sse.WriteHeaders()
				if err := sse.WriteRaw([]byte(`{"choices":[{"delta":{"content":"unchanged"}}]}`)); err != nil {
					t.Fatal(err)
				}
				switch outcome {
				case "refused":
					rc.Flags.AnswerRefused = true
					apiErr := &models.APIError{Status: 403, Type: models.ErrTypePermission, Code: "guardrail_blocked", Message: "private guardrail detail", Metadata: map[string]string{"private": "detail"}}
					rc.AddError(apiErr)
					_ = sse.WriteError(apiErr)
				case "failed":
					rc.Metadata["call_end"] = "provider_stopped"
					_ = sse.WriteError(models.ErrInternal("private upstream detail"))
				case "cancelled":
					// The application can detect a client write failure even
					// before the inbound request context is cancelled.
					rc.Metadata["call_end"] = "client_cancelled"
				default:
					_ = sse.WriteDone()
				}
			})).ServeHTTP(w, serviceTestRequest(serviceTestBearer, "org-one", "managed"))
			if w.Code != http.StatusOK || !strings.HasPrefix(w.Body.String(), "data: {\"choices\":[{\"delta\":{\"content\":\"unchanged\"}}]}\n\n") {
				t.Fatal("successful stream chunk changed")
			}
			if outcome == "failed" || outcome == "refused" {
				if !strings.Contains(w.Body.String(), "Internal service request refused") || strings.Contains(w.Body.String(), "private") {
					t.Fatal("terminal error is not value-free")
				}
			}
			requireServiceOutcome(t, logs, outcome)
		})
	}
}

func TestInternalServiceSplitSSEErrorsAndOrdinaryStreams(t *testing.T) {
	for _, service := range []bool{true, false} {
		for _, frame := range []string{
			"data: {\"error\":{\"code\":\"guardrail_blocked\",\"message\":\"private detail\",\"type\":\"permission_error\"}}\n\n",
			"event: error\r\ndata: {\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":\"private detail\"}}\r\n\r\n",
		} {
			a := serviceTestAuth(t, "127.0.0.1:9001", "")
			raw := serviceTestBearer
			if !service {
				raw = "ordinary-test-key"
			}
			w := httptest.NewRecorder()
			serviceTestChain(a, true, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				w.WriteHeader(200)
				for i := range frame {
					_, _ = w.Write([]byte(frame[i : i+1]))
					w.(http.Flusher).Flush()
				}
			})).ServeHTTP(w, serviceTestRequest(raw, "org-one", "managed"))
			if service {
				if strings.Contains(w.Body.String(), "private detail") || !strings.Contains(w.Body.String(), "Internal service request refused") {
					t.Fatal("split terminal SSE error escaped sanitization")
				}
			} else if w.Body.String() != frame {
				t.Fatal("ordinary stream changed")
			}
		}
	}
}

func TestInternalServiceCancelledContextIsNotAccepted(t *testing.T) {
	a := serviceTestAuth(t, "127.0.0.1:9001", "")
	logs := captureServiceAudit(t)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	r := serviceTestRequest(serviceTestBearer, "org-one", "managed").WithContext(ctx)
	serviceTestChain(a, true, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(200)
		cancel()
	})).ServeHTTP(httptest.NewRecorder(), r)
	requireServiceOutcome(t, logs, "cancelled")
}

type serviceBrokenWriter struct{ *httptest.ResponseRecorder }

func (w serviceBrokenWriter) Write([]byte) (int, error) { return 0, errors.New("client disconnected") }

func TestInternalServiceWriteFailureIsNotAccepted(t *testing.T) {
	a := serviceTestAuth(t, "127.0.0.1:9001", "")
	logs := captureServiceAudit(t)
	serviceTestChain(a, true, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: {}\n\n"))
	})).ServeHTTP(serviceBrokenWriter{httptest.NewRecorder()}, serviceTestRequest(serviceTestBearer, "org-one", "managed"))
	requireServiceOutcome(t, logs, "cancelled")
}

// The neutral error of a stream still says whether the call was charged, and nothing else
// of what the gateway knows of it.
func TestInternalServiceStreamErrorKeepsTheCharge(t *testing.T) {
	for metadata, want := range map[string]string{
		`{"charged":true,"own_key":true,"provider":"private"}`: `{"charged":true,"own_key":true}`,
		`{"charged":false}`:                     `{"charged":false}`,
		`{"provider":"private","charged":null}`: `{"charged":null}`,
		`{"charged":"private"}`:                 "",
		`{"own_key":true,"provider":"private"}`: "",
		`["private"]`:                           "",
	} {
		w := httptest.NewRecorder()
		serviceTestChain(serviceTestAuth(t, "127.0.0.1:9001", ""), true, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte(`data: {"error":{"code":"c","type":"api_error","message":"private","metadata":` + metadata + "}}\n\n"))
		})).ServeHTTP(w, serviceTestRequest(serviceTestBearer, "org-one", "managed"))
		var got struct {
			Error struct {
				Code     string          `json:"code"`
				Message  string          `json:"message"`
				Metadata json.RawMessage `json:"metadata"`
			} `json:"error"`
		}
		if err := json.Unmarshal([]byte(strings.TrimPrefix(w.Body.String(), "data: ")), &got); err != nil {
			t.Fatal(err)
		}
		if string(got.Error.Metadata) != want || got.Error.Code != "c" || strings.Contains(w.Body.String(), "private") {
			t.Errorf("%s: %s, want %s", metadata, w.Body, want)
		}
	}
}
