package emit

import (
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/bundle/canonjson"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// limitsMember is a provider's optional limits object, for the gateway
// entry:
//
//	{retry: {maxAttempts, retryOn, idempotentOnly?, honoursRetryAfter, maxRetryAfterSeconds?}, vendorRateLimit: {text, source}}
//
// idempotentOnly lists the retryOn statuses the runtime retries only for an
// idempotent tool (every listed status but 429); maxRetryAfterSeconds is
// the longest Retry-After it waits out, present when the policy honours
// Retry-After. Both match restmcp/retry.go.
//
// retry comes from the provider's retry block, vendorRateLimit from its
// cited rateLimits. Each part is left out when the manifest has no fact for
// it, and a provider with neither has no limits object. It is derived here,
// not stored in the records, so the bundle stays the source records as
// written.
func limitsMember(p *manifest.Provider) (canonjson.Object, error) {
	var limits canonjson.Object
	if r := p.Retry; r != nil && len(r.On) > 0 {
		on := make([]any, len(r.On))
		for i, s := range r.On {
			on[i] = int64(s)
		}
		retry := canonjson.Object{
			{Key: "maxAttempts", Value: int64(manifest.RetryMaxAttempts)},
			{Key: "retryOn", Value: on},
		}
		// A non-429 status is retried only for an idempotent tool.
		if only := idempotentOnlyStatuses(r); len(only) > 0 {
			list := make([]any, len(only))
			for i, s := range only {
				list[i] = int64(s)
			}
			retry = append(retry, canonjson.Member{Key: "idempotentOnly", Value: list})
		}
		retry = append(retry, canonjson.Member{Key: "honoursRetryAfter", Value: r.HonorRetryAfter})
		// A Retry-After longer than the cap is returned to the caller.
		if r.HonorRetryAfter {
			retry = append(retry, canonjson.Member{Key: "maxRetryAfterSeconds", Value: int64(manifest.RetryMaxWaitSeconds)})
		}
		limits = append(limits, canonjson.Member{Key: "retry", Value: retry})
	}
	text, source, err := vendorRateLimitText(p)
	if err != nil {
		return nil, err
	}
	if text != "" {
		limits = append(limits, canonjson.Member{Key: "vendorRateLimit", Value: canonjson.Object{
			{Key: "text", Value: text}, {Key: "source", Value: source},
		}})
	}
	return limits, nil
}

// vendorRateLimitText states every cited limit. source is the first limit's
// source; a limit cited elsewhere carries its own URL in the text, so no
// fact is left uncited. A limit with no source is refused.
func vendorRateLimitText(p *manifest.Provider) (text, source string, err error) {
	var parts []string
	for _, l := range p.RateLimits {
		if l.Source == "" {
			return "", "", errors.New("a vendor rate limit has no source: every catalog fact cites one")
		}
		part := fmt.Sprintf("%s requests per %s per %s", strconv.Itoa(l.Requests), l.Per, l.Scope)
		if source == "" {
			source = l.Source
		} else if l.Source != source {
			part += " (<" + l.Source + ">)"
		}
		parts = append(parts, part)
	}
	return strings.Join(parts, "; "), source, nil
}

// limitsDocText is the "Rate limits and retries" line of a provider's card,
// or "" when the manifest has no fact.
func limitsDocText(p *manifest.Provider) string {
	var parts []string
	if r := p.Retry; r != nil && len(r.On) > 0 {
		statuses := make([]string, len(r.On))
		for i, s := range r.On {
			statuses[i] = strconv.Itoa(s)
		}
		s := fmt.Sprintf("Retries on %s, up to %d attempts", strings.Join(statuses, ", "), manifest.RetryMaxAttempts)
		if r.HonorRetryAfter {
			s += ", honouring Retry-After"
		}
		s += "."
		if only := idempotentOnlyStatuses(r); len(only) > 0 {
			names := make([]string, len(only))
			for i, o := range only {
				names[i] = strconv.Itoa(o)
			}
			s += fmt.Sprintf(" A %s is retried only for an idempotent tool.", joinOr(names))
		}
		if r.HonorRetryAfter {
			s += fmt.Sprintf(" A Retry-After longer than %d seconds is returned to the caller, not waited out.", manifest.RetryMaxWaitSeconds)
		}
		parts = append(parts, s)
	}
	if text, source, err := vendorRateLimitText(p); err == nil && text != "" {
		parts = append(parts, "Vendor limit: "+mdText(text)+" (<"+source+">).")
	}
	return strings.Join(parts, " ")
}

// joinOr lists items as prose: "A", "A or B", "A, B or C".
func joinOr(items []string) string {
	switch len(items) {
	case 0:
		return ""
	case 1:
		return items[0]
	}
	return strings.Join(items[:len(items)-1], ", ") + " or " + items[len(items)-1]
}

// idempotentOnlyStatuses are the statuses of r the runtime retries only for
// an idempotent tool: all but 429, which the vendor refused before acting.
func idempotentOnlyStatuses(r *manifest.Retry) []int {
	var only []int
	for _, s := range r.On {
		if s != http.StatusTooManyRequests {
			only = append(only, s)
		}
	}
	return only
}
