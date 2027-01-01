package accountpool

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"regexp"
	"strings"
	"time"
	"unicode"
)

const (
	codexUsagePath        = "/backend-api/wham/usage"
	codexResetCreditsPath = "/backend-api/wham/rate-limit-reset-credits"
	codexResetConsumePath = codexResetCreditsPath + "/consume"

	// usageSnapshotLife is how long a usage reading is worth showing. An older
	// count of resets is unknown, not zero.
	usageSnapshotLife = 2 * time.Hour

	resetLockTTL       = time.Minute
	resetAttemptLife   = 7 * 24 * time.Hour
	resetSendLimit     = 25 * time.Second
	resetCreditsLimit  = 5 * time.Second
	maxResetTextLength = 120
)

// States of LimitResetStatus.
const (
	limitResetAvailable   = "available"
	limitResetNotNeeded   = "not_needed"  // there are resets, and no window has usage
	limitResetNone        = "none"        // the provider says there are none
	limitResetCooldown    = "cooldown"    // the next one can be used at NextAvailableAt
	limitResetExternal    = "external"    // the provider offers them only in its own apps
	limitResetUnsupported = "unsupported" // the provider has no resets
	limitResetUnknown     = "unknown"     // not read, or too long ago
)

// LimitResetStatus says whether a person can now use one of the resets that a
// provider grants to an account. This is another thing than the time at which a
// window resets by itself.
type LimitResetStatus struct {
	Supported       bool               `json:"supported"`
	State           string             `json:"state"`
	CanReset        bool               `json:"can_reset"`
	AvailableCount  *int               `json:"available_count"` // null when it is not known
	NextExpiresAt   *time.Time         `json:"next_expires_at"`
	NextAvailableAt *time.Time         `json:"next_available_at"`
	Credits         []LimitResetCredit `json:"credits"`
	SyncedAt        *time.Time         `json:"synced_at"`
}

// LimitResetCredit is one reset of an account. Its ID stays in the gateway.
type LimitResetCredit struct {
	Type        string     `json:"type,omitempty"`
	Status      string     `json:"status,omitempty"`
	GrantedAt   *time.Time `json:"granted_at,omitempty"`
	ExpiresAt   *time.Time `json:"expires_at,omitempty"`
	Title       string     `json:"title,omitempty"`
	Description string     `json:"description,omitempty"`

	id string
}

func (c LimitResetCredit) usable(now time.Time) bool {
	return (c.Status == "" || strings.EqualFold(c.Status, "available")) &&
		(c.ExpiresAt == nil || c.ExpiresAt.After(now)) && (c.GrantedAt == nil || !c.GrantedAt.After(now))
}

// limitResetReading is what the provider last said about an account's resets.
type limitResetReading struct {
	Count   int                `json:"count"`
	Credits []LimitResetCredit `json:"credits,omitempty"` // empty when only the count could be read
}

// limitResetStatus is a's status after reading, which came with windows at syncedAt.
func limitResetStatus(a *Account, reading *limitResetReading, syncedAt time.Time, windows []QuotaWindow, now time.Time) *LimitResetStatus {
	s := &LimitResetStatus{State: limitResetUnsupported, Credits: []LimitResetCredit{}}
	switch {
	case IsCodexOAuthAccount(a, CredentialMaterial{}):
		s.Supported, s.State = true, limitResetUnknown
	case hasAnthropicUsage(a):
		s.State = limitResetExternal
		return s
	default:
		return s
	}
	s.SyncedAt = timePtr(syncedAt)
	if reading == nil || now.Sub(syncedAt) > usageSnapshotLife {
		return s
	}
	count := reading.Count
	s.AvailableCount = &count
	s.Credits = append(s.Credits, reading.Credits...)
	usable := false
	for _, c := range reading.Credits {
		if c.usable(now) {
			usable = true
			if c.ExpiresAt != nil && (s.NextExpiresAt == nil || c.ExpiresAt.Before(*s.NextExpiresAt)) {
				s.NextExpiresAt = c.ExpiresAt
			}
		} else if c.GrantedAt != nil && c.GrantedAt.After(now) && (s.NextAvailableAt == nil || c.GrantedAt.Before(*s.NextAvailableAt)) {
			s.NextAvailableAt = c.GrantedAt
		}
	}
	unused := len(windows) > 0
	for _, w := range windows {
		unused = unused && !w.UsageUnknown && w.UsedPct == 0
	}
	switch {
	case count <= 0:
		s.State = limitResetNone
	case !usable && s.NextAvailableAt != nil:
		s.State = limitResetCooldown
	case unused:
		s.State = limitResetNotNeeded
	default:
		s.State = limitResetAvailable
		s.CanReset = !a.Paused && !a.ReauthRequired
	}
	return s
}

