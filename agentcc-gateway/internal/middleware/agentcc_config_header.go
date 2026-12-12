package middleware

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The documented request headers RequestID reads before any other reader
// sees the request: x-agentcc-config, the x-agentcc-guardrail-policy
// alias, x-agentcc-property-<name>, x-agentcc-session-name and -path, and
// the client's own x-agentcc-request-id. Each one becomes the header (or the
// x-agentcc-metadata entry) the gateway already reads, so it is checked,
// bounded and applied exactly as that header is, on every route that reads
// it.

// Canonical request header names: the request header map's keys are
// canonical, and canonicalizing a name per request would allocate.
const (
	hdrConfig               = "X-Agentcc-Config"
	hdrGuardrailPolicyAlias = "X-Agentcc-Guardrail-Policy"
	hdrGuardrailPolicy      = "X-Guardrail-Policy"
	hdrClientRequestID      = "X-Agentcc-Request-Id"
	hdrSessionName          = "X-Agentcc-Session-Name"
	hdrSessionPath          = "X-Agentcc-Session-Path"
	hdrMetadata             = "X-Agentcc-Metadata"
	hdrPropertyPrefix       = "X-Agentcc-Property-"
	hdrMaxAttempts          = "X-Agentcc-Max-Attempts"
	hdrRetryDelayMs         = "X-Agentcc-Retry-Delay-Ms"
	hdrBackoff              = "X-Agentcc-Backoff"

	// HeaderClientRequestID is the response header that echoes the client's
	// own x-agentcc-request-id; x-agentcc-request-id stays the gateway's.
	HeaderClientRequestID = "X-Agentcc-Client-Request-Id"

	// HeaderConfigIgnored names, sorted and comma-separated, what an
	// x-agentcc-config the gateway answered holds but does not read: an
	// unread GatewayConfig section ("load_balance", "guardrails", ...) or
	// an unread field inside a section it reads ("cache.strategy",
	// "retry.jitter", ...). Absent when everything sent was applied.
	HeaderConfigIgnored = "X-Agentcc-Config-Ignored"

	// HeaderMetadataMalformed marks, on the request, an x-agentcc-metadata
	// that is not a JSON object and that foldIntoMetadata replaced with the
	// folded headers' object. Its value is the caller's header length in
	// bytes. The readers flag a malformed header, and the fold must not hide
	// one from them. It is never the caller's: readAgentccHeaders drops one a
	// caller sent.
	HeaderMetadataMalformed = "X-Agentcc-Metadata-Malformed"
)

// The metadata keys the folded headers are recorded under.
const (
	MetadataClientRequestID = "client_request_id"
	MetadataSessionName     = "session_name"
	MetadataSessionPath     = "session_path"
)

// Bounds. A value over its bound is a 400 naming the header, never cut.
const (
	MaxAgentccConfigBytes = 16 << 10
	maxClientRequestIDLen = 255 // as x-agentcc-session-id
	maxSessionNameLen     = 255
	maxSessionPathLen     = 1024
	maxPropertyNameLen    = 64
	maxPropertyValueLen   = 1024
	maxConfigStringLen    = 1024
)

const (
	errCodeAgentccConfig = "invalid_agentcc_config"
	errCodeAgentccHeader = "invalid_agentcc_header"
)

// readAgentccHeaders expands and folds the documented request headers into
// the headers the gateway reads, in place, and returns the client's own
// request id (validated) for the response to echo, what x-agentcc-config
// holds that is not read (HeaderConfigIgnored's value), and any parsed
// per-request retry/fallback/mirror config. A request that sends none of
// them is left untouched and costs no allocation. A refusal (400) changes
// nothing.
func readAgentccHeaders(h http.Header) (clientRequestID, configIgnored string, reqCfg *models.RequestConfig, apiErr *models.APIError) {
	delete(h, HeaderMetadataMalformed) // only foldIntoMetadata sets it
	if !hasAgentccRequestHeaders(h) {
		return "", "", nil, nil
	}
	if vs, ok := h[hdrConfig]; ok {
		if len(vs) != 1 {
			return "", "", nil, configError("is sent more than once; send one JSON object")
		}
		ignored, parsedCfg, apiErr := expandAgentccConfig(h, vs[0])
		if apiErr != nil {
			return "", "", nil, apiErr
		}
		configIgnored, reqCfg = ignored, parsedCfg
	}
	// The documented alias of X-Guardrail-Policy (the mode header the
	// guardrail plugin reads on every route it checks). The canonical name
	// wins when both are sent.
	if vs, ok := h[hdrGuardrailPolicyAlias]; ok && len(vs) > 0 {
		if _, set := h[hdrGuardrailPolicy]; !set {
			h[hdrGuardrailPolicy] = []string{vs[0]}
		}
	}
	clientRequestID, apiErr = foldIntoMetadata(h)
	if apiErr != nil {
		return "", "", nil, apiErr
	}
	return clientRequestID, configIgnored, reqCfg, nil
}

// hasAgentccRequestHeaders reports whether h carries any header
// readAgentccHeaders reads, without allocating.
func hasAgentccRequestHeaders(h http.Header) bool {
	for _, k := range [...]string{hdrConfig, hdrGuardrailPolicyAlias, hdrClientRequestID, hdrSessionName, hdrSessionPath} {
		if _, ok := h[k]; ok {
			return true
		}
	}
	for k := range h {
		if isPropertyHeader(k) {
			return true
		}
	}
	return false
}

func isPropertyHeader(k string) bool {
	return len(k) >= len(hdrPropertyPrefix) && strings.EqualFold(k[:len(hdrPropertyPrefix)], hdrPropertyPrefix)
}

