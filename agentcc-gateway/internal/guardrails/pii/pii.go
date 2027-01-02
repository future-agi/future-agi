package pii

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"slices"
	"sort"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/startregexp"
)

// Remediation defines how detected PII is handled.
type Remediation int

const (
	// RemediationBlock reports PII without mutating content.
	RemediationBlock Remediation = iota
	// RemediationMask replaces PII with ***.
	RemediationMask
	// RemediationRedact replaces PII with [REDACTED:<type>].
	RemediationRedact
	// RemediationHash replaces PII with [SHA:<hash8>].
	RemediationHash
)

// Detection describes a single PII entity found in text.
type Detection struct {
	EntityType string `json:"type"`
	Value      string `json:"value"`
	Start      int    `json:"start"`
	End        int    `json:"end"`
}

type entityDetector struct {
	entityType string
	find       func(text string) [][]int // as FindAllStringIndex of its pattern
}

// internationalFormats is the key of New's config for it.
const internationalFormats = "international_formats"

// PIIGuardrail detects and optionally remediates PII in messages.
type PIIGuardrail struct {
	international    bool // internationalFormats
	detectors        []entityDetector
	remediation      Remediation
	maxEntities      int
	keepNonTextParts bool
	keepNonTextSet   bool
	enabledTypes     map[string]bool
	configErr        error
}

// New creates a PIIGuardrail from a rule config map.
//
// international_formats: true finds phone numbers of other countries and IBANs in groups
// (international.go). A rule without it finds what it found before there was this key: more
// finds would refuse requests that passed.
func New(cfg map[string]interface{}) *PIIGuardrail {
	g := &PIIGuardrail{
		remediation: RemediationBlock,
		maxEntities: 1,
		configErr:   validateConfig(cfg),
	}

	if cfg != nil {
		if v, ok := cfg["remediation"].(string); ok {
			g.remediation = parseRemediation(v)
		}
		if v, ok := cfg["keep_non_text_parts"].(bool); ok {
			g.keepNonTextParts = v
			g.keepNonTextSet = true
		}
		g.international = cfg[internationalFormats] == true
		if v, ok := cfg["max_entities"]; ok {
			switch n := v.(type) {
			case int:
				g.maxEntities = n
			case float64:
				g.maxEntities = int(n)
			}
		}
		if v, ok := cfg["entities"]; ok {
			if list, ok := v.([]interface{}); ok && len(list) > 0 {
				g.enabledTypes = make(map[string]bool, len(list))
				for _, item := range list {
					if s, ok := item.(string); ok {
						g.enabledTypes[s] = true
					}
				}
			}
		}
	}

	if g.maxEntities <= 0 {
		g.maxEntities = 1
	}

	g.detectors = buildDetectors(g.enabledTypes)
	return g
}

// ValidateConfig reports constructor-time selector errors for selected policies.
// Check remains permissive for legacy org/static callers; later config mutations
// cannot change the validation result of an already constructed checker.
func (g *PIIGuardrail) ValidateConfig() error { return g.configErr }

func validateConfig(cfg map[string]interface{}) error {
	if v, present := cfg["keep_non_text_parts"]; present {
		if _, ok := v.(bool); !ok {
			return fmt.Errorf("pii-detection keep_non_text_parts must be a boolean")
		}
	}
	if v, present := cfg[internationalFormats]; present {
		if _, ok := v.(bool); !ok {
			return fmt.Errorf("pii-detection %s must be a boolean", internationalFormats)
		}
	}
	value, present := cfg["entities"]
	if !present {
		return nil
	}
	list, ok := value.([]interface{})
	if !ok {
		return fmt.Errorf("pii-detection entities must be an array of supported detector names")
	}
	catalog := defaultPatterns()
	for _, item := range list {
		name, ok := item.(string)
		if !ok {
			return fmt.Errorf("pii-detection entities must contain only supported detector names")
		}
		if _, supported := catalog[name]; !supported {
			return fmt.Errorf("pii-detection entities contains an unsupported detector name")
		}
	}
	return nil
}