// hasAnthropicUsage reports whether a's usage is read from Anthropic.
func hasAnthropicUsage(a *Account) bool {
	return !IsCodexOAuthAccount(a, CredentialMaterial{}) &&
		(strings.EqualFold(strings.TrimSpace(a.Provider), "anthropic") ||
			strings.EqualFold(strings.TrimSpace(a.OAuthProvider), "anthropic") ||
			strings.EqualFold(strings.TrimSpace(a.OAuthProvider), "anthropic-oauth"))
}

// codexAccountHeaders are the headers besides the token that the ChatGPT
// backend wants on a call for account a.
func codexAccountHeaders(a *Account, creds CredentialMaterial) map[string]string {
	h := map[string]string{"originator": codexOriginatorHeader, "User-Agent": codexUserAgent()}
	id := strings.TrimSpace(a.ChatGPTAccountID)
	if id == "" {
		id = strings.TrimSpace(creds.ChatGPTAccountID)
	}
	if id != "" {
		h["ChatGPT-Account-Id"] = id
	}
	return h
}

// callCodexResets calls the ChatGPT backend about a's resets and decodes its
// answer into out. call names it in the log. A refusal is an *upstreamRefusal.
func (m *Manager) callCodexResets(ctx context.Context, a *Account, creds CredentialMaterial, method, path, call string, body, out any) error {
	m.mu.RLock()
	client, base := m.refreshClient, strings.TrimRight(strings.TrimSpace(m.providerBaseOverrides["codex-usage"]), "/")
	m.mu.RUnlock()
	if client == nil {
		return errors.New("limit reset HTTP client unavailable")
	}
	if base == "" {
		base = codexBackendBase
	}
	var payload io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return err
		}
		payload = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, base+path, payload)
	if err != nil {
		return err
	}
	if body != nil {
		// Without GetBody the transport cannot send a reset a second time by itself.
		req.GetBody = nil
		req.Header.Set("Content-Type", "application/json")
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Authorization", "Bearer "+creds.ActiveSecret())
	for k, v := range codexAccountHeaders(a, creds) {
		req.Header.Set(k, v)
	}
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return refusalOf(a, call, resp)
	}
	// A longer answer is cut off, and what is left is no JSON.
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	if err != nil {
		return err
	}
	return json.Unmarshal(raw, out)
}

// readResetCredits reads a's resets one by one, with their IDs.
func (m *Manager) readResetCredits(ctx context.Context, a *Account, creds CredentialMaterial) (*limitResetReading, error) {
	ctx, cancel := context.WithTimeout(ctx, resetCreditsLimit)
	defer cancel()
	var answer struct {
		AvailableCount *int `json:"available_count"`
		Credits        []struct {
			ID          string          `json:"id"`
			ResetType   string          `json:"reset_type"`
			Status      string          `json:"status"`
			GrantedAt   json.RawMessage `json:"granted_at"`
			ExpiresAt   json.RawMessage `json:"expires_at"`
			Title       string          `json:"title"`
			Description string          `json:"description"`
		} `json:"credits"`
	}
	if err := m.callCodexResets(ctx, a, creds, http.MethodGet, codexResetCreditsPath, "reset credits", nil, &answer); err != nil {
		return nil, err
	}
	reading := &limitResetReading{}
	now := m.now()
	for _, c := range answer.Credits {
		reading.Credits = append(reading.Credits, LimitResetCredit{
			id: c.ID, Type: plainText(c.ResetType), Status: plainText(c.Status),
			GrantedAt: jsonTime(c.GrantedAt, now), ExpiresAt: jsonTime(c.ExpiresAt, now),
			Title: plainText(c.Title), Description: plainText(c.Description),
		})
		if reading.Credits[len(reading.Credits)-1].usable(now) {
			reading.Count++
		}
	}
	if answer.AvailableCount != nil {
		reading.Count = *answer.AvailableCount
	}
	return reading, nil
}

