package server

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"regexp"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type adminRunGuardHandlers struct {
	orgs *OrgConfigHandlers
	runs *redisstate.AgentBudgetStore
}

type adminRunGuardResponse struct {
	OrgID      string `json:"org_id"`
	RunID      string `json:"run_id"`
	Stopped    bool   `json:"stopped"`
	StopReason string `json:"stop_reason"`
	Calls      int64  `json:"calls"`
	MaxCalls   *int   `json:"max_calls"`
	OnBreach   string `json:"on_breach"`
	Paused     bool   `json:"paused"`
}

type runGuardAction int

const (
	runGuardRead runGuardAction = iota
	runGuardStop
	runGuardResume
)

func newAdminRunGuardHandlers(orgs *OrgConfigHandlers, client *redisstate.Client, prefix string) *adminRunGuardHandlers {
	if prefix == "" {
		// Match redisKeyPrefix in cmd/agentcc, including for configs built in code.
		prefix = "agentcc:"
	}
	return &adminRunGuardHandlers{orgs: orgs, runs: redisstate.NewAgentBudgetStore(client, prefix)}
}

func (h *adminRunGuardHandlers) handle(action runGuardAction) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !h.orgs.requireAdmin(w, r) {
			return
		}
		params := r.URL.Query() // the router overwrites these with the path params
		org, run := params.Get("org_id"), params.Get("run_id")
		if !models.ValidAgentID(run) {
			models.WriteError(w, models.ErrBadRequest("invalid_run_id", "The run ID is invalid."))
			return
		}
		if org == "" || len(org) > 256 || strings.ContainsAny(org, "{}") {
			models.WriteError(w, models.ErrBadRequest("invalid_org_id", "The organization ID is invalid."))
			return
		}

		var cfg *tenant.OrgConfig
		if h.orgs.store != nil {
			cfg = h.orgs.store.Get(org)
		}
		var state redisstate.RunGuardState
		var err error
		switch action {
		case runGuardRead:
			state, err = h.runs.RunGuard(r.Context(), org, run)
		case runGuardStop:
			reason, ok := runStopReason(http.MaxBytesReader(w, r.Body, 4096))
			if !ok {
				models.WriteError(w, models.ErrBadRequest("invalid_stop_reason", "Send no body or a JSON object with an optional reason of 1 to 64 characters: letters A-Z or a-z, digits, underscore, period, colon or hyphen."))
				return
			}
			ttl := agentbudget.DefaultScopeTTL
			if seconds := cfg.AgentsConfig().BudgetScopeTTLSeconds; seconds > 0 {
				ttl = time.Duration(seconds) * time.Second
			}
			state, err = h.runs.StopRun(r.Context(), org, run, reason, ttl)
		case runGuardResume:
			state, err = h.runs.ResumeRun(r.Context(), org, run)
		}
		if err != nil {
			models.WriteError(w, &models.APIError{Status: http.StatusServiceUnavailable, Type: models.ErrTypeServer,
				Code: "run_guard_unavailable", Message: "Run guard state is unavailable. Retry shortly."})
			return
		}

		env := cfg.AgentEnvelopes()
		maxCalls := env.Defaults.MaxCalls
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(adminRunGuardResponse{
			OrgID: org, RunID: run, Stopped: state.Stopped, StopReason: state.StopReason, Calls: state.Calls,
			MaxCalls: maxCalls, OnBreach: env.OnBreach,
			Paused: !state.Stopped && env.OnBreach == "pause" && maxCalls != nil && state.Calls >= int64(*maxCalls),
		})
	}
}

var validRunStopReason = regexp.MustCompile(`^[A-Za-z0-9_.:-]{1,64}$`)

// runStopReason accepts an absent body or an object containing at most one
// lowercase reason field. Read tokens to reject duplicated keys, null and
// trailing JSON instead of silently replacing an earlier value.
func runStopReason(r io.Reader) (string, bool) {
	const fallback = "stopped_by_admin"
	body, err := io.ReadAll(r)
	if err != nil {
		return "", false
	}
	if len(body) == 0 {
		return fallback, true
	}
	d := json.NewDecoder(bytes.NewReader(body))
	first, err := d.Token()
	if err != nil || first != json.Delim('{') {
		return "", false
	}
	reason := fallback
	if d.More() {
		key, err := d.Token()
		if err != nil || key != "reason" {
			return "", false
		}
		value, err := d.Token()
		var ok bool
		if reason, ok = value.(string); err != nil || !ok || !validRunStopReason.MatchString(reason) {
			return "", false
		}
	}
	if close, err := d.Token(); err != nil || close != json.Delim('}') {
		return "", false
	}
	_, err = d.Token()
	return reason, err == io.EOF
}