func (g *PIIGuardrail) Name() string            { return "pii-detection" }
func (g *PIIGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// ChecksRequestOnly marks that Check never reads the InspectionRequest.
func (g *PIIGuardrail) ChecksRequestOnly() {}

// ComputesOnly marks that Check only computes.
func (g *PIIGuardrail) ComputesOnly() bool { return true }

// ChecksMessageTexts marks that Check also reads each message of an answer by itself.
func (g *PIIGuardrail) ChecksMessageTexts() {}

// MutatesInput tells the dynamic scheduler to run remediation before parallel
// readers and publish only a completed check's private copy.
func (g *PIIGuardrail) MutatesInput() bool { return g.remediation != RemediationBlock }

var _ guardrails.InputRemediator = (*PIIGuardrail)(nil)

func (g *PIIGuardrail) effectiveRemediation(input *guardrails.CheckInput) Remediation {
	if g.remediation != RemediationBlock {
		return g.remediation
	}
	if input != nil && input.Action == guardrails.ActionRedact {
		return RemediationRedact
	}
	return RemediationBlock
}

func (g *PIIGuardrail) shouldKeepNonTextParts() bool {
	if g.keepNonTextSet || g.remediation != RemediationBlock {
		return g.keepNonTextParts
	}
	return true
}

// RewritesRequest says whether the check rewrites the messages it reads: a
// remediation other than block (guardrails.RequestRewriter).
func (g *PIIGuardrail) RewritesRequest() bool { return g.remediation != RemediationBlock }

// Masked is the check that rewrites the messages it reads
// (guardrails.Masker): g itself when its remediation already does (mask,
// redact or hash), else a copy of g that masks each match as "***". The copy
// shares g's detectors, which are read only, so g is unchanged.
func (g *PIIGuardrail) Masked() guardrails.Guardrail {
	if g.remediation != RemediationBlock {
		return g
	}
	masked := *g
	masked.remediation = RemediationMask
	return &masked
}

// Check scans messages for PII and returns a result: each message's text,
// and in the request the arguments of each tool call a message makes
// (guardrails.ArgumentTexts). With a remediation other than block (or under
// ActionRedact on pre-stage request messages) it rewrites each match where it
// is: in the message's content, and in the arguments (guardrails.RewriteArguments),
// which stay JSON when they are.
func (g *PIIGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if err := ctx.Err(); err != nil {
		return &guardrails.CheckResult{
			Pass:    false,
			Score:   1.0,
			Message: fmt.Sprintf("pii check interrupted: %v", err),
			Err:     err,
		}
	}
	if input == nil {
		return &guardrails.CheckResult{Pass: true}
	}

	rem := g.effectiveRemediation(input)
	reqRem := rem
	if input.Response != nil {
		// Post-stage checks inspect both sides without changing an already sent request.
		reqRem = RemediationBlock
	}

	var allDetections []Detection
	if input.Request != nil {
		for i := range input.Request.Messages {
			if err := ctx.Err(); err != nil {
				return &guardrails.CheckResult{
					Pass:    false,
					Score:   1.0,
					Message: fmt.Sprintf("pii check interrupted: %v", err),
					Err:     err,
				}
			}
			msg := &input.Request.Messages[i]
			if msg.Sample {
				continue
			}
			allDetections = g.checkContent(ctx, msg, allDetections, reqRem)
			for _, call := range msg.FunctionCalls() {
				allDetections = g.checkArguments(ctx, call, allDetections, reqRem)
			}
		}
	}
	if input.Response != nil {
		for i := range input.Response.Choices {
			if err := ctx.Err(); err != nil {
				return &guardrails.CheckResult{
					Pass:    false,
					Score:   1.0,
					Message: fmt.Sprintf("pii check interrupted: %v", err),
					Err:     err,
				}
			}
			responseRem := g.remediation
			if input.RewriteResponse {
				responseRem = rem
			}
			choice := &input.Response.Choices[i]
			beforeMessage, _ := json.Marshal(choice.Message)
			allDetections = g.checkContent(ctx, &choice.Message, allDetections, responseRem)
			for _, call := range choice.Message.FunctionCalls() {
				allDetections = g.checkArguments(ctx, call, allDetections, responseRem)
			}
			if input.RewriteResponse {
				afterMessage, _ := json.Marshal(choice.Message)
				if string(beforeMessage) != string(afterMessage) {
					choice.Logprobs = nil
				}
			}
		}
	}
	if err := ctx.Err(); err != nil {
		return &guardrails.CheckResult{
			Pass:    false,
			Score:   1.0,
			Message: fmt.Sprintf("pii check interrupted: %v", err),
			Err:     err,
		}
	}
	return g.buildResult(allDetections, rem)
}

// checkContent adds the matches in msg's content to detections and, with a
// remediation other than block, rewrites them in it.
func (g *PIIGuardrail) checkContent(ctx context.Context, msg *models.Message, detections []Detection, rem Remediation) []Detection {
	text, ok := guardrails.ContentText(msg.Content)
	if !ok || text == "" {
		return detections
	}
	found := g.detect(ctx, text)
	if len(found) == 0 {
		return detections
	}
	if rem != RemediationBlock {
		msg.Content = remediateContent(msg.Content, text, found, rem)
		if !g.shouldKeepNonTextParts() {
			msg.Content = models.OnlyText(msg.Content)
		}
	}
	return append(detections, found...)
}

// checkArguments adds the matches in a tool call's arguments to detections
// and, with a remediation other than block, rewrites them in the arguments.
// Each text of the arguments is read on its own (a member as "key: value"),
// so a match's start and end are offsets in that text.
func (g *PIIGuardrail) checkArguments(ctx context.Context, call *models.FunctionCall, detections []Detection, rem Remediation) []Detection {
	if call.Arguments == "" {
		return detections
	}
	if rem == RemediationBlock {
		for _, t := range guardrails.ArgumentTexts(ctx, call.Arguments) {
			detections = append(detections, g.detect(ctx, t.Text())...)
		}
		return detections
	}
	rewritten, changed := guardrails.RewriteArguments(ctx, call.Arguments, func(t guardrails.ArgumentText) guardrails.ArgumentText {
		text := t.Text()
		found := g.detect(ctx, text)
		if len(found) == 0 {
			return t
		}
		detections = append(detections, found...)
		return remediateArgument(t, text, found, rem)
	})
	if changed {
		call.Arguments = rewritten
	}
	return detections
}

// remediateArgument is t with each match of found, in text (t.Text()),
// rewritten. A match in the key rewrites the key; a match that starts in the
// key and runs into the value (a keyword and the number after it, as
// passport's pattern matches) rewrites the value's part of it, so the key
// stays; any other match rewrites the value.
func remediateArgument(t guardrails.ArgumentText, text string, found []Detection, rem Remediation) guardrails.ArgumentText {
	keyEnd, valueStart := 0, 0
	switch {
	case t.HasValue && t.Key != "":
		keyEnd, valueStart = len(t.Key), len(t.Key)+2
	case !t.HasValue:
		keyEnd, valueStart = len(t.Key), len(text)
	}
	var keyEdits, valueEdits []Detection
	for _, d := range mergeDetections(text, found) {
		token := remediate(d.Value, d.EntityType, rem)
		switch {
		case d.End <= keyEnd:
			keyEdits = append(keyEdits, Detection{Value: token, Start: d.Start, End: d.End})
		case d.Start < keyEnd && d.End <= valueStart:
			keyEdits = append(keyEdits, Detection{Value: token, Start: d.Start, End: keyEnd})
		default:
			start := max(d.Start, valueStart)
			valueEdits = append(valueEdits, Detection{Value: token, Start: start - valueStart, End: d.End - valueStart})
		}
	}
	if len(keyEdits) > 0 {
		t.Key = replaceRanges(t.Key, keyEdits)
	}
	if len(valueEdits) > 0 {
		t.Value = replaceRanges(t.Value, valueEdits)
	}
	return t
}

// replaceRanges is s with each edit's range [Start, End) replaced by its
// Value. The edits do not overlap.
func replaceRanges(s string, edits []Detection) string {
	sort.Slice(edits, func(i, j int) bool { return edits[i].Start < edits[j].Start })
	var b strings.Builder
	kept := 0
	for _, e := range edits {
		b.WriteString(s[kept:e.Start])
		b.WriteString(e.Value)
		kept = e.End
	}
	b.WriteString(s[kept:])
	return b.String()
}

// detect is the matches in text. When ctx is done it stops at the next detector,
// and Check reports the interruption.
func (g *PIIGuardrail) detect(ctx context.Context, text string) []Detection {
	var detections []Detection
	for _, d := range g.detectors {
		if ctx.Err() != nil {
			return detections
		}
		matches := d.find(text)
		switch d.entityType {
		case "phone":
			if matches = validPhoneMatches(text, matches); g.international {
				matches = withInternationalPhones(text, matches)
			}
		case "iban":
			if g.international {
				matches = append(matches, spacedIBANs(text)...)
			}
		}
		for _, m := range matches {
			detections = append(detections, Detection{
				EntityType: d.entityType,
				Value:      text[m[0]:m[1]],
				Start:      m[0],
				End:        m[1],
			})
		}
	}
	return detections
}

var (
	uuidSpanPattern = startregexp.MustCompile(`(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b`)
	hexTokenPattern = startregexp.MustCompile(`(?i)\b[0-9a-f]{12,}\b`)
)

func isASCIIAlphaNum(b byte) bool {
	return (b >= '0' && b <= '9') || (b >= 'a' && b <= 'z') || (b >= 'A' && b <= 'Z')
}

// validPhoneMatches is matches, the candidate phone matches in text, without
// those embedded inside larger identifiers (UUIDs, git SHAs, hex tokens, version
// strings, hyphenated/dotted IDs). Standalone and punctuated phone numbers stay.
func validPhoneMatches(text string, matches [][]int) [][]int {
	matches = slices.DeleteFunc(matches, func(m []int) bool { return continuesIdentifier(text, m[0], m[1]) })
	for _, identifier := range []*startregexp.Regexp{uuidSpanPattern, hexTokenPattern} {
		if len(matches) == 0 {
			break
		}
		// The spans and the matches are both in order, so a span that ends before
		// one match ends before every later one.
		spans := identifier.FindAllStringIndex(text, -1)
		matches = slices.DeleteFunc(matches, func(m []int) bool {
			for len(spans) > 0 && spans[0][1] <= m[0] {
				spans = spans[1:]
			}
			return len(spans) > 0 && spans[0][0] < m[1]
		})
	}
	return matches
}

// continuesIdentifier says whether the characters next to text[start:end] make
// it a part of a longer word, number or hyphenated or dotted ID.
func continuesIdentifier(text string, start, end int) bool {
	if start > 0 {
		prev := text[start-1]
		if isASCIIAlphaNum(prev) || prev == '_' {
			return true
		}
		if (prev == '-' || prev == '.') && start >= 2 && isASCIIAlphaNum(text[start-2]) {
			return true
		}
	}
	if end < len(text) {
		next := text[end]
		if isASCIIAlphaNum(next) || next == '_' {
			return true
		}
		if (next == '-' || next == '.') && end+1 < len(text) && isASCIIAlphaNum(text[end+1]) {
			return true
		}
	}
	return false
}

func (g *PIIGuardrail) buildResult(detections []Detection, rem Remediation) *guardrails.CheckResult {
	if len(detections) == 0 {
		return &guardrails.CheckResult{Pass: true, Score: 0}
	}

	score := math.Min(1.0, float64(len(detections))/float64(g.maxEntities))

	// Build details.
	detailList := make([]interface{}, len(detections))
	for i, d := range detections {
		displayed := d.Value
		if rem != RemediationBlock {
			displayed = remediate(d.Value, d.EntityType, rem)
		}
		detailList[i] = map[string]interface{}{
			"type":  d.EntityType,
			"value": displayed,
			"start": d.Start,
			"end":   d.End,
		}
	}

	types := uniqueTypes(detections)
	msg := fmt.Sprintf("Detected PII: %s (%d entities)", strings.Join(types, ", "), len(detections))

	return &guardrails.CheckResult{
		Pass:    false,
		Score:   score,
		Message: msg,
		Details: map[string]interface{}{
			"entities_found": len(detections),
			"detections":     detailList,
		},
	}
}

// mergeDetections is detections, in text, with the ones that overlap merged
// into one that spans them: its type is the type of the match that starts
// first (the longest, of those that start together), and its value is the
// text it spans. The result is sorted by start and does not overlap.
func mergeDetections(text string, detections []Detection) []Detection {
	sorted := make([]Detection, len(detections))
	copy(sorted, detections)
	sort.Slice(sorted, func(i, j int) bool {
		if sorted[i].Start != sorted[j].Start {
			return sorted[i].Start < sorted[j].Start
		}
		return sorted[i].End > sorted[j].End
	})
	var merged []Detection
	for _, d := range sorted {
		if n := len(merged); n > 0 && d.Start < merged[n-1].End {
			if d.End > merged[n-1].End {
				merged[n-1].End = d.End
				merged[n-1].Value = text[merged[n-1].Start:d.End]
			}
			continue
		}
		merged = append(merged, d)
	}
	return merged
}

// remediateContent is raw, a message's content whose text (models.ContentText)
// is text, with the detections in text replaced. That text joins the texts of the
// parts with a space, and a detection can span some of them: its replacement goes
// into the first, and the rest of it is cut from the others.
func remediateContent(raw json.RawMessage, text string, detections []Detection, rem Remediation) json.RawMessage {
	merged := mergeDetections(text, detections)
	start, next := 0, 0 // where the part's text starts in text, and the first detection that can be in it
	content, _ := models.RewriteContent(raw, func(part string) string {
		end := start + len(part)
		var edits []Detection
		for ; next < len(merged) && merged[next].Start < end; next++ {
			d := merged[next]
			if d.End > start {
				edit := Detection{Start: max(d.Start-start, 0), End: min(d.End, end) - start}
				if d.Start >= start {
					edit.Value = remediate(d.Value, d.EntityType, rem)
				}
				edits = append(edits, edit)
			}
			if d.End > end {
				break // it goes on in the next part
			}
		}
		start = end + 1
		return replaceRanges(part, edits)
	})
	return content
}

func remediate(value, entityType string, rem Remediation) string {
	switch rem {
	case RemediationMask:
		return "***"
	case RemediationRedact:
		return fmt.Sprintf("[REDACTED:%s]", entityType)
	case RemediationHash:
		h := sha256.Sum256([]byte(value))
		return fmt.Sprintf("[SHA:%x]", h[:4])
	default:
		return value
	}
}

func uniqueTypes(detections []Detection) []string {
	seen := make(map[string]bool)
	var types []string
	for _, d := range detections {
		if !seen[d.EntityType] {
			seen[d.EntityType] = true
			types = append(types, d.EntityType)
		}
	}
	return types
}

func parseRemediation(s string) Remediation {
	switch strings.ToLower(s) {
	case "mask":
		return RemediationMask
	case "redact":
		return RemediationRedact
	case "hash":
		return RemediationHash
	default:
		return RemediationBlock
	}
}

// buildDetectors is the detectors for enabled entity types, or all of them, in the order
// of their names.
func buildDetectors(enabled map[string]bool) []entityDetector {
	return slices.DeleteFunc(slices.Clone(allDetectors()), func(d entityDetector) bool {
		return enabled != nil && !enabled[d.entityType]
	})
}

var allDetectors = sync.OnceValue(func() (all []entityDetector) {
	for entityType, pattern := range defaultPatterns() {
		all = append(all, entityDetector{entityType, finder(entityType, pattern)})
	}
	slices.SortFunc(all, func(a, b entityDetector) int { return strings.Compare(a.entityType, b.entityType) })
	return all
})

// finder is FindAllStringIndex of pattern. It must not run a pattern from each place where
// a match can start when a part without an upper limit can read past the next such place.
func finder(entityType, pattern string) func(text string) [][]int {
	switch entityType {
	case "email":
		return emailFinder(pattern)
	case "url_credentials":
		re := regexp.MustCompile(pattern)
		return func(text string) [][]int { return re.FindAllStringIndex(text, -1) }
	}
	re := startregexp.MustCompile(pattern)
	return func(text string) [][]int { return re.FindAllStringIndex(text, -1) }
}

// emailFinder runs pattern from the start of the name in front of each "@".
func emailFinder(pattern string) func(text string) [][]int {
	re := regexp.MustCompile(`\A` + pattern)
	return func(text string) (found [][]int) {
		from := 0 // the end of the match before
		for i := 0; i < len(text); i++ {
			next := strings.IndexByte(text[i:], '@')
			if next < 0 {
				break
			}
			i += next
			start := i
			for start > from && (isASCIIAlphaNum(text[start-1]) || strings.IndexByte("._%+-", text[start-1]) >= 0) {
				start--
			}
			if start == i {
				continue // no name
			}
			if at := re.FindStringIndex(text[start:]); at != nil {
				from = start + at[1]
				found = append(found, []int{start, from})
			}
		}
		return found
	}
}

// defaultPatterns returns regex patterns for all supported PII entity types.
func defaultPatterns() map[string]string {
	return map[string]string{
		// Email: standard email pattern.
		"email": `[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}`,

		// Phone: US delimited formats (+1-555-123-4567, (555) 123-4567, 555.123.4567,
		// 555-123-4567, 555 123 4567) and E.164 +15551234567. Bare 10-digit runs
		// without separators are excluded to avoid matching UUIDs, git SHAs and IDs.
		// Numbers of other countries are found by withInternationalPhones, for a rule
		// that asks for them.
		"phone": `(?:\+?1[\s\-.]?)?(?:\([2-9]\d{2}\)[\s\-.]?|[2-9]\d{2}[\s\-.])\d{3}[\s\-.]\d{4}|\+1[2-9]\d{2}\d{3}\d{4}`,

		// SSN: 123-45-6789 or 123 45 6789 (RE2 compatible — excludes 000/666/9xx).
		"ssn": `\b(?:00[1-9]|0[1-9]\d|[1-5]\d{2}|6[0-5]\d|66[0-5]|66[7-9]|6[7-9]\d|[7-8]\d{2})[\-\s]\d{2}[\-\s]\d{4}\b`,

		// Credit card: Visa (4xxx), MC (51-55xx), Amex (34xx/37xx), Discover (6011/65xx).
		// Handles both 4-4-4-4 grouping and Amex 4-6-5 grouping.
		"credit_card": `\b(?:4\d{3}|5[1-5]\d{2}|6(?:011|5\d{2}))[\s\-]?\d{4}[\s\-]?\d{4}[\s\-]?\d{4}\b|\b3[47]\d{2}[\s\-]?\d{6}[\s\-]?\d{5}\b`,

		// IPv4 address.
		"ipv4": `\b(?:(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\b`,

		// IPv6 address (simplified: groups of hex separated by colons).
		"ipv6": `\b(?:[0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}\b`,

		// Date of birth patterns: require a birth-date cue so ordinary ISO/calendar
		// dates (e.g. meeting dates like 2026-12-10) are not falsely flagged as PII.
		"dob": `(?i)\b(?:date\s+of\s+birth|birth\s*date|birthday|born(?:\s+on)?|dob)\s*(?:is\s*)?[#:\s\-]*\b(?:\d{1,2}[/\-]\d{1,2}[/\-]\d{4}|\d{4}[/\-]\d{1,2}[/\-]\d{1,2})\b`,

		// US Passport: context keyword followed by 9 digits.
		"passport": `(?i)passport[#:\s]+[A-Z]?\d{8,9}\b`,

		// US Driver's license: context keyword followed by state letter + digits.
		"drivers_license": `(?i)(?:driver'?s?\s*(?:license|lic)|DL)[#:\s]+[A-Z]\d{4,12}\b`,

		// IBAN: 2-letter country code + 2 check digits + up to 30 alphanum. One in
		// groups of four is found by spacedIBANs, for a rule that asks for it.
		"iban": `\b[A-Z]{2}\d{2}[A-Z0-9]{4,30}\b`,

		// US ZIP code: 5+4 format only (5-digit alone is too common for false positives).
		"zip_code": `\b\d{5}\-\d{4}\b`,

		// AWS Access Key: starts with AKIA, 20 chars total.
		"aws_key": `\bAKIA[0-9A-Z]{16}\b`,

		// Generic API key patterns: sk-, key-, token prefixes.
		"api_key": `\b(?:sk|key|token)[\-_][a-zA-Z0-9]{20,}\b`,

		// URL with embedded credentials: https://user:pass@host.
		"url_credentials": `https?://[^\s:]+:[^\s@]+@[^\s/]+`,

		// MAC address: XX:XX:XX:XX:XX:XX or XX-XX-XX-XX-XX-XX.
		"mac_address": `\b[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}\b`,

		// US EIN (Tax ID): XX-XXXXXXX.
		"ein": `\b\d{2}\-\d{7}\b`,

		// Medical Record Number: MRN prefix + digits.
		"mrn": `\bMRN[\-\s]?\d{6,10}\b`,

		// Bitcoin address: starts with 1 or 3, 25-34 base58 chars.
		"bitcoin": `\b[13][a-km-zA-HJ-NP-Z1-9]{24,33}\b`,
	}
}