// jsonTime reads a time that a provider wrote as text or as seconds since 1970.
func jsonTime(raw json.RawMessage, now time.Time) *time.Time {
	if len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	var s string
	if json.Unmarshal(raw, &s) != nil {
		s = string(raw)
	}
	t, ok := parseResetHeader(s, now)
	if !ok {
		return nil
	}
	t = t.UTC()
	return &t
}

// plainText is a provider's text on one line, without control characters, cut
// to a length that fits a row.
func plainText(s string) string {
	s = strings.Join(strings.Fields(strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return ' '
		}
		return r
	}, s)), " ")
	if runes := []rune(s); len(runes) > maxResetTextLength {
		s = string(runes[:maxResetTextLength])
	}
	return s
}

// Outcomes of a reset, LimitResetResult.Outcome.
const (
	resetDone            = "reset"
	resetAlreadyRedeemed = "already_redeemed" // by this same request
	resetNothingToReset  = "nothing_to_reset"
	resetNoCredit        = "no_credit"
	resetRefused         = "refused"
	resetReauthRequired  = "reauth_required"
	resetUnconfirmed     = "unconfirmed" // a reset may have been used; ask again with the same request ID
)

// LimitResetResult is the answer to a request to use a reset.
type LimitResetResult struct {
	AccountID       string         `json:"account_id"`
	RedeemRequestID string         `json:"redeem_request_id"`
	Outcome         string         `json:"outcome"`
	WindowsReset    int64          `json:"windows_reset"`
	Spent           *bool          `json:"spent"` // null when it is not known
	Reason          string         `json:"reason,omitempty"`
	Quota           *QuotaSnapshot `json:"quota,omitempty"`
}

// limitResetRefusal is why a request to use a reset was not started.
type limitResetRefusal struct {
	status          int
	code, message   string
	redeemRequestID string // of the request to finish first
}

func (e *limitResetRefusal) Error() string { return e.message }

// resetAttempt is one use of a reset, saved before the provider is asked, so
// that a repeated request can never use a second one.
type resetAttempt struct {
	RequestID    string    `json:"request_id"`
	CreditID     string    `json:"credit_id,omitempty"`
	UserID       string    `json:"user_id"`
	StartedAt    time.Time `json:"started_at"`
	Outcome      string    `json:"outcome,omitempty"` // "" while it is not confirmed
	WindowsReset int64     `json:"windows_reset,omitempty"`
}

var uuidPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

var errResetNotStarted = &limitResetRefusal{status: http.StatusServiceUnavailable, code: "reset_not_started",
	message: "The reset could not be recorded, so this request did not start one. Try again."}

var errResetInProgress = &limitResetRefusal{status: http.StatusConflict, code: "reset_in_progress",
	message: "Somebody is already resetting this account."}

