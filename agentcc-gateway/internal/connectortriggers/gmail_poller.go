package connectortriggers

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

const (
	defaultGmailAPIBaseURL = "https://gmail.googleapis.com"
	defaultGmailMaxPages   = 20
	maxGmailResponseBytes  = 2 << 20
	gmailTriggerEventName  = "new_email"
)

// GmailTokenSource supplies short-lived OAuth2 bearer tokens for a Gmail poll target.
// Tokens are fetched per poll cycle and never persisted in trigger state.
type GmailTokenSource interface {
	GmailAccessToken(ctx context.Context, target PollTarget) (string, error)
}

// GmailPollAdapter implements PollAdapter for Gmail delivery="poll" triggers
// using the Gmail REST API v1 history sync protocol (users.getProfile,
// users.history.list with historyTypes=messageAdded, and users.messages.get).
type GmailPollAdapter struct {
	Tokens        GmailTokenSource
	Client        *http.Client
	BaseURL       string
	MaxPages      int
	FetchMetadata bool
	Now           func() time.Time
}

// NewGmailPollAdapter returns a production GmailPollAdapter with an SSRF-guarded
// HTTP client (public-address dialing only, no redirects).
func NewGmailPollAdapter(tokens GmailTokenSource) *GmailPollAdapter {
	noProxy := func(*http.Request) (*url.URL, error) { return nil, nil }
	dial, pick := netguard.Proxied(net.Dialer{Timeout: 10 * time.Second}, false, noProxy)
	transport := &http.Transport{
		Proxy:                  pick,
		DialContext:            dial,
		DisableKeepAlives:      true,
		TLSHandshakeTimeout:    10 * time.Second,
		ResponseHeaderTimeout:  15 * time.Second,
		MaxResponseHeaderBytes: 8192,
	}
	return &GmailPollAdapter{
		Tokens: tokens,
		Client: &http.Client{
			Transport: transport,
			Timeout:   15 * time.Second,
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
		BaseURL:       defaultGmailAPIBaseURL,
		MaxPages:      defaultGmailMaxPages,
		FetchMetadata: true,
	}
}

func (a *GmailPollAdapter) now() time.Time {
	if a != nil && a.Now != nil {
		return a.Now().UTC()
	}
	return time.Now().UTC()
}

func (a *GmailPollAdapter) baseURL() string {
	if a != nil && strings.TrimSpace(a.BaseURL) != "" {
		return strings.TrimRight(strings.TrimSpace(a.BaseURL), "/")
	}
	return defaultGmailAPIBaseURL
}

func (a *GmailPollAdapter) maxPages() int {
	if a != nil && a.MaxPages > 0 {
		return a.MaxPages
	}
	return defaultGmailMaxPages
}

func (a *GmailPollAdapter) httpClient() *http.Client {
	if a != nil && a.Client != nil {
		return a.Client
	}
	return NewGmailPollAdapter(nil).Client
}

type gmailProfileResponse struct {
	EmailAddress  string `json:"emailAddress"`
	MessagesTotal int64  `json:"messagesTotal"`
	ThreadsTotal  int64  `json:"threadsTotal"`
	HistoryID     string `json:"historyId"`
}

type gmailHistoryResponse struct {
	History       []gmailHistoryRecord `json:"history"`
	NextPageToken string               `json:"nextPageToken"`
	HistoryID     string               `json:"historyId"`
}

type gmailHistoryRecord struct {
	ID            string                    `json:"id"`
	MessagesAdded []gmailHistoryMessageItem `json:"messagesAdded"`
}

type gmailHistoryMessageItem struct {
	Message gmailMessageStub `json:"message"`
}

type gmailMessageStub struct {
	ID       string   `json:"id"`
	ThreadID string   `json:"threadId"`
	LabelIDs []string `json:"labelIds,omitempty"`
}

type gmailMessageMetadata struct {
	ID           string   `json:"id"`
	ThreadID     string   `json:"threadId"`
	LabelIDs     []string `json:"labelIds,omitempty"`
	Snippet      string   `json:"snippet,omitempty"`
	HistoryID    string   `json:"historyId,omitempty"`
	InternalDate string   `json:"internalDate,omitempty"`
	Payload      struct {
		Headers []struct {
			Name  string `json:"name"`
			Value string `json:"value"`
		} `json:"headers"`
	} `json:"payload"`
}

func parseRetryAfter(val string, now time.Time) time.Duration {
	val = strings.TrimSpace(val)
	if val == "" {
		return 0
	}
	if secs, err := strconv.Atoi(val); err == nil && secs > 0 {
		return time.Duration(secs) * time.Second
	}
	if ts, err := http.ParseTime(val); err == nil && ts.After(now) {
		return ts.Sub(now)
	}
	return 0
}

func (a *GmailPollAdapter) doGmailJSON(ctx context.Context, rawURL, token string, out any) (int, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, rawURL, nil)
	if err != nil {
		return 0, &PollError{Code: "gmail_request_invalid", Retryable: false}
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Accept", "application/json")

	resp, err := a.httpClient().Do(req)
	if err != nil {
		var blocked *netguard.BlockedError
		if errors.As(err, &blocked) {
			return 0, &PollError{Code: "gmail_destination_refused", Retryable: false}
		}
		return 0, &PollError{Code: "gmail_transport_error", Retryable: true}
	}
	defer resp.Body.Close()

	body, err := io.ReadAll(io.LimitReader(resp.Body, maxGmailResponseBytes+1))
	if err != nil {
		return resp.StatusCode, &PollError{Code: "gmail_read_error", StatusCode: resp.StatusCode, Retryable: true}
	}
	if len(body) > maxGmailResponseBytes {
		return resp.StatusCode, &PollError{Code: "gmail_response_too_large", StatusCode: resp.StatusCode, Retryable: false}
	}

	switch {
	case resp.StatusCode >= 200 && resp.StatusCode < 300:
		if out != nil && len(body) > 0 {
			if err := json.Unmarshal(body, out); err != nil {
				return resp.StatusCode, &PollError{Code: "gmail_invalid_json", StatusCode: resp.StatusCode, Retryable: false}
			}
		}
		return resp.StatusCode, nil
	case resp.StatusCode == http.StatusNotFound:
		return resp.StatusCode, &PollError{Code: "gmail_not_found", StatusCode: resp.StatusCode, Retryable: false}
	case resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden:
		return resp.StatusCode, &PollError{Code: "gmail_unauthorized", StatusCode: resp.StatusCode, Retryable: false}
	case resp.StatusCode == http.StatusTooManyRequests:
		return resp.StatusCode, &PollError{
			Code:       "gmail_rate_limited",
			StatusCode: resp.StatusCode,
			Retryable:  true,
			RetryAfter: parseRetryAfter(resp.Header.Get("Retry-After"), a.now()),
		}
	case resp.StatusCode >= 500 && resp.StatusCode <= 599:
		return resp.StatusCode, &PollError{
			Code:       "gmail_upstream_unavailable",
			StatusCode: resp.StatusCode,
			Retryable:  true,
			RetryAfter: parseRetryAfter(resp.Header.Get("Retry-After"), a.now()),
		}
	default:
		return resp.StatusCode, &PollError{Code: "gmail_upstream_error", StatusCode: resp.StatusCode, Retryable: false}
	}
}

func (a *GmailPollAdapter) fetchProfileHistoryID(ctx context.Context, userID, token string) (string, error) {
	u := a.baseURL() + "/gmail/v1/users/" + url.PathEscape(userID) + "/profile"
	var prof gmailProfileResponse
	if _, err := a.doGmailJSON(ctx, u, token, &prof); err != nil {
		return "", err
	}
	if strings.TrimSpace(prof.HistoryID) == "" {
		return "", &PollError{Code: "gmail_missing_history_id", Retryable: true}
	}
	return strings.TrimSpace(prof.HistoryID), nil
}

func (a *GmailPollAdapter) fetchMessageMetadata(ctx context.Context, userID, msgID, token string) (*gmailMessageMetadata, bool, error) {
	q := url.Values{}
	q.Set("format", "metadata")
	for _, h := range []string{"From", "To", "Subject", "Date", "Message-ID"} {
		q.Add("metadataHeaders", h)
	}
	u := a.baseURL() + "/gmail/v1/users/" + url.PathEscape(userID) + "/messages/" + url.PathEscape(msgID) + "?" + q.Encode()
	var meta gmailMessageMetadata
	status, err := a.doGmailJSON(ctx, u, token, &meta)
	if err != nil {
		if status == http.StatusNotFound {
			// Message was deleted between history.list and messages.get; skip gracefully.
			return nil, false, nil
		}
		return nil, false, err
	}
	return &meta, true, nil
}

// Poll implements PollAdapter using Gmail history sync:
//   - Empty cursor seeds historyId from users.getProfile without emitting historical mail.
//   - Non-empty cursor queries users.history.list?startHistoryId=<cursor>&historyTypes=messageAdded.
//   - HTTP 404 on history.list (expired historyId) re-seeds cleanly via users.getProfile.
//   - Deduplicates message IDs across pages and builds canonical VerifiedEvents for Service.Accept.
func (a *GmailPollAdapter) Poll(ctx context.Context, target PollTarget, cursor string) (PollBatch, error) {
	if a == nil || a.Tokens == nil {
		return PollBatch{}, &PollError{Code: "gmail_tokens_unavailable", Retryable: false}
	}
	token, err := a.Tokens.GmailAccessToken(ctx, target)
	if err != nil || strings.TrimSpace(token) == "" {
		return PollBatch{}, &PollError{Code: "gmail_token_fetch_failed", Retryable: true}
	}
	userID := "me"
	if target.Metadata != nil && strings.TrimSpace(target.Metadata["userId"]) != "" {
		userID = strings.TrimSpace(target.Metadata["userId"])
	}

	// Initial baseline seed: record current historyId without flooding old mail.
	if strings.TrimSpace(cursor) == "" {
		hid, err := a.fetchProfileHistoryID(ctx, userID, token)
		if err != nil {
			return PollBatch{}, err
		}
		return PollBatch{NextCursor: hid, Seeded: true}, nil
	}

	labelID := ""
	if target.Metadata != nil {
		labelID = strings.TrimSpace(target.Metadata["labelId"])
	}

	seen := make(map[string]bool)
	ordered := make([]gmailMessageStub, 0)
	latestHistoryID := strings.TrimSpace(cursor)
	pageToken := ""

	for page := 0; page < a.maxPages(); page++ {
		q := url.Values{}
		q.Set("startHistoryId", strings.TrimSpace(cursor))
		q.Add("historyTypes", "messageAdded")
		if labelID != "" {
			q.Set("labelId", labelID)
		}
		if pageToken != "" {
			q.Set("pageToken", pageToken)
		}
		u := a.baseURL() + "/gmail/v1/users/" + url.PathEscape(userID) + "/history?" + q.Encode()

		var hr gmailHistoryResponse
		status, err := a.doGmailJSON(ctx, u, token, &hr)
		if err != nil {
			if status == http.StatusNotFound {
				// Gmail expired startHistoryId: re-seed from profile per Gmail sync guide.
				freshID, seedErr := a.fetchProfileHistoryID(ctx, userID, token)
				if seedErr != nil {
					return PollBatch{}, seedErr
				}
				return PollBatch{NextCursor: freshID, Seeded: true, Reseeded: true}, nil
			}
			return PollBatch{}, err
		}
		if strings.TrimSpace(hr.HistoryID) != "" {
			latestHistoryID = strings.TrimSpace(hr.HistoryID)
		}
		for _, rec := range hr.History {
			for _, item := range rec.MessagesAdded {
				msg := item.Message
				if msg.ID == "" || seen[msg.ID] {
					continue
				}
				seen[msg.ID] = true
				ordered = append(ordered, msg)
			}
		}
		if hr.NextPageToken == "" {
			break
		}
		pageToken = hr.NextPageToken
	}

	events := make([]VerifiedEvent, 0, len(ordered))
	eventName := target.Endpoint.Event
	if eventName == "" {
		eventName = gmailTriggerEventName
	}

	for _, stub := range ordered {
		data := map[string]any{
			"id":        stub.ID,
			"type":      eventName,
			"threadId":  stub.ThreadID,
			"historyId": latestHistoryID,
		}
		if len(stub.LabelIDs) > 0 {
			data["labelIds"] = stub.LabelIDs
		}
		occurredAt := a.now()

		if a.FetchMetadata {
			meta, ok, err := a.fetchMessageMetadata(ctx, userID, stub.ID, token)
			if err != nil {
				return PollBatch{}, err
			}
			if !ok {
				continue
			}
			if meta.ThreadID != "" {
				data["threadId"] = meta.ThreadID
			}
			if meta.HistoryID != "" {
				data["historyId"] = meta.HistoryID
			}
			if len(meta.LabelIDs) > 0 {
				data["labelIds"] = meta.LabelIDs
			}
			if meta.Snippet != "" {
				data["snippet"] = meta.Snippet
			}
			if meta.InternalDate != "" {
				data["internalDate"] = meta.InternalDate
				if ms, err := strconv.ParseInt(meta.InternalDate, 10, 64); err == nil && ms > 0 {
					occurredAt = time.UnixMilli(ms).UTC()
				}
			}
			for _, hdr := range meta.Payload.Headers {
				switch strings.ToLower(hdr.Name) {
				case "from":
					data["from"] = hdr.Value
				case "to":
					data["to"] = hdr.Value
				case "subject":
					data["subject"] = hdr.Value
				case "date":
					data["date"] = hdr.Value
				case "message-id":
					data["messageId"] = hdr.Value
				}
			}
		}

		envelopeBytes, err := json.Marshal(map[string]any{
			"event":       eventName,
			"connectorId": target.Endpoint.ConnectorID,
			"occurredAt":  occurredAt.Format(time.RFC3339),
			"data":        data,
		})
		if err != nil {
			return PollBatch{}, &PollError{Code: "gmail_envelope_encode_error", Retryable: false}
		}
		sum := sha256.Sum256(envelopeBytes)
		events = append(events, VerifiedEvent{
			ID:           stub.ID,
			Digest:       hex.EncodeToString(sum[:]),
			Envelope:     envelopeBytes,
			StickyReplay: true,
		})
	}

	return PollBatch{
		Events:     events,
		NextCursor: latestHistoryID,
	}, nil
}

// GmailPushNotification is the decoded payload of a Gmail Cloud Pub/Sub watch push.
type GmailPushNotification struct {
	EmailAddress string `json:"emailAddress"`
	HistoryID    string `json:"historyId"`
	MessageID    string `json:"messageId,omitempty"`
	Subscription string `json:"subscription,omitempty"`
}

// DecodeGmailPushNotification parses a standard Gmail Cloud Pub/Sub HTTP push body.
func DecodeGmailPushNotification(raw []byte) (GmailPushNotification, error) {
	var envelope struct {
		Message struct {
			Data      string `json:"data"`
			MessageID string `json:"messageId"`
		} `json:"message"`
		Subscription string `json:"subscription"`
	}
	if err := json.Unmarshal(raw, &envelope); err != nil || strings.TrimSpace(envelope.Message.Data) == "" {
		return GmailPushNotification{}, &Error{400, "invalid_gmail_push"}
	}
	decoded, err := base64.StdEncoding.DecodeString(envelope.Message.Data)
	if err != nil {
		decoded, err = base64.RawURLEncoding.DecodeString(envelope.Message.Data)
		if err != nil {
			return GmailPushNotification{}, &Error{400, "invalid_gmail_push"}
		}
	}
	var payload struct {
		EmailAddress string      `json:"emailAddress"`
		HistoryID    json.Number `json:"historyId"`
	}
	dec := json.NewDecoder(strings.NewReader(string(decoded)))
	dec.UseNumber()
	if err := dec.Decode(&payload); err != nil {
		return GmailPushNotification{}, &Error{400, "invalid_gmail_push"}
	}
	hid := strings.TrimSpace(payload.HistoryID.String())
	if strings.TrimSpace(payload.EmailAddress) == "" || hid == "" {
		return GmailPushNotification{}, &Error{400, "invalid_gmail_push"}
	}
	return GmailPushNotification{
		EmailAddress: strings.TrimSpace(payload.EmailAddress),
		HistoryID:    hid,
		MessageID:    strings.TrimSpace(envelope.Message.MessageID),
		Subscription: strings.TrimSpace(envelope.Subscription),
	}, nil
}

// HandleGmailPush decodes a Gmail Pub/Sub watch notification and immediately
// triggers an incremental history sync for the bound Gmail PollTarget.
func (p *Poller) HandleGmailPush(ctx context.Context, target PollTarget, rawPush []byte) (GmailPushNotification, PollResult, error) {
	notif, err := DecodeGmailPushNotification(rawPush)
	if err != nil {
		return GmailPushNotification{}, PollResult{}, err
	}
	res, err := p.ForcePollOnce(ctx, target)
	return notif, res, err
}