// foldIntoMetadata records the client's request id, the session name and
// path and every x-agentcc-property-<name> as entries of the
// x-agentcc-metadata header, which every route reads through the caller
// metadata path and its blocklist of gateway-owned keys (so a property can
// never set org_id, key_type, cost, a budget or rate-limit key, ...). On a
// conflict a dedicated header (x-agentcc-request-id, -session-name,
// -session-path) wins over a property of the same key, so the logged
// client_request_id is always the echoed one, and both win over the same
// key in x-agentcc-metadata, as that header wins over the body's metadata.
// x-agentcc-property-env: prod is "env": "prod" in metadata.
func foldIntoMetadata(h http.Header) (string, *models.APIError) {
	var add map[string]string
	put := func(key, value string) {
		if add == nil {
			add = make(map[string]string, 4)
		}
		add[key] = value
	}
	clientID, apiErr := boundedHeader(h, hdrClientRequestID, "x-agentcc-request-id", maxClientRequestIDLen)
	if apiErr != nil {
		return "", apiErr
	}
	name, apiErr := boundedHeader(h, hdrSessionName, "x-agentcc-session-name", maxSessionNameLen)
	if apiErr != nil {
		return "", apiErr
	}
	path, apiErr := boundedHeader(h, hdrSessionPath, "x-agentcc-session-path", maxSessionPathLen)
	if apiErr != nil {
		return "", apiErr
	}
	for k, vs := range h {
		if !isPropertyHeader(k) || len(vs) == 0 {
			continue
		}
		prop := strings.ToLower(k[len(hdrPropertyPrefix):])
		header := "x-agentcc-property-" + prop
		if prop == "" || len(prop) > maxPropertyNameLen {
			return "", headerError(header, fmt.Sprintf("needs a property name of 1 to %d characters after x-agentcc-property-", maxPropertyNameLen))
		}
		if len(vs[0]) > maxPropertyValueLen {
			return "", headerError(header, fmt.Sprintf("is longer than %d characters", maxPropertyValueLen))
		}
		if !validHeaderText(vs[0]) {
			return "", headerError(header, "contains a control character")
		}
		put(prop, vs[0])
	}
	// The dedicated headers last: they win over a property of their key.
	if clientID != "" {
		put(MetadataClientRequestID, clientID)
	}
	if name != "" {
		put(MetadataSessionName, name)
	}
	if path != "" {
		put(MetadataSessionPath, path)
	}
	if len(add) == 0 {
		return clientID, nil
	}
	// The caller's own metadata object, when it is one. Anything else
	// carries no dimension a reader can keep, and is replaced; the readers
	// flag it from HeaderMetadataMalformed, as they flag it when nothing is
	// folded.
	obj := map[string]json.RawMessage{}
	if vs := h[hdrMetadata]; len(vs) > 0 {
		var cur map[string]json.RawMessage
		if json.Unmarshal([]byte(vs[0]), &cur) == nil && cur != nil {
			obj = cur
		} else if vs[0] != "" {
			h[HeaderMetadataMalformed] = []string{strconv.Itoa(len(vs[0]))}
		}
	}
	for k, v := range add {
		b, _ := json.Marshal(v)
		obj[k] = b
	}
	out, err := json.Marshal(obj)
	if err != nil {
		return "", headerError("x-agentcc-metadata", "could not be combined with the property headers: "+err.Error())
	}
	h[hdrMetadata] = []string{string(out)}
	return clientID, nil
}

// boundedHeader is h's value for canonical, refused (naming header) when it
// is longer than max characters or holds a control character.
func boundedHeader(h http.Header, canonical, header string, max int) (string, *models.APIError) {
	vs := h[canonical]
	if len(vs) == 0 || vs[0] == "" {
		return "", nil
	}
	if len(vs[0]) > max {
		return "", headerError(header, fmt.Sprintf("is longer than %d characters", max))
	}
	if !validHeaderText(vs[0]) {
		return "", headerError(header, "contains a control character")
	}
	return vs[0], nil
}

func headerError(header, reason string) *models.APIError {
	param := header
	e := models.ErrBadRequest(errCodeAgentccHeader, header+" "+reason)
	e.Param = &param
	return e
}

func configError(reason string) *models.APIError {
	param := "x-agentcc-config"
	e := models.ErrBadRequest(errCodeAgentccConfig, "x-agentcc-config "+reason)
	e.Param = &param
	return e
}

// validHeaderText reports whether s holds no control character other than
// a tab.
func validHeaderText(s string) bool {
	for i := 0; i < len(s); i++ {
		if c := s[i]; (c < 0x20 && c != '\t') || c == 0x7f {
			return false
		}
	}
	return true
}

// ---------------------------------------------------------------------------
// x-agentcc-config
// ---------------------------------------------------------------------------

// configKind is how a config key's JSON value becomes its header's text.
type configKind uint8

const (
	kindString   configKind = iota // a non-empty JSON string
	kindScalar                     // a string or a number; its header's own reader checks it
	kindProperty                   // a string, a number or a bool
	kindInt                        // a whole number from min (a number or a string of digits)
	kindDuration                   // a Go duration string above zero ("30s")
	kindTTL                        // whole seconds from 0, or a Go duration string
	kindBool                       // true or false; false asks for nothing
	kindObject                     // a JSON object (or a string holding one)
)

type configKey struct {
	kind configKind
	min  int64
}

// agentccConfigKeys are the keys x-agentcc-config accepts: each is a
// documented per-request header's name without "x-agentcc-", and its value
// becomes that header (x-agentcc-<key>) unless the request sends the header
// itself. Beside them it reads only the SDK's GatewayConfig sections
// (gatewayConfigSections). Nothing else is accepted: not the server's own
// headers, not the runtime token's org-id or deployment-id, not async (a
// different API shape), not Authorization or a standard HTTP header.
var agentccConfigKeys = func() map[string]configKey {
	m := map[string]configKey{
		// Tracking and correlation.
		"trace-id":     {kind: kindString},
		"session-id":   {kind: kindString},
		"session-name": {kind: kindString},
		"session-path": {kind: kindString},
		"request-id":   {kind: kindString},
		"user-id":      {kind: kindString},
		// Metadata (each property is "property-<name>").
		"metadata": {kind: kindObject},
		// Cache control.
		"cache-ttl":           {kind: kindTTL},
		"cache-namespace":     {kind: kindString},
		"cache-force-refresh": {kind: kindBool},
		// Routing control.
		"provider-lock":       {kind: kindString},
		"complexity-override": {kind: kindString},
		"auto-preference":     {kind: kindString},
		// Guardrails: the mode, as X-Guardrail-Policy.
		"guardrail-policy": {kind: kindString},
		// Timeouts and retries.
		"timeout":         {kind: kindDuration},
		"request-timeout": {kind: kindInt, min: 1},
		"max-attempts":    {kind: kindScalar},
		"retry-delay-ms":  {kind: kindScalar},
		"backoff":         {kind: kindString},
		// Logging.
		"log-content": {kind: kindString},
	}
	// The agent context headers (x-agentcc-<field>); their own reader
	// checks each value with its own 400.
	for _, s := range models.AgentFieldSuffixes {
		if _, ok := m[s]; !ok {
			m[s] = configKey{kind: kindScalar}
		}
	}
	m["ledger-id"] = configKey{kind: kindScalar}
	return m
}()

// gatewayConfigSections are the GatewayConfig sections the SDK's
// to_headers() nests in x-agentcc-config (concepts/configuration.mdx), and
// loadBalance, the TypeScript client's spelling of load_balance. A section
// is a JSON object or null. The gateway reads cache, retry, fallback and
// mirror; any unread non-null field inside those sections is named in
// HeaderConfigIgnored as "<section>.<field>". Every other section that sets
// anything is not read and is named in HeaderConfigIgnored, so such a
// request is answered as it was before the reader existed (200) and can see
// what was skipped. "timeout" is also the flat x-agentcc-timeout key: a
// string is that duration; a number, whose unit is not known, is named,
// never applied.
var gatewayConfigSections = map[string]bool{
	"cache": true, "retry": true, "fallback": true, "load_balance": true, "loadBalance": true,
	"guardrails": true, "routing": true, "mirror": true, "timeout": true,
}

// cacheSectionFields are the cache section's fields read, each as the flat
// config key (and so the header) it stands for; forceRefresh is the
// TypeScript client's spelling.
var cacheSectionFields = map[string]string{
	"ttl":           "cache-ttl",
	"namespace":     "cache-namespace",
	"force_refresh": "cache-force-refresh",
	"forceRefresh":  "cache-force-refresh",
}