// ConsumeLimitReset uses one of account id's resets for a person who may manage
// it. The same requestID always means the same reset: asking again finishes or
// repeats the first answer. The gateway never does this by itself.
func (m *Manager) ConsumeLimitReset(ctx context.Context, caller Caller, id, requestID string) (*LimitResetResult, error) {
	requestID = strings.ToLower(strings.TrimSpace(requestID))
	if !uuidPattern.MatchString(requestID) {
		return nil, &limitResetRefusal{status: http.StatusBadRequest, code: "invalid_request", message: "redeem_request_id must be a UUID"}
	}
	a, err := m.accountToManage(caller, id)
	if err != nil {
		return nil, err
	}
	switch {
	case !IsCodexOAuthAccount(a, CredentialMaterial{}):
		return nil, &limitResetRefusal{status: http.StatusBadRequest, code: "reset_unsupported", message: "This provider's limits cannot be reset from here."}
	case a.Paused:
		return nil, &limitResetRefusal{status: http.StatusConflict, code: "account_paused", message: "Resume the account before resetting its limit."}
	case a.ReauthRequired:
		return nil, &limitResetRefusal{status: http.StatusConflict, code: "reauth_required", message: "Sign in to the account again before resetting its limit."}
	}

	// A caller who leaves must not stop a reset halfway: its result has to be saved.
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 2*time.Minute)
	defer cancel()
	lock, owner := "reset_lock:"+a.ID, rand.Text()
	if ok, err := m.shared.AcquireLock(ctx, lock, owner, resetLockTTL); err != nil {
		return nil, errResetNotStarted
	} else if !ok {
		return nil, errResetInProgress
	}
	defer func() {
		ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), redisOpTimeout)
		defer cancel()
		m.shared.ReleaseLock(ctx, lock, owner)
	}()

	attemptKey := "reset:" + a.WorkspaceID + ":" + a.ID + ":" + requestID
	openKey := "reset_open:" + a.WorkspaceID + ":" + a.ID // the ID of the attempt that is not confirmed
	attempt := resetAttempt{RequestID: requestID, UserID: caller.UserID, StartedAt: m.now().UTC()}
	saved, repeated, err := m.shared.GetShared(ctx, attemptKey)
	if err != nil || repeated && json.Unmarshal([]byte(saved), &attempt) != nil {
		return nil, errResetNotStarted
	}
	if attempt.Outcome != "" {
		return m.resetResult(a, attempt, attempt.Outcome, ""), nil
	}
	if !repeated {
		open, found, err := m.shared.GetShared(ctx, openKey)
		if err != nil {
			return nil, errResetNotStarted
		}
		if found && open != requestID {
			return nil, &limitResetRefusal{status: http.StatusConflict, code: "reset_unresolved", redeemRequestID: open,
				message: "An earlier reset of this account is not confirmed. Check that one first."}
		}
	}

	mat, _, err := m.freshCredentials(ctx, a, false)
	if mat.ActiveSecret() == "" {
		return nil, err
	}
	if signInRefused(err) {
		m.MarkReauthRequired(a.ID, true)
		return m.resetResult(a, attempt, resetReauthRequired, ""), nil
	}
	if !repeated {
		// Without a credit named the provider picks the next one itself.
		if reading, err := m.readResetCredits(ctx, a, mat); err == nil {
			attempt.CreditID = nextResetCredit(reading.Credits, m.now())
		}
		if m.saveResetAttempt(ctx, attemptKey, attempt) != nil || m.shared.SetShared(ctx, openKey, requestID, resetAttemptLife) != nil {
			return nil, errResetNotStarted
		}
	}

	var answer struct {
		Code         string `json:"code"`
		WindowsReset int64  `json:"windows_reset"`
	}
	var refused *upstreamRefusal
	for try := 0; ; try++ {
		// The steps before can have taken longer than the lock lasts.
		if ok, err := m.shared.AcquireLock(ctx, lock, owner, resetLockTTL); err != nil || !ok {
			return nil, errResetInProgress
		}
		answer.Code, answer.WindowsReset, refused = "", 0, nil
		sendCtx, cancelSend := context.WithTimeout(ctx, resetSendLimit)
		err = m.callCodexResets(sendCtx, a, mat, http.MethodPost, codexResetConsumePath, "limit reset", struct {
			RedeemRequestID string `json:"redeem_request_id"`
			CreditID        string `json:"credit_id,omitempty"`
		}{requestID, attempt.CreditID}, &answer)
		cancelSend()
		if !errors.As(err, &refused) || refused.status != http.StatusUnauthorized || try > 0 {
			break
		}
		renewed, _, renewErr := m.freshCredentials(ctx, a, true)
		if renewErr != nil {
			break
		}
		mat = renewed
	}

	outcome, reason := resetUnconfirmed, ""
	switch {
	case err == nil:
		switch answer.Code {
		case resetDone, resetAlreadyRedeemed, resetNothingToReset, resetNoCredit:
			outcome = answer.Code
		}
	case refused != nil && refused.status == http.StatusUnauthorized:
		m.MarkReauthRequired(a.ID, true)
		outcome = resetReauthRequired
	case refused != nil && refused.status == http.StatusForbidden:
		outcome, reason = resetRefused, refused.Error()
	}
	slog.Info("accountpool.limit_reset", "workspace_id", a.WorkspaceID, "account_id", a.ID, "actor_user_id", caller.UserID,
		"outcome", outcome, "windows_reset", answer.WindowsReset)

	switch outcome {
	case resetDone, resetAlreadyRedeemed, resetNothingToReset, resetNoCredit:
		attempt.Outcome, attempt.WindowsReset = outcome, answer.WindowsReset
		if err := m.saveResetAttempt(ctx, attemptKey, attempt); err != nil {
			// It stays unconfirmed; asking again gives already_redeemed.
			slog.Warn("could not save the result of a limit reset", "account_id", a.ID, "error", err)
		} else {
			_ = m.shared.DeleteShared(ctx, openKey)
		}
	case resetRefused, resetReauthRequired:
		// Not used by this request, unless an earlier send of it was not answered.
		if !repeated {
			_ = m.shared.DeleteShared(ctx, attemptKey)
			_ = m.shared.DeleteShared(ctx, openKey)
		}
	}
	if outcome == resetDone || outcome == resetAlreadyRedeemed {
		m.quota.ClearRest(a.ID)
		if b, ok := m.store.(RestBroadcaster); ok {
			b.PublishRestCleared(a.ID)
		}
	}
	if outcome != resetUnconfirmed && outcome != resetReauthRequired {
		if latest, ok := m.store.Get(a.ID); ok {
			usageCtx, cancel := context.WithTimeout(ctx, usageProbeTimeout)
			defer cancel()
			if _, _, source, err := m.readUsage(usageCtx, latest, true); err != nil {
				slog.Warn("could not read the usage after a limit reset", "account_id", a.ID, "reason", sanitizeUsageProbeError(source, err))
			}
		}
	}
	res := m.resetResult(a, attempt, outcome, reason)
	if repeated && (outcome == resetRefused || outcome == resetReauthRequired) {
		res.Spent = nil
	}
	return res, nil
}

