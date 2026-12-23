package pii

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"sort"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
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
	pattern    *regexp.Regexp
}

// PIIGuardrail detects and optionally remediates PII in messages.
type PIIGuardrail struct {
	detectors        []entityDetector
	remediation      Remediation
	maxEntities      int
	keepNonTextParts bool
	keepNonTextSet   bool
	enabledTypes     map[string]bool
	configErr        error
}

// New creates a PIIGuardrail from a rule config map.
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
			allDetections = g.checkContent(msg, allDetections, reqRem)
			for k := range msg.ToolCalls {
				allDetections = g.checkArguments(ctx, &msg.ToolCalls[k].Function, allDetections, reqRem)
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
			allDetections = g.checkContent(&input.Response.Choices[i].Message, allDetections, g.remediation)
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
func (g *PIIGuardrail) checkContent(msg *models.Message, detections []Detection, rem Remediation) []Detection {
	text, ok := extractContentText(msg.Content)
	if !ok || text == "" {
		return detections
	}
	found := g.detect(text)
	if len(found) == 0 {
		return detections
	}
	if rem != RemediationBlock {
		if remediated, isMultipart := remediateMultipartContent(msg.Content, text, found, rem, g.shouldKeepNonTextParts()); isMultipart {
			msg.Content = remediated
		} else {
			msg.Content = marshalContentString(applyRemediation(text, found, rem))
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
			detections = append(detections, g.detect(t.Text())...)
		}
		return detections
	}
	rewritten, changed := guardrails.RewriteArguments(ctx, call.Arguments, func(t guardrails.ArgumentText) guardrails.ArgumentText {
		text := t.Text()
		found := g.detect(text)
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
	sort.Slice(edits, func(i, j int) bool { return edits[i].Start > edits[j].Start })
	for _, e := range edits {
		s = s[:e.Start] + e.Value + s[e.End:]
	}
	return s
}

func (g *PIIGuardrail) detect(text string) []Detection {
	var detections []Detection
	for _, d := range g.detectors {
		matches := d.pattern.FindAllStringIndex(text, -1)
		for _, m := range matches {
			if d.entityType == "phone" && !isValidPhoneMatch(text, m[0], m[1]) {
				continue
			}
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
	uuidSpanPattern = regexp.MustCompile(`(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b`)
	hexTokenPattern = regexp.MustCompile(`(?i)\b[0-9a-f]{12,}\b`)
)

func isASCIIAlphaNum(b byte) bool {
	return (b >= '0' && b <= '9') || (b >= 'a' && b <= 'z') || (b >= 'A' && b <= 'Z')
}

// isValidPhoneMatch rejects candidate phone matches embedded inside larger
// identifiers (UUIDs, git SHAs, hex tokens, version strings, hyphenated/dotted
// IDs) while preserving standalone and punctuated phone numbers.
func isValidPhoneMatch(text string, start, end int) bool {
	if start > 0 {
		prev := text[start-1]
		if isASCIIAlphaNum(prev) || prev == '_' {
			return false
		}
		if (prev == '-' || prev == '.') && start >= 2 && isASCIIAlphaNum(text[start-2]) {
			return false
		}
	}
	if end < len(text) {
		next := text[end]
		if isASCIIAlphaNum(next) || next == '_' {
			return false
		}
		if (next == '-' || next == '.') && end+1 < len(text) && isASCIIAlphaNum(text[end+1]) {
			return false
		}
	}
	for _, span := range uuidSpanPattern.FindAllStringIndex(text, -1) {
		if start < span[1] && end > span[0] {
			return false
		}
	}
	for _, span := range hexTokenPattern.FindAllStringIndex(text, -1) {
		if start < span[1] && end > span[0] {
			return false
		}
	}
	return true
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

// extractContentText extracts plain text from a Message's Content field.
// Content can be a JSON string or an array of content parts.
func extractContentText(raw json.RawMessage) (string, bool) {
	if len(raw) == 0 {
		return "", false
	}

	// Try string first.
	var s string
	if err := json.Unmarshal(raw, &s); err == nil {
		return s, true
	}

	// Try array of content parts.
	var parts []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	if err := json.Unmarshal(raw, &parts); err == nil {
		var texts []string
		for _, p := range parts {
			if p.Type == "text" && p.Text != "" {
				texts = append(texts, p.Text)
			}
		}
		if len(texts) > 0 {
			return strings.Join(texts, " "), true
		}
	}

	return "", false
}

func marshalContentString(s string) json.RawMessage {
	b, _ := json.Marshal(s)
	return b
}

// applyRemediation replaces all detections in text with remediated values.
// Matches that overlap (a URL's credentials and the email-shaped text in it)
// are replaced as one (mergeDetections); before, the second replacement
// sliced the text by offsets the first had moved, and the check panicked.
func applyRemediation(text string, detections []Detection, rem Remediation) string {
	merged := mergeDetections(text, detections)
	edits := make([]Detection, len(merged))
	for i, d := range merged {
		edits[i] = Detection{Value: remediate(d.Value, d.EntityType, rem), Start: d.Start, End: d.End}
	}
	return replaceRanges(text, edits)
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

// normalizeDetections sorts detections by Start ascending (longest End first on
// ties) and drops detections completely contained in or overlapping an earlier
// detection, preventing out-of-bounds slicing when multiple detectors overlap.
func normalizeDetections(detections []Detection) []Detection {
	if len(detections) <= 1 {
		out := make([]Detection, len(detections))
		copy(out, detections)
		return out
	}
	sorted := make([]Detection, len(detections))
	copy(sorted, detections)
	sort.Slice(sorted, func(i, j int) bool {
		if sorted[i].Start != sorted[j].Start {
			return sorted[i].Start < sorted[j].Start
		}
		return sorted[i].End > sorted[j].End
	})
	merged := make([]Detection, 0, len(sorted))
	for _, d := range sorted {
		if len(merged) == 0 || d.Start >= merged[len(merged)-1].End {
			merged = append(merged, d)
		} else if d.End > merged[len(merged)-1].End {
			// Extend the prior span to cover the overlapping tail.
			merged[len(merged)-1].End = d.End
		}
	}
	return merged
}

// remediateMultipartContent remediates multi-part array message content while
// preserving structured text parts. Non-text parts (images, files, audio, etc.)
// are dropped while remediation applies unless keepNonTextParts is true.
// Detections that span across adjacent text parts are replaced in the first
// overlapping part and stripped from subsequent parts.
//
// Parts are classified with the same case-insensitive struct decoding that
// guardrails.ExtractContentText uses, so a part keyed "Text" or "Type" is
// remediated exactly like the detector scanned it. If the text parts found
// here do not rebuild scannedText exactly, it returns false and the caller
// falls back to collapsing the message into one remediated string, so a
// mismatch can never let detected PII through.
func remediateMultipartContent(raw json.RawMessage, scannedText string, detections []Detection, rem Remediation, keepNonTextParts bool) (json.RawMessage, bool) {
	var rawParts []json.RawMessage
	if err := json.Unmarshal(raw, &rawParts); err != nil {
		return nil, false
	}

	type textPartInfo struct {
		partIdx int
		fields  map[string]json.RawMessage
		text    string
		start   int
		end     int
	}

	isTextPart := make([]bool, len(rawParts))
	emptyRaw := make(map[int]json.RawMessage)
	var textParts []textPartInfo
	offset := 0
	for i, rp := range rawParts {
		// Same decoding rules as guardrails.ExtractContentText: struct field
		// matching is case-insensitive and the last duplicate key wins.
		var part struct {
			Type string `json:"type"`
			Text string `json:"text"`
		}
		if err := json.Unmarshal(rp, &part); err != nil {
			continue
		}
		if part.Type != "text" {
			continue
		}
		isTextPart[i] = true
		partText := part.Text
		var fields map[string]json.RawMessage
		if err := json.Unmarshal(rp, &fields); err != nil || fields == nil {
			return nil, false
		}
		// Drop every case variant of the text key ("Text", "TEXT", ...) so
		// no unscanned or unremediated copy survives a duplicate key; the
		// rewritten value goes under "text".
		hasShadowedKey := false
		for k := range fields {
			if strings.EqualFold(k, "text") {
				if k != "text" {
					hasShadowedKey = true
				}
				delete(fields, k)
			}
		}
		if partText == "" {
			if hasShadowedKey {
				fields["text"] = marshalContentString("")
				encoded, err := json.Marshal(fields)
				if err != nil {
					return nil, false
				}
				emptyRaw[i] = encoded
			}
			continue
		}
		if len(textParts) > 0 {
			offset++ // single space separator matching guardrails.ExtractContentText
		}
		textParts = append(textParts, textPartInfo{
			partIdx: i,
			fields:  fields,
			text:    partText,
			start:   offset,
			end:     offset + len(partText),
		})
		offset += len(partText)
	}

	// Detection offsets are only valid if the parts rebuild the scanned text.
	joined := make([]string, len(textParts))
	for i, tp := range textParts {
		joined[i] = tp.text
	}
	if strings.Join(joined, " ") != scannedText {
		return nil, false
	}

	normalized := normalizeDetections(detections)
	updatedRaw := emptyRaw

	for _, tp := range textParts {
		var b strings.Builder
		cursor := 0
		for _, d := range normalized {
			if d.End <= tp.start || d.Start >= tp.end {
				continue
			}
			localStart := d.Start - tp.start
			if localStart < 0 {
				localStart = 0
			}
			localEnd := d.End - tp.start
			if localEnd > len(tp.text) {
				localEnd = len(tp.text)
			}
			if localStart > cursor {
				b.WriteString(tp.text[cursor:localStart])
			}
			// Emit the remediated replacement once in the first part where the
			// detection starts; strip the remainder from subsequent parts.
			if d.Start >= tp.start && d.Start < tp.end {
				b.WriteString(remediate(d.Value, d.EntityType, rem))
			}
			cursor = localEnd
		}
		if cursor < len(tp.text) {
			b.WriteString(tp.text[cursor:])
		}
		tp.fields["text"] = marshalContentString(b.String())
		encoded, err := json.Marshal(tp.fields)
		if err != nil {
			return nil, false
		}
		updatedRaw[tp.partIdx] = encoded
	}

	outParts := make([]json.RawMessage, 0, len(rawParts))
	for i, rp := range rawParts {
		if isTextPart[i] {
			if upd, ok := updatedRaw[i]; ok {
				outParts = append(outParts, upd)
			} else {
				outParts = append(outParts, rp)
			}
			continue
		}
		if keepNonTextParts {
			outParts = append(outParts, rp)
		}
	}

	encoded, err := json.Marshal(outParts)
	if err != nil {
		return nil, false
	}
	return encoded, true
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

// buildDetectors creates compiled regex detectors for enabled entity types.
func buildDetectors(enabled map[string]bool) []entityDetector {
	all := defaultPatterns()
	var detectors []entityDetector
	for entityType, pattern := range all {
		if enabled != nil && !enabled[entityType] {
			continue
		}
		detectors = append(detectors, entityDetector{
			entityType: entityType,
			pattern:    regexp.MustCompile(pattern),
		})
	}
	// Sort for deterministic order.
	sort.Slice(detectors, func(i, j int) bool {
		return detectors[i].entityType < detectors[j].entityType
	})
	return detectors
}

// defaultPatterns returns regex patterns for all supported PII entity types.
func defaultPatterns() map[string]string {
	return map[string]string{
		// Email: standard email pattern.
		"email": `[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}`,

		// Phone: US delimited formats (+1-555-123-4567, (555) 123-4567, 555.123.4567,
		// 555-123-4567, 555 123 4567) and E.164 +15551234567. Bare 10-digit runs
		// without separators are excluded to avoid matching UUIDs, git SHAs and IDs.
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

		// IBAN: 2-letter country code + 2 check digits + up to 30 alphanum.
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