// Bounds of what HeaderConfigIgnored can name and what the nested sections
// accept: a response header that grew with the request could be refused by a
// proxy in front of the gateway, and per-request retry/fallback/mirror
// settings are bounded to keep one request from multiplying upstream work.
const (
	maxIgnoredNames     = 32
	maxSectionFieldName = 64
	maxRetryRetries     = 4
	maxRetryAttempts    = 5
	maxRetryDelay       = 60 * time.Second
	maxRetryMultiplier  = 10.0
	maxStatusCodes      = 32
	maxFallbackTargets  = 15
	maxMirrorRules      = 5
	maxProviderNameLen  = 128
	maxModelNameLen     = 256
	maxExperimentIDLen  = 128
)

// configEntry is one header the config sets.
type configEntry struct {
	canonical string
	value     string
}

// configExpansion collects what one x-agentcc-config sets and names.
type configExpansion struct {
	entries []configEntry
	ignored []string
	// setBy is the config key (or section field, "cache.ttl") that sets
	// each header, so two that set the same one are refused.
	setBy    map[string]string
	retry    *models.RequestRetryConfig
	fallback *models.RequestFallbackConfig
	mirror   *models.RequestMirrorConfig
}

// claim records that source sets the header canonical, refused when another
// key of the config already does.
func (c *configExpansion) claim(canonical, source string) *models.APIError {
	if prev, dup := c.setBy[canonical]; dup {
		return configError(fmt.Sprintf("keys %q and %q both set %s; send one", prev, source, strings.ToLower(canonical)))
	}
	c.setBy[canonical] = source
	return nil
}

func (c *configExpansion) addIgnored(name string) {
	if !slices.Contains(c.ignored, name) {
		c.ignored = append(c.ignored, name)
	}
}

func (c *configExpansion) requestConfig() *models.RequestConfig {
	if c.retry == nil && c.fallback == nil && c.mirror == nil {
		return nil
	}
	return &models.RequestConfig{
		Retry:    c.retry,
		Fallback: c.fallback,
		Mirror:   c.mirror,
	}
}

// expandAgentccConfig parses raw, the x-agentcc-config header, and sets
// each header it names that the request does not send itself. It returns
// what the config holds that is not read (HeaderConfigIgnored's value, ""
// for nothing) and any structured per-request retry/fallback/mirror config.
// Every key is checked before any header is set, so a refusal changes
// nothing.
func expandAgentccConfig(h http.Header, raw string) (string, *models.RequestConfig, *models.APIError) {
	if len(raw) > MaxAgentccConfigBytes {
		return "", nil, configError(fmt.Sprintf("is larger than 16 KiB (%d bytes)", len(raw)))
	}
	dec := json.NewDecoder(strings.NewReader(raw))
	dec.UseNumber()
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return "", nil, configError("must be a JSON object whose keys are request header names without \"x-agentcc-\" (for example {\"cache-ttl\":300})")
	}
	seen := make(map[string]bool, 8)
	c := configExpansion{entries: make([]configEntry, 0, 8), setBy: make(map[string]string, 8)}
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			return "", nil, configError("is not valid JSON: " + err.Error())
		}
		key, _ := tok.(string)
		if seen[key] {
			return "", nil, configError(fmt.Sprintf("sets the key %q more than once", key))
		}
		seen[key] = true
		var value json.RawMessage
		if err := dec.Decode(&value); err != nil {
			return "", nil, configError("is not valid JSON: " + err.Error())
		}
		if gatewayConfigSections[key] && !(key == "timeout" && jsonKind(value) == '"') {
			if apiErr := c.section(key, value); apiErr != nil {
				return "", nil, apiErr
			}
			continue
		}
		e, ok, apiErr := configHeader(key, value)
		if apiErr != nil {
			return "", nil, apiErr
		}
		if apiErr := c.claim(http.CanonicalHeaderKey("x-agentcc-"+key), key); apiErr != nil {
			return "", nil, apiErr
		}
		if ok {
			c.entries = append(c.entries, e)
		}
	}
	if tok, err := dec.Token(); err != nil || tok != json.Delim('}') {
		return "", nil, configError("is not valid JSON")
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return "", nil, configError("has data after its JSON object")
	}
	if len(c.ignored) > maxIgnoredNames {
		return "", nil, configError(fmt.Sprintf("holds more than %d sections and fields the gateway does not read", maxIgnoredNames))
	}
	for _, e := range c.entries {
		// An explicit header wins.
		if _, ok := h[e.canonical]; !ok {
			h[e.canonical] = []string{e.value}
		}
	}
	reqCfg := c.requestConfig()
	if len(c.ignored) == 0 {
		return "", reqCfg, nil
	}
	sort.Strings(c.ignored)
	return strings.Join(c.ignored, ","), reqCfg, nil
}

// section reads the GatewayConfig section key: null asks for nothing; cache,
// retry, fallback and mirror objects are parsed; any other object that sets
// anything is named as not read, as is a numeric timeout. Anything else is
// refused.
func (c *configExpansion) section(key string, raw json.RawMessage) *models.APIError {
	switch jsonKind(raw) {
	case 'n':
		return nil
	case '{':
		switch key {
		case "cache":
			return c.cacheSection(raw)
		case "retry":
			return c.retrySection(raw)
		case "fallback":
			return c.fallbackSection(raw)
		case "mirror":
			return c.mirrorSection(raw)
		}
		var fields map[string]json.RawMessage
		if err := json.Unmarshal(raw, &fields); err != nil {
			return configError(fmt.Sprintf("key %q is not a valid JSON object", key))
		}
		for _, v := range fields {
			if jsonKind(v) != 'n' {
				c.addIgnored(key)
				break
			}
		}
		return nil
	case '0':
		if key == "timeout" {
			c.addIgnored(key)
			return nil
		}
	}
	if key == "timeout" {
		return configError(`key "timeout" must be a duration string such as "30s" (x-agentcc-timeout) or a GatewayConfig timeout object`)
	}
	return configError(fmt.Sprintf("key %q is a GatewayConfig section: send a JSON object (or null)", key))
}

// cacheSection reads the cache section's fields: ttl, namespace and
// force_refresh as the flat cache keys (each checked as that key is); every
// other non-null field is named as not read.
func (c *configExpansion) cacheSection(raw json.RawMessage) *models.APIError {
	return iterJSONObject("cache", raw, func(field string, value json.RawMessage) *models.APIError {
		source := "cache." + field
		flat, read := cacheSectionFields[field]
		if !read {
			c.addIgnored(source)
			return nil
		}
		e, ok, apiErr := configKeyHeader(source, flat, value)
		if apiErr != nil {
			return apiErr
		}
		if apiErr := c.claim(http.CanonicalHeaderKey("x-agentcc-"+flat), source); apiErr != nil {
			return apiErr
		}
		if ok {
			c.entries = append(c.entries, e)
		}
		return nil
	})
}