func (m *Manager) saveResetAttempt(ctx context.Context, key string, attempt resetAttempt) error {
	raw, err := json.Marshal(attempt)
	if err != nil {
		return err
	}
	return m.shared.SetShared(ctx, key, string(raw), resetAttemptLife)
}

// nextResetCredit is the ID of the usable credit that expires first, "" for none.
func nextResetCredit(credits []LimitResetCredit, now time.Time) string {
	var first *LimitResetCredit
	for i, c := range credits {
		if c.id == "" || !c.usable(now) {
			continue
		}
		if first == nil || c.ExpiresAt != nil && (first.ExpiresAt == nil || c.ExpiresAt.Before(*first.ExpiresAt)) {
			first = &credits[i]
		}
	}
	if first == nil {
		return ""
	}
	return first.id
}

func (m *Manager) resetResult(a *Account, attempt resetAttempt, outcome, reason string) *LimitResetResult {
	if latest, ok := m.store.Get(a.ID); ok {
		a = latest
	}
	quota := m.quotaOf(a)
	res := &LimitResetResult{AccountID: a.ID, RedeemRequestID: attempt.RequestID, Outcome: outcome,
		WindowsReset: attempt.WindowsReset, Reason: reason, Quota: &quota}
	if outcome != resetUnconfirmed {
		spent := outcome == resetDone || outcome == resetAlreadyRedeemed
		res.Spent = &spent
	}
	return res
}

