package server

import (
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"sync"
	"time"

	alertpkg "github.com/futureagi/agentcc-gateway/internal/alerting"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// maxAlertChannelTestBody bounds a channel test request: it names one channel.
const maxAlertChannelTestBody = 16 << 10

// registerAlertingRoutes registers POST /-/orgs/{org_id}/alerting/channels/test:
// an admin-token test send of one of an organization's alert channels, as
// this gateway holds it. The sample alert goes through the same guarded
// egress client as a real one, so a refused private address, a timeout or
// the destination's error status is what the caller sees.
func (s *Server) registerAlertingRoutes(router *Router) {
	router.Handle("POST", "/-/orgs/{org_id}/alerting/channels/test", s.handleAlertChannelTest)
}

type alertChannelTestRequest struct {
	Channel string `json:"channel"`
}

// alertChannelTestResult is the answer to a channel test. Delivered is true
// when the destination accepted the sample alert (a 2xx or 3xx status, or the
// log channel). StatusCode is the HTTP status it answered, 0 when none came.
// Refused marks a destination this gateway's egress guard would not dial.
// Error and ResponseBody never hold the channel's URL or headers.
type alertChannelTestResult struct {
	Channel      string `json:"channel"`
	Type         string `json:"type"`
	Delivered    bool   `json:"delivered"`
	StatusCode   int    `json:"status_code"`
	Refused      bool   `json:"refused"`
	Error        string `json:"error,omitempty"`
	ResponseBody string `json:"response_body,omitempty"`
}

// alertTestEgress is the guarded dialer channel tests send through. main
// hands the server the alerting plugin's own dialer (SetAlertEgress), so a
// test and a real alert dial through the same guard, built from the same
// startup mcp.egress.private_allow, even after a /-/reload changes the
// config. Only a server with no alerting plugin (where no real alert is sent)
// builds one, once, from its own config.
type alertTestEgress struct {
	shared *egress.Dialer
	once   sync.Once
	dialer *egress.Dialer
	err    error
}

// SetAlertEgress makes channel tests send through dialer, the alerting
// plugin's. Call it before the server starts serving.
func (s *Server) SetAlertEgress(dialer *egress.Dialer) {
	if s == nil {
		return
	}
	s.alertTestEgress.shared = dialer
}

func (s *Server) alertTestDialer() (*egress.Dialer, error) {
	e := &s.alertTestEgress
	if e.shared != nil {
		return e.shared, nil
	}
	e.once.Do(func() {
		e.dialer, e.err = egress.New(egress.Options{PrivateAllow: s.cfg.MCP.Egress.PrivateAllow})
	})
	return e.dialer, e.err
}

func (s *Server) handleAlertChannelTest(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	orgID := r.URL.Query().Get("org_id")
	if orgID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_org_id", "org_id is required"))
		return
	}
	var req alertChannelTestRequest
	if tooLarge, err := decodeBoundedJSON(w, r, maxAlertChannelTestBody, &req, true); err != nil {
		if tooLarge {
			models.WriteError(w, errRequestTooLarge(maxAlertChannelTestBody))
			return
		}
		models.WriteError(w, models.ErrBadRequest("invalid_request", "Request body must be {\"channel\": \"<name>\"}"))
		return
	}
	name := strings.TrimSpace(req.Channel)
	if name == "" {
		models.WriteError(w, models.ErrBadRequest("missing_channel", "channel is required"))
		return
	}

	var found bool
	var kind, url, secret string
	var headers map[string]string
	if s.TenantStore != nil {
		if orgCfg := s.TenantStore.Get(orgID); orgCfg != nil && orgCfg.Alerting != nil {
			for _, ch := range orgCfg.Alerting.Channels {
				if ch != nil && ch.Name == name {
					found, kind, url, headers = true, ch.Type, ch.URL, ch.Headers
					if ch.Type == "pagerduty" {
						secret = ch.RoutingKey
					} else {
						secret = ch.SigningSecret
					}
					break
				}
			}
		}
	}
	if !found {
		models.WriteError(w, models.ErrNotFound("channel_not_found",
			"This gateway holds no channel of that name for the organization. A channel that is off is not sent to the gateway; save it switched on, then test again."))
		return
	}

	dialer, err := s.alertTestDialer()
	if err != nil {
		models.WriteError(w, models.ErrInternal("the gateway's egress guard could not be built"))
		return
	}
	ch, ok := alertpkg.NewOrgChannel(dialer.CallbackClient(alertpkg.ChannelTimeout), kind, url, headers, secret)
	if !ok {
		models.WriteError(w, models.ErrBadRequest(
			"unknown_channel_type",
			"The channel type must be webhook, slack, teams, google_chat, pagerduty or log.",
		))
		return
	}

	sample := alertpkg.TestAlert(time.Now().UTC())
	sample.Org, sample.Scope = orgID, "organization"
	status, sendErr := alertpkg.Deliver(ch, sample)
	result := alertChannelTestResult{Channel: name, Type: kind, StatusCode: status, Delivered: sendErr == nil}
	if sendErr != nil {
		result.Error = sendErr.Error()
		var refused *egress.RefusedError
		if errors.As(sendErr, &refused) {
			result.Refused = true
			result.Error = refused.Error()
		}
		var statusErr *alertpkg.StatusError
		if errors.As(sendErr, &statusErr) {
			result.ResponseBody = statusErr.Body
		}
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(result)
}