// retrySection reads the retry section's fields, expanding the retry headers
// when retry is not explicitly disabled and recording the full structured
// settings for the retryer. Every unread non-null field is named as
// "retry.<field>".
func (c *configExpansion) retrySection(raw json.RawMessage) *models.APIError {
	var cfg models.RequestRetryConfig
	hasKnown := false
	claimed := make(map[string]string, 4)
	claimLocal := func(slot, label, source string) *models.APIError {
		if prev, dup := claimed[slot]; dup {
			return configError(fmt.Sprintf("keys %q and %q both set %s; send one", prev, source, label))
		}
		claimed[slot] = source
		return nil
	}

	if apiErr := iterJSONObject("retry", raw, func(field string, value json.RawMessage) *models.APIError {
		source := "retry." + field
		switch field {
		case "enabled":
			b, ok := parseJSONBool(value)
			if !ok {
				return configError(fmt.Sprintf("key %q must be true or false", source))
			}
			cfg.Enabled = &b
			hasKnown = true
		case "max_retries", "maxRetries":
			n, ok := wholeJSONInt(value)
			if !ok || n < 0 || n > maxRetryRetries {
				return configError(fmt.Sprintf("key %q must be a whole number from 0 to %d", source, maxRetryRetries))
			}
			if apiErr := c.claim(hdrMaxAttempts, source); apiErr != nil {
				return apiErr
			}
			v := int(n)
			cfg.MaxRetries = &v
			hasKnown = true
		case "max_attempts", "maxAttempts":
			n, ok := wholeJSONInt(value)
			if !ok || n < 1 || n > maxRetryAttempts {
				return configError(fmt.Sprintf("key %q must be a whole number from 1 to %d", source, maxRetryAttempts))
			}
			if apiErr := c.claim(hdrMaxAttempts, source); apiErr != nil {
				return apiErr
			}
			v := int(n)
			cfg.MaxAttempts = &v
			hasKnown = true
		case "initial_delay", "initialDelay":
			d, apiErr := parseConfigDuration(source, value, maxRetryDelay)
			if apiErr != nil {
				return apiErr
			}
			if apiErr := c.claim(hdrRetryDelayMs, source); apiErr != nil {
				return apiErr
			}
			cfg.InitialDelay, cfg.InitialDelaySet = d, true
			hasKnown = true
		case "initial_delay_ms", "initialDelayMs", "retry_delay_ms", "retryDelayMs", "delay_ms", "delayMs":
			n, ok := wholeJSONInt(value)
			maxMs := int64(maxRetryDelay / time.Millisecond)
			if !ok || n < 0 || n > maxMs {
				return configError(fmt.Sprintf("key %q must be a whole number from 0 to %d", source, maxMs))
			}
			if apiErr := c.claim(hdrRetryDelayMs, source); apiErr != nil {
				return apiErr
			}
			cfg.InitialDelay, cfg.InitialDelaySet = time.Duration(n)*time.Millisecond, true
			hasKnown = true
		case "max_delay", "maxDelay":
			d, apiErr := parseConfigDuration(source, value, maxRetryDelay)
			if apiErr != nil {
				return apiErr
			}
			if apiErr := claimLocal("max_delay", "retry.max_delay", source); apiErr != nil {
				return apiErr
			}
			cfg.MaxDelay, cfg.MaxDelaySet = d, true
			hasKnown = true
		case "max_delay_ms", "maxDelayMs":
			n, ok := wholeJSONInt(value)
			maxMs := int64(maxRetryDelay / time.Millisecond)
			if !ok || n < 0 || n > maxMs {
				return configError(fmt.Sprintf("key %q must be a whole number from 0 to %d", source, maxMs))
			}
			if apiErr := claimLocal("max_delay", "retry.max_delay", source); apiErr != nil {
				return apiErr
			}
			cfg.MaxDelay, cfg.MaxDelaySet = time.Duration(n)*time.Millisecond, true
			hasKnown = true
		case "backoff", "backoff_strategy", "backoffStrategy":
			s, ok := parseJSONString(value)
			if !ok {
				return configError(fmt.Sprintf("key %q must be constant, linear or exponential", source))
			}
			lower := strings.ToLower(strings.TrimSpace(s))
			switch lower {
			case "constant", "linear", "exponential":
			default:
				return configError(fmt.Sprintf("key %q must be constant, linear or exponential", source))
			}
			if apiErr := c.claim(hdrBackoff, source); apiErr != nil {
				return apiErr
			}
			cfg.Backoff = lower
			hasKnown = true
		case "multiplier", "backoff_multiplier", "backoffMultiplier", "backoff_factor", "backoffFactor":
			f, ok := parseJSONFloat(value)
			if !ok || f <= 0 || f > maxRetryMultiplier {
				return configError(fmt.Sprintf("key %q must be a number above 0 up to %g", source, maxRetryMultiplier))
			}
			if apiErr := claimLocal("multiplier", "retry.multiplier", source); apiErr != nil {
				return apiErr
			}
			cfg.Multiplier = f
			hasKnown = true
		case "on_status_codes", "onStatusCodes", "status_codes", "statusCodes":
			codes, apiErr := parseStatusCodeList(source, value)
			if apiErr != nil {
				return apiErr
			}
			if apiErr := claimLocal("on_status_codes", "retry.on_status_codes", source); apiErr != nil {
				return apiErr
			}
			cfg.OnStatusCodes, cfg.StatusCodesSet = codes, true
			hasKnown = true
		case "on_timeout", "onTimeout", "retry_on_timeout", "retryOnTimeout":
			b, ok := parseJSONBool(value)
			if !ok {
				return configError(fmt.Sprintf("key %q must be true or false", source))
			}
			if apiErr := claimLocal("on_timeout", "retry.on_timeout", source); apiErr != nil {
				return apiErr
			}
			cfg.OnTimeout = &b
			hasKnown = true
		default:
			c.addIgnored(source)
		}
		return nil
	}); apiErr != nil {
		return apiErr
	}

	if !hasKnown {
		return nil
	}
	if cfg.Enabled == nil || *cfg.Enabled {
		if cfg.MaxRetries != nil {
			c.entries = append(c.entries, configEntry{
				canonical: hdrMaxAttempts,
				value:     strconv.Itoa(*cfg.MaxRetries + 1),
			})
		} else if cfg.MaxAttempts != nil {
			c.entries = append(c.entries, configEntry{
				canonical: hdrMaxAttempts,
				value:     strconv.Itoa(*cfg.MaxAttempts),
			})
		}
		if cfg.InitialDelaySet && cfg.InitialDelay%time.Millisecond == 0 {
			c.entries = append(c.entries, configEntry{
				canonical: hdrRetryDelayMs,
				value:     strconv.FormatInt(int64(cfg.InitialDelay/time.Millisecond), 10),
			})
		}
		if cfg.Backoff != "" {
			c.entries = append(c.entries, configEntry{
				canonical: hdrBackoff,
				value:     cfg.Backoff,
			})
		}
	}
	c.retry = &cfg
	return nil
}