// sharedUsageCheckEvery bounds how often one replica looks for a newer usage
// reading of another for the same account.
const sharedUsageCheckEvery = 15 * time.Second

func sharedUsageKey(accountID string) string { return "usage:" + accountID }

// shareUsage saves a usage reading for the other replicas and for a restart.
func (m *Manager) shareUsage(accountID string, upd UsageProbeUpdate) {
	raw, err := json.Marshal(upd)
	if err != nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), redisOpTimeout)
	defer cancel()
	if err := m.shared.SetShared(ctx, sharedUsageKey(accountID), string(raw), usageSnapshotLife); err != nil {
		slog.Warn("could not share an account's usage", "account_id", accountID, "error", err)
	}
}

// takeSharedUsage applies the usage reading of another replica when it is newer
// than this one's.
func (m *Manager) takeSharedUsage(a *Account) {
	if !IsCodexOAuthAccount(a, CredentialMaterial{}) && !hasAnthropicUsage(a) {
		return
	}
	now := time.Now()
	m.usageMu.Lock()
	if now.Sub(m.sharedUsageChecked[a.ID]) < sharedUsageCheckEvery {
		m.usageMu.Unlock()
		return
	}
	m.sharedUsageChecked[a.ID] = now
	m.usageMu.Unlock()
	ctx, cancel := context.WithTimeout(context.Background(), redisOpTimeout)
	defer cancel()
	raw, found, err := m.shared.GetShared(ctx, sharedUsageKey(a.ID))
	if err != nil || !found {
		return
	}
	var upd UsageProbeUpdate
	if json.Unmarshal([]byte(raw), &upd) == nil && upd.SyncedAt.After(m.quota.usageSyncedAt(a.ID)) {
		m.quota.ApplyUsageProbe(a.ID, upd)
	}
}

// restCleared is told by another replica that a limit of the account was reset.
func (m *Manager) restCleared(accountID string) {
	m.quota.ClearRest(accountID)
	m.usageMu.Lock()
	delete(m.sharedUsageChecked, accountID)
	delete(m.usageRefresh, accountID)
	m.usageMu.Unlock()
}

// quotaOf is the quota of a with the newest usage that any replica has read.
func (m *Manager) quotaOf(a *Account) QuotaSnapshot {
	m.takeSharedUsage(a)
	return m.quota.Snapshot(a)
}

// GetLimitReset handles GET /v1/account-pools/{id}/limit-reset.
func (h *HTTPHandler) GetLimitReset(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	id := extractAccountIDFromSubpath(r, "/limit-reset")
	if id == "" {
		writePoolError(w, http.StatusBadRequest, "invalid_request", "account id is required")
		return
	}
	view, err := h.mgr.GetAccount(caller, id)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	writePoolJSON(w, http.StatusOK, map[string]any{"account_id": id, "limit_reset": view.Quota.LimitReset})
}

// ConsumeLimitReset handles POST /-/account-pools/{id}/limit-reset/consume. It
// is registered for the control plane only, which knows whether a person or a
// support session asks; an API key must not use up a reset.
func (h *HTTPHandler) ConsumeLimitReset(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	id := extractAccountIDFromSubpath(r, "/limit-reset/consume")
	if id == "" {
		writePoolError(w, http.StatusBadRequest, "invalid_request", "account id is required")
		return
	}
	var req struct {
		RedeemRequestID string `json:"redeem_request_id"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		writeDecodeError(w, err)
		return
	}
	res, err := h.mgr.ConsumeLimitReset(r.Context(), caller, id, req.RedeemRequestID)
	var refusal *limitResetRefusal
	if errors.As(err, &refusal) {
		body := map[string]any{"code": refusal.code, "message": refusal.message, "type": "account_pool_error"}
		if refusal.redeemRequestID != "" {
			body["redeem_request_id"] = refusal.redeemRequestID
		}
		writePoolJSON(w, refusal.status, map[string]any{"error": body})
		return
	}
	if err != nil {
		writeMappedError(w, fmt.Errorf("limit reset: %w", err))
		return
	}
	writePoolJSON(w, http.StatusOK, res)
}
