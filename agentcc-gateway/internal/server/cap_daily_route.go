package server

import (
	"context"
	"errors"
	"net/http"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// CapDailyReader reads one org's daily cap counters without changing them.
type CapDailyReader interface {
	ReadDay(ctx context.Context, org, day string) ([]redisstate.CapDayLevel, error)
}

// capDailyReaders holds each server's reader, keyed by server so servers built
// side by side (tests) never share one.
var capDailyReaders sync.Map // *Server -> CapDailyReader

// SetCapDailyReader installs the store GET /-/orgs/{org_id}/caps/daily reads.
func (s *Server) SetCapDailyReader(r CapDailyReader) { capDailyReaders.Store(s, r) }

func (s *Server) capDailyReader() CapDailyReader {
	v, _ := capDailyReaders.Load(s)
	r, _ := v.(CapDailyReader)
	return r
}

// capDailyMaxDaysBack is how many UTC days back a day may be read.
const capDailyMaxDaysBack = 7

// registerCapDailyRoutes registers the read-only daily cap counters (admin).
func (s *Server) registerCapDailyRoutes(router *Router) {
	s.adminRoutes(router).Handle("GET", "/-/orgs/{org_id}/caps/daily", s.handleCapDaily)
}

// capDailyView is the answer: counters are whole micro-USD, never floats.
type capDailyView struct {
	Day         string             `json:"day"`
	DayBoundary string             `json:"day_boundary"`
	Levels      []capDailyLevelRow `json:"levels"`
}

type capDailyLevelRow struct {
	Level          string  `json:"level"`
	LimitMicros    int64   `json:"limit_micros"`
	AdmittedMicros int64   `json:"admitted_micros"`
	HeldMicros     int64   `json:"held_micros"`
	ActivatedAt    *string `json:"activated_at"`
}

func capStateUnavailable() *models.APIError {
	return &models.APIError{
		Status: http.StatusServiceUnavailable, Type: models.ErrTypeServer,
		Code: "cap_state_unavailable", Message: "daily cap counters are unavailable",
	}
}

// validCapDay is a YYYY-MM-DD UTC day no later than today and no more than
// capDailyMaxDaysBack days before it.
func validCapDay(day string, now time.Time) bool {
	if len(day) != len("2006-01-02") {
		return false
	}
	t, err := time.Parse("2006-01-02", day)
	if err != nil || t.Format("2006-01-02") != day {
		return false
	}
	today := now.UTC().Truncate(24 * time.Hour)
	return !t.After(today) && !t.Before(today.AddDate(0, 0, -capDailyMaxDaysBack))
}

// handleCapDaily serves GET /-/orgs/{org_id}/caps/daily?day=YYYY-MM-DD
// (admin): what each cap level admitted, holds and limits on a UTC day. It
// reads the ledger and never writes it.
func (s *Server) handleCapDaily(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	query := r.URL.Query()
	orgID := query.Get("org_id")
	if orgID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_org_id", "org_id is required"))
		return
	}
	days := query["day"]
	if len(query) != 2 || len(days) != 1 || !validCapDay(days[0], time.Now()) {
		models.WriteError(w, models.ErrBadRequest("invalid_day",
			"day must be one UTC day as YYYY-MM-DD, today or up to 7 days back"))
		return
	}
	reader := s.capDailyReader()
	if reader == nil {
		models.WriteError(w, capStateUnavailable())
		return
	}
	levels, err := reader.ReadDay(r.Context(), orgID, days[0])
	if errors.Is(err, redisstate.ErrCapDayInvalid) {
		models.WriteError(w, models.ErrBadRequest("invalid_org_id", "org_id is malformed"))
		return
	}
	if err != nil {
		models.WriteError(w, capStateUnavailable())
		return
	}
	view := capDailyView{Day: days[0], DayBoundary: "UTC", Levels: make([]capDailyLevelRow, 0, len(levels))}
	for _, l := range levels {
		row := capDailyLevelRow{Level: l.Level, LimitMicros: l.Limit, AdmittedMicros: l.Admitted, HeldMicros: l.Held}
		if l.ActivatedAt != "" {
			activated := l.ActivatedAt
			row.ActivatedAt = &activated
		}
		view.Levels = append(view.Levels, row)
	}
	writeJSON(w, http.StatusOK, view)
}