// fallbackSection reads the fallback section's fields. Every unread non-null
// field is named as "fallback.<field>".
func (c *configExpansion) fallbackSection(raw json.RawMessage) *models.APIError {
	var cfg models.RequestFallbackConfig
	hasKnown := false
	claimed := make(map[string]string, 4)
	claimLocal := func(slot, label, source string) *models.APIError {
		if prev, dup := claimed[slot]; dup {
			return configError(fmt.Sprintf("keys %q and %q both set %s; send one", prev, source, label))
		}
		claimed[slot] = source
		return nil
	}

	if apiErr := iterJSONObject("fallback", raw, func(field string, value json.RawMessage) *models.APIError {
		source := "fallback." + field
		switch field {
		case "enabled":
			b, ok := parseJSONBool(value)
			if !ok {
				return configError(fmt.Sprintf("key %q must be true or false", source))
			}
			cfg.Enabled = &b
			hasKnown = true
		case "targets":
			if apiErr := claimLocal("targets", "fallback targets", source); apiErr != nil {
				return apiErr
			}
			targets, apiErr := c.parseFallbackTargets(source, value, true)
			if apiErr != nil {
				return apiErr
			}
			cfg.Targets, cfg.TargetsSet = targets, true
			hasKnown = true
		case "models":
			if apiErr := claimLocal("targets", "fallback targets", source); apiErr != nil {
				return apiErr
			}
			targets, apiErr := c.parseFallbackTargets(source, value, false)
			if apiErr != nil {
				return apiErr
			}
			cfg.Targets, cfg.TargetsSet = targets, true
			hasKnown = true
		case "on_status_codes", "onStatusCodes", "status_codes", "statusCodes":
			codes, apiErr := parseStatusCodeList(source, value)
			if apiErr != nil {
				return apiErr
			}
			if apiErr := claimLocal("on_status_codes", "fallback.on_status_codes", source); apiErr != nil {
				return apiErr
			}
			cfg.OnStatusCodes, cfg.StatusCodesSet = codes, true
			hasKnown = true
		case "on_timeout", "onTimeout", "fallback_on_timeout", "fallbackOnTimeout":
			b, ok := parseJSONBool(value)
			if !ok {
				return configError(fmt.Sprintf("key %q must be true or false", source))
			}
			if apiErr := claimLocal("on_timeout", "fallback.on_timeout", source); apiErr != nil {
				return apiErr
			}
			cfg.OnTimeout = &b
			hasKnown = true
		default:
			c.addIgnored(source)
		}
		return nil
	}); apiErr != nil {
		return apiErr
	}

	if !hasKnown {
		return nil
	}
	c.fallback = &cfg
	return nil
}

func (c *configExpansion) parseFallbackTargets(source string, raw json.RawMessage, allowObjects bool) ([]models.RequestFallbackTarget, *models.APIError) {
	if jsonKind(raw) != '[' {
		if allowObjects {
			return nil, configError(fmt.Sprintf("key %q must be an array of model names or target objects", source))
		}
		return nil, configError(fmt.Sprintf("key %q must be an array of model names", source))
	}
	var items []json.RawMessage
	if err := json.Unmarshal(raw, &items); err != nil {
		return nil, configError(fmt.Sprintf("key %q is not a valid JSON array", source))
	}
	if len(items) > maxFallbackTargets {
		return nil, configError(fmt.Sprintf("key %q holds more than %d targets", source, maxFallbackTargets))
	}
	if len(items) == 0 {
		return nil, nil
	}
	out := make([]models.RequestFallbackTarget, 0, len(items))
	for _, item := range items {
		switch jsonKind(item) {
		case '"':
			m, apiErr := parseBoundedString(source, item, maxModelNameLen)
			if apiErr != nil {
				return nil, apiErr
			}
			out = append(out, models.RequestFallbackTarget{Model: m})
		case '{':
			if !allowObjects {
				return nil, configError(fmt.Sprintf("key %q entries must be non-empty model strings", source))
			}
			var t models.RequestFallbackTarget
			if apiErr := iterJSONObject(source, item, func(field string, value json.RawMessage) *models.APIError {
				switch field {
				case "provider":
					p, apiErr := parseProviderName(source+".provider", value)
					if apiErr != nil {
						return apiErr
					}
					t.Provider = p
				case "model":
					m, apiErr := parseBoundedString(source+".model", value, maxModelNameLen)
					if apiErr != nil {
						return apiErr
					}
					t.Model = m
				default:
					c.addIgnored(source + "." + field)
				}
				return nil
			}); apiErr != nil {
				return nil, apiErr
			}
			if t.Provider == "" && t.Model == "" {
				return nil, configError(fmt.Sprintf("key %q entries must set model or provider", source))
			}
			out = append(out, t)
		default:
			if allowObjects {
				return nil, configError(fmt.Sprintf("key %q entries must be model strings or target objects", source))
			}
			return nil, configError(fmt.Sprintf("key %q entries must be non-empty model strings", source))
		}
	}
	return out, nil
}

