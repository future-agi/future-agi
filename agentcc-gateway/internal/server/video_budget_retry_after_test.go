package server

import (
	"encoding/json"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/video"
)

type videoErrBody struct {
	Error struct {
		Type string `json:"type"`
		Code string `json:"code"`
	} `json:"error"`
}

func TestVideoBudgetExceededAnswersWithoutRetryAfter(t *testing.T) {
	rec := httptest.NewRecorder()
	videoError(rec, video.ErrBudgetExceeded)
	var b videoErrBody
	if err := json.Unmarshal(rec.Body.Bytes(), &b); err != nil {
		t.Fatal(err)
	}
	if rec.Code != 429 || b.Error.Type != "insufficient_quota" || b.Error.Code != "budget_exceeded" {
		t.Fatalf("got %d %+v", rec.Code, b)
	}
	if got := rec.Header().Get("Retry-After"); got != "" {
		t.Fatalf("budget block carries Retry-After %q", got)
	}
}

func TestVideoBudgetExceededDropsPresetRetryAfter(t *testing.T) {
	rec := httptest.NewRecorder()
	rec.Header().Set("Retry-After", "30")
	videoError(rec, video.ErrBudgetExceeded)
	if got := rec.Header().Get("Retry-After"); got != "" {
		t.Fatalf("budget block carries Retry-After %q", got)
	}
}

func TestVideoRateLimitKeepsRetryAfter(t *testing.T) {
	rec := httptest.NewRecorder()
	videoError(rec, video.ErrActiveLimit)
	var b videoErrBody
	_ = json.Unmarshal(rec.Body.Bytes(), &b)
	if rec.Code != 429 || b.Error.Type != "rate_limit_error" {
		t.Fatalf("got %d %+v", rec.Code, b)
	}
	if rec.Header().Get("Retry-After") == "" {
		t.Fatal("rate limit lost Retry-After")
	}
	rec = httptest.NewRecorder()
	rec.Header().Set("Retry-After", "7")
	videoError(rec, video.ErrActiveLimit)
	if got := rec.Header().Get("Retry-After"); got != "7" {
		t.Fatalf("Retry-After %q", got)
	}
}