// mirrorSection reads the mirror section's fields. Every unread non-null
// field is named as "mirror.<field>".
func (c *configExpansion) mirrorSection(raw json.RawMessage) *models.APIError {
	var cfg models.RequestMirrorConfig
	hasKnown := false
	claimed := make(map[string]string, 6)
	claimLocal := func(slot, label, source string) *models.APIError {
		if prev, dup := claimed[slot]; dup {
			return configError(fmt.Sprintf("keys %q and %q both set %s; send one", prev, source, label))
		}
		claimed[slot] = source
		return nil
	}
	var (
		targetKind          string
		targetSourceKey     string
		flatProvider        string
		flatModel           string
		sectionSourceModel  string
		sectionExperimentID string
		parsedRules         []models.RequestMirrorRule
	)
	claimTargetKind := func(kind, source string) *models.APIError {
		if kind == "flat" {
			if targetKind != "" && targetKind != "flat" {
				return configError(fmt.Sprintf("keys %q and %q both set mirror targets; send one", targetSourceKey, source))
			}
			if targetKind == "" {
				targetKind = "flat"
				targetSourceKey = source
			}
			return nil
		}
		if targetKind != "" {
			return configError(fmt.Sprintf("keys %q and %q both set mirror targets; send one", targetSourceKey, source))
		}
		targetKind = kind
		targetSourceKey = source
		return nil
	}

	if apiErr := iterJSONObject("mirror", raw, func(field string, value json.RawMessage) *models.APIError {
		source := "mirror." + field
		switch field {
		case "enabled":
			b, ok := parseJSONBool(value)
			if !ok {
				return configError(fmt.Sprintf("key %q must be true or false", source))
			}
			cfg.Enabled = &b
			hasKnown = true
		case "sample_rate", "sampleRate":
			rate, apiErr := parseSampleRate(source, value)
			if apiErr != nil {
				return apiErr
			}
			if apiErr := claimLocal("sample_rate", "mirror.sample_rate", source); apiErr != nil {
				return apiErr
			}
			cfg.SampleRate, cfg.SampleRateSet = rate, true
			hasKnown = true
		case "target_provider", "targetProvider", "provider":
			if apiErr := claimTargetKind("flat", source); apiErr != nil {
				return apiErr
			}
			if apiErr := claimLocal("target_provider", "mirror.target_provider", source); apiErr != nil {
				return apiErr
			}
			p, apiErr := parseProviderName(source, value)
			if apiErr != nil {
				return apiErr
			}
			flatProvider = p
			hasKnown = true
		case "target_model", "targetModel", "model":
			if apiErr := claimTargetKind("flat", source); apiErr != nil {
				return apiErr
			}
			if apiErr := claimLocal("target_model", "mirror.target_model", source); apiErr != nil {
				return apiErr
			}
			m, apiErr := parseBoundedString(source, value, maxModelNameLen)
			if apiErr != nil {
				return apiErr
			}
			flatModel = m
			hasKnown = true
		case "source_model", "sourceModel":
			if apiErr := claimLocal("source_model", "mirror.source_model", source); apiErr != nil {
				return apiErr
			}
			m, apiErr := parseBoundedString(source, value, maxModelNameLen)
			if apiErr != nil {
				return apiErr
			}
			sectionSourceModel = m
			hasKnown = true
		case "experiment_id", "experimentId":
			if apiErr := claimLocal("experiment_id", "mirror.experiment_id", source); apiErr != nil {
				return apiErr
			}
			id, apiErr := parseBoundedString(source, value, maxExperimentIDLen)
			if apiErr != nil {
				return apiErr
			}
			sectionExperimentID = id
			hasKnown = true
		case "target":
			if apiErr := claimTargetKind("target", source); apiErr != nil {
				return apiErr
			}
			rule, apiErr := c.parseMirrorRuleItem(source, value, true)
			if apiErr != nil {
				return apiErr
			}
			parsedRules = []models.RequestMirrorRule{rule}
			hasKnown = true
		case "targets":
			if apiErr := claimTargetKind("targets", source); apiErr != nil {
				return apiErr
			}
			rules, apiErr := c.parseMirrorRuleList(source, value, true)
			if apiErr != nil {
				return apiErr
			}
			parsedRules = rules
			hasKnown = true
		case "rules":
			if apiErr := claimTargetKind("rules", source); apiErr != nil {
				return apiErr
			}
			rules, apiErr := c.parseMirrorRuleList(source, value, false)
			if apiErr != nil {
				return apiErr
			}
			parsedRules = rules
			hasKnown = true
		default:
			c.addIgnored(source)
		}
		return nil
	}); apiErr != nil {
		return apiErr
	}

	if !hasKnown {
		return nil
	}
	if targetKind == "flat" {
		parsedRules = []models.RequestMirrorRule{{
			TargetProvider: flatProvider,
			TargetModel:    flatModel,
		}}
	}
	for i := range parsedRules {
		if parsedRules[i].SourceModel == "" {
			if sectionSourceModel != "" {
				parsedRules[i].SourceModel = sectionSourceModel
			} else {
				parsedRules[i].SourceModel = "*"
			}
		}
		if !parsedRules[i].SampleRateSet {
			if cfg.SampleRateSet {
				parsedRules[i].SampleRate = cfg.SampleRate
			} else {
				parsedRules[i].SampleRate = 1.0
			}
			parsedRules[i].SampleRateSet = true
		}
		if parsedRules[i].ExperimentID == "" && sectionExperimentID != "" {
			parsedRules[i].ExperimentID = sectionExperimentID
		}
	}
	cfg.Rules = parsedRules
	c.mirror = &cfg
	return nil
}

func (c *configExpansion) parseMirrorRuleList(source string, raw json.RawMessage, allowStrings bool) ([]models.RequestMirrorRule, *models.APIError) {
	if jsonKind(raw) != '[' {
		return nil, configError(fmt.Sprintf("key %q must be an array", source))
	}
	var items []json.RawMessage
	if err := json.Unmarshal(raw, &items); err != nil {
		return nil, configError(fmt.Sprintf("key %q is not a valid JSON array", source))
	}
	if len(items) > maxMirrorRules {
		return nil, configError(fmt.Sprintf("key %q holds more than %d entries", source, maxMirrorRules))
	}
	if len(items) == 0 {
		return nil, nil
	}
	out := make([]models.RequestMirrorRule, 0, len(items))
	for _, item := range items {
		rule, apiErr := c.parseMirrorRuleItem(source, item, allowStrings)
		if apiErr != nil {
			return nil, apiErr
		}
		out = append(out, rule)
	}
	return out, nil
}

func (c *configExpansion) parseMirrorRuleItem(source string, raw json.RawMessage, allowString bool) (models.RequestMirrorRule, *models.APIError) {
	switch jsonKind(raw) {
	case '"':
		if !allowString {
			return models.RequestMirrorRule{}, configError(fmt.Sprintf("key %q entries must be rule objects", source))
		}
		m, apiErr := parseBoundedString(source, raw, maxModelNameLen)
		if apiErr != nil {
			return models.RequestMirrorRule{}, apiErr
		}
		return models.RequestMirrorRule{TargetModel: m}, nil
	case '{':
		var rule models.RequestMirrorRule
		claimed := make(map[string]string, 5)
		claimLocal := func(slot, label, fieldSrc string) *models.APIError {
			if prev, dup := claimed[slot]; dup {
				return configError(fmt.Sprintf("keys %q and %q both set %s; send one", prev, fieldSrc, label))
			}
			claimed[slot] = fieldSrc
			return nil
		}
		if apiErr := iterJSONObject(source, raw, func(field string, value json.RawMessage) *models.APIError {
			fieldSrc := source + "." + field
			switch field {
			case "provider", "target_provider", "targetProvider":
				if apiErr := claimLocal("provider", source+".provider", fieldSrc); apiErr != nil {
					return apiErr
				}
				p, apiErr := parseProviderName(fieldSrc, value)
				if apiErr != nil {
					return apiErr
				}
				rule.TargetProvider = p
			case "model", "target_model", "targetModel":
				if apiErr := claimLocal("model", source+".model", fieldSrc); apiErr != nil {
					return apiErr
				}
				m, apiErr := parseBoundedString(fieldSrc, value, maxModelNameLen)
				if apiErr != nil {
					return apiErr
				}
				rule.TargetModel = m
			case "source_model", "sourceModel":
				if apiErr := claimLocal("source_model", source+".source_model", fieldSrc); apiErr != nil {
					return apiErr
				}
				m, apiErr := parseBoundedString(fieldSrc, value, maxModelNameLen)
				if apiErr != nil {
					return apiErr
				}
				rule.SourceModel = m
			case "sample_rate", "sampleRate":
				if apiErr := claimLocal("sample_rate", source+".sample_rate", fieldSrc); apiErr != nil {
					return apiErr
				}
				r, apiErr := parseSampleRate(fieldSrc, value)
				if apiErr != nil {
					return apiErr
				}
				rule.SampleRate, rule.SampleRateSet = r, true
			case "experiment_id", "experimentId":
				if apiErr := claimLocal("experiment_id", source+".experiment_id", fieldSrc); apiErr != nil {
					return apiErr
				}
				id, apiErr := parseBoundedString(fieldSrc, value, maxExperimentIDLen)
				if apiErr != nil {
					return apiErr
				}
				rule.ExperimentID = id
			default:
				c.addIgnored(fieldSrc)
			}
			return nil
		}); apiErr != nil {
			return models.RequestMirrorRule{}, apiErr
		}
		if rule.TargetProvider == "" && rule.TargetModel == "" {
			return models.RequestMirrorRule{}, configError(fmt.Sprintf("key %q entries must set target_provider or target_model", source))
		}
		return rule, nil
	default:
		if allowString {
			return models.RequestMirrorRule{}, configError(fmt.Sprintf("key %q entries must be target strings or objects", source))
		}
		return models.RequestMirrorRule{}, configError(fmt.Sprintf("key %q entries must be rule objects", source))
	}
}

func iterJSONObject(sectionName string, raw json.RawMessage, fn func(field string, value json.RawMessage) *models.APIError) *models.APIError {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return configError(fmt.Sprintf("key %q is not a valid JSON object", sectionName))
	}
	seen := make(map[string]bool, 8)
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			return configError(fmt.Sprintf("key %q is not a valid JSON object", sectionName))
		}
		field, _ := tok.(string)
		var value json.RawMessage
		if err := dec.Decode(&value); err != nil {
			return configError(fmt.Sprintf("key %q is not a valid JSON object", sectionName))
		}
		if field == "" || len(field) > maxSectionFieldName || !validSectionFieldName(field) {
			return configError(fmt.Sprintf("key %q has a field name that is not 1 to %d letters, digits, '_', '-' or '.'", sectionName, maxSectionFieldName))
		}
		source := sectionName + "." + field
		if seen[field] {
			return configError(fmt.Sprintf("sets the key %q more than once", source))
		}
		seen[field] = true
		if jsonKind(value) == 'n' {
			continue
		}
		if apiErr := fn(field, value); apiErr != nil {
			return apiErr
		}
	}
	return nil
}

func wholeJSONInt(raw json.RawMessage) (int64, bool) {
	if jsonKind(raw) != '0' {
		return 0, false
	}
	s := string(bytes.TrimSpace(raw))
	if n, err := strconv.ParseInt(s, 10, 64); err == nil {
		return n, true
	}
	return exactWholeNumber(s)
}

func parseJSONBool(raw json.RawMessage) (bool, bool) {
	switch jsonKind(raw) {
	case 't', 'f':
		var b bool
		if err := json.Unmarshal(raw, &b); err == nil {
			return b, true
		}
	}
	return false, false
}

func parseJSONString(raw json.RawMessage) (string, bool) {
	if jsonKind(raw) != '"' {
		return "", false
	}
	var s string
	if err := json.Unmarshal(raw, &s); err != nil {
		return "", false
	}
	return s, true
}

func parseJSONFloat(raw json.RawMessage) (float64, bool) {
	if jsonKind(raw) != '0' {
		return 0, false
	}
	f, err := strconv.ParseFloat(string(bytes.TrimSpace(raw)), 64)
	if err != nil || math.IsNaN(f) || math.IsInf(f, 0) {
		return 0, false
	}
	return f, true
}

func parseBoundedString(source string, raw json.RawMessage, maxLen int) (string, *models.APIError) {
	s, ok := parseJSONString(raw)
	if !ok {
		return "", configError(fmt.Sprintf("key %q must be a non-empty string", source))
	}
	s = strings.TrimSpace(s)
	if s == "" {
		return "", configError(fmt.Sprintf("key %q must be a non-empty string", source))
	}
	if len(s) > maxLen {
		return "", configError(fmt.Sprintf("key %q is longer than %d characters", source, maxLen))
	}
	if !validHeaderText(s) {
		return "", configError(fmt.Sprintf("key %q contains a control character", source))
	}
	return s, nil
}

func parseProviderName(source string, raw json.RawMessage) (string, *models.APIError) {
	s, apiErr := parseBoundedString(source, raw, maxProviderNameLen)
	if apiErr != nil {
		return "", apiErr
	}
	if strings.ContainsRune(s, '/') {
		return "", configError(fmt.Sprintf("key %q must not contain '/'", source))
	}
	return s, nil
}

func parseConfigDuration(source string, raw json.RawMessage, max time.Duration) (time.Duration, *models.APIError) {
	if s, ok := parseJSONString(raw); ok {
		d, err := time.ParseDuration(strings.TrimSpace(s))
		if err != nil || d < 0 || d > max {
			return 0, configError(fmt.Sprintf("key %q must be a duration from 0 to %s", source, max))
		}
		return d, nil
	}
	if f, ok := parseJSONFloat(raw); ok {
		if f < 0 || f > max.Seconds() {
			return 0, configError(fmt.Sprintf("key %q must be a duration from 0 to %s", source, max))
		}
		d := time.Duration(math.Round(f * float64(time.Second)))
		if d > max {
			d = max
		}
		return d, nil
	}
	return 0, configError(fmt.Sprintf("key %q must be a duration string such as \"500ms\" or seconds from 0 to %g", source, max.Seconds()))
}

func parseStatusCodeList(source string, raw json.RawMessage) ([]int, *models.APIError) {
	if jsonKind(raw) != '[' {
		return nil, configError(fmt.Sprintf("key %q must be an array of HTTP status codes from 400 to 599", source))
	}
	var items []json.RawMessage
	if err := json.Unmarshal(raw, &items); err != nil {
		return nil, configError(fmt.Sprintf("key %q must be an array of HTTP status codes from 400 to 599", source))
	}
	if len(items) > maxStatusCodes {
		return nil, configError(fmt.Sprintf("key %q holds more than %d status codes", source, maxStatusCodes))
	}
	var codes []int
	for _, item := range items {
		n, ok := wholeJSONInt(item)
		if !ok || n < 400 || n > 599 {
			return nil, configError(fmt.Sprintf("key %q must hold whole HTTP status codes from 400 to 599", source))
		}
		code := int(n)
		if !slices.Contains(codes, code) {
			codes = append(codes, code)
		}
	}
	return codes, nil
}

func parseSampleRate(source string, raw json.RawMessage) (float64, *models.APIError) {
	f, ok := parseJSONFloat(raw)
	if !ok || f < 0 || f > 1 {
		return 0, configError(fmt.Sprintf("key %q must be a number from 0 to 1", source))
	}
	return f, nil
}

// jsonKind is the kind of the JSON value raw: 'n' null, '{' object, '['
// array, '"' string, 't' or 'f' a bool, '0' a number.
func jsonKind(raw json.RawMessage) byte {
	b := bytes.TrimLeft(raw, " \t\r\n")
	if len(b) == 0 {
		return 0
	}
	switch c := b[0]; {
	case c == '-' || c >= '0' && c <= '9':
		return '0'
	default:
		return c
	}
}

func validSectionFieldName(s string) bool {
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '-' || c == '_' || c == '.') {
			return false
		}
	}
	return true
}

// configHeader is the header key's value sets, or ok false when the value
// asks for nothing (cache-force-refresh false).
func configHeader(key string, raw json.RawMessage) (configEntry, bool, *models.APIError) {
	if _, known := agentccConfigKeys[key]; !known {
		if prop, isProp := strings.CutPrefix(key, "property-"); isProp {
			if prop == "" || len(prop) > maxPropertyNameLen || prop != strings.ToLower(prop) || !validPropertyName(prop) {
				return configEntry{}, false, configError(fmt.Sprintf("key %q needs a lower-case property name of 1 to %d letters, digits, '-', '_' or '.'", key, maxPropertyNameLen))
			}
			return configValueHeader(key, key, configKey{kind: kindProperty}, raw)
		}
		return configEntry{}, false, configError(fmt.Sprintf("has the unknown key %q: its keys are the request header names without \"x-agentcc-\", in lower case, and the GatewayConfig sections (cache, retry, fallback, load_balance, guardrails, routing, mirror, timeout)", key))
	}
	return configKeyHeader(key, key, raw)
}

// configKeyHeader is the header the known config key flat sets from raw;
// source names the value in a refusal ("cache-ttl", or "cache.ttl" for a
// cache section field).
func configKeyHeader(source, flat string, raw json.RawMessage) (configEntry, bool, *models.APIError) {
	return configValueHeader(source, flat, agentccConfigKeys[flat], raw)
}

func configValueHeader(source, flat string, spec configKey, raw json.RawMessage) (configEntry, bool, *models.APIError) {
	value, ok, reason := configValue(spec, raw)
	if reason != "" {
		return configEntry{}, false, configError(fmt.Sprintf("key %q %s", source, reason))
	}
	if !ok {
		return configEntry{}, false, nil
	}
	if len(value) > maxConfigStringLen && spec.kind != kindObject {
		return configEntry{}, false, configError(fmt.Sprintf("key %q is longer than %d characters", source, maxConfigStringLen))
	}
	if !validHeaderText(value) {
		return configEntry{}, false, configError(fmt.Sprintf("key %q contains a control character", source))
	}
	return configEntry{canonical: http.CanonicalHeaderKey("x-agentcc-" + flat), value: value}, true, nil
}

// configValue is raw as its header's text under spec, ok false when it asks
// for nothing, or the reason it is refused.
func configValue(spec configKey, raw json.RawMessage) (value string, ok bool, reason string) {
	var v any
	dec := json.NewDecoder(strings.NewReader(string(raw)))
	dec.UseNumber()
	if err := dec.Decode(&v); err != nil {
		return "", false, "is not valid JSON"
	}
	switch spec.kind {
	case kindString:
		s, isStr := v.(string)
		if !isStr || s == "" {
			return "", false, "must be a non-empty string"
		}
		return s, true, ""
	case kindScalar, kindProperty:
		switch t := v.(type) {
		case string:
			if t == "" {
				return "", false, "must not be empty"
			}
			return t, true, ""
		case json.Number:
			return t.String(), true, ""
		case bool:
			if spec.kind == kindProperty {
				return strconv.FormatBool(t), true, ""
			}
		}
		if spec.kind == kindProperty {
			return "", false, "must be a string, a number or true/false"
		}
		return "", false, "must be a string or a number"
	case kindInt:
		n, isInt := wholeNumber(v)
		if !isInt || n < spec.min {
			return "", false, fmt.Sprintf("must be a whole number from %d", spec.min)
		}
		return strconv.FormatInt(n, 10), true, ""
	case kindDuration:
		s, isStr := v.(string)
		if !isStr {
			return "", false, `must be a duration string such as "30s" or "500ms" (for milliseconds use "request-timeout")`
		}
		if d, err := time.ParseDuration(s); err != nil || d <= 0 {
			return "", false, `must be a duration above zero such as "30s" or "500ms"`
		}
		return s, true, ""
	case kindTTL:
		if n, isInt := wholeNumber(v); isInt && n >= 0 {
			return strconv.FormatInt(n, 10), true, ""
		}
		if s, isStr := v.(string); isStr {
			if d, err := time.ParseDuration(s); err == nil && d >= 0 {
				return s, true, ""
			}
		}
		return "", false, `must be whole seconds from 0 or a duration string such as "5m"`
	case kindBool:
		b, isBool := v.(bool)
		if !isBool {
			return "", false, "must be true or false"
		}
		if !b {
			return "", false, ""
		}
		return "true", true, ""
	case kindObject:
		if s, isStr := v.(string); isStr {
			if !isJSONObjectText([]byte(s)) {
				return "", false, "must be a JSON object"
			}
			return s, true, ""
		}
		if _, isObj := v.(map[string]any); !isObj {
			return "", false, "must be a JSON object"
		}
		var compact bytes.Buffer
		if err := json.Compact(&compact, raw); err != nil {
			return "", false, "must be a JSON object"
		}
		return compact.String(), true, ""
	}
	return "", false, "is not accepted"
}

// wholeNumber is v as an integer when it is a JSON number whose value is
// exactly whole (300, 300.0, 3e2; a Python float such as ttl=300.0 arrives
// as 300.0) or a string of decimal digits.
func wholeNumber(v any) (int64, bool) {
	switch t := v.(type) {
	case json.Number:
		if n, err := strconv.ParseInt(t.String(), 10, 64); err == nil {
			return n, true
		}
		return exactWholeNumber(t.String())
	case string:
		n, err := strconv.ParseInt(t, 10, 64)
		return n, err == nil
	}
	return 0, false
}

// exactWholeNumber is the JSON number text s as an int64 when its value is
// exactly whole and fits. It reads the decimal digits themselves, never a
// float64 (which would round 3.0000000000000000001 to 3) and never a big
// number built from the exponent (whose cost grows with it).
func exactWholeNumber(s string) (int64, bool) {
	neg := strings.HasPrefix(s, "-")
	s = strings.TrimPrefix(s, "-")
	mantissa, exp := s, 0
	if i := strings.IndexAny(s, "eE"); i >= 0 {
		// The config is at most 16 KiB, so with an exponent past +-2^20 a
		// nonzero value is a fraction or past int64 (a zero one such as
		// 0e9999999 is refused too); the bound keeps the point arithmetic
		// below far from overflow.
		e, err := strconv.Atoi(s[i+1:])
		if err != nil || e > 1<<20 || e < -(1<<20) {
			return 0, false
		}
		mantissa, exp = s[:i], e
	}
	intPart, fracPart, _ := strings.Cut(mantissa, ".")
	digits := intPart + fracPart
	if digits == "" || strings.Trim(digits, "0123456789") != "" {
		return 0, false
	}
	// The value is 0.<digits> x 10^point once leading zeros are gone.
	trimmed := strings.TrimLeft(digits, "0")
	point := len(intPart) + exp - (len(digits) - len(trimmed))
	trimmed = strings.TrimRight(trimmed, "0")
	if trimmed == "" {
		return 0, true
	}
	// A digit right of the point is a fraction; more than 19 digits left of
	// it does not fit an int64.
	if len(trimmed) > point || point > 19 {
		return 0, false
	}
	text := trimmed + strings.Repeat("0", point-len(trimmed))
	if neg {
		text = "-" + text
	}
	n, err := strconv.ParseInt(text, 10, 64)
	if err != nil {
		return 0, false
	}
	return n, true
}

func isJSONObjectText(b []byte) bool {
	var m map[string]json.RawMessage
	return json.Unmarshal(b, &m) == nil && m != nil
}

func validPropertyName(s string) bool {
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !(c >= 'a' && c <= 'z' || c >= '0' && c <= '9' || c == '-' || c == '_' || c == '.') {
			return false
		}
	}
	return true
}
