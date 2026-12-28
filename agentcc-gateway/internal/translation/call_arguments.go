package translation

import "strings"

// CallArguments reads the arguments of a tool call, in pieces as they come, and says
// whether they end in the middle. A provider that stops at its length limit leaves the
// object of the arguments unfinished, and not each one says so in its finish_reason. It
// keeps none of the text, so a long call takes no memory. The zero value has read nothing.
type CallArguments struct {
	state argumentsState
	open  []byte // what closes the objects and lists that are open, the innermost last
	name  bool   // the text being read is the name of a member
	rest  string // what is left of true, false or null
	hex   int    // how many digits of a \u escape are left
}

type argumentsState byte

const (
	notBegun argumentsState = iota
	notJSON                 // no object, or something stands behind it
	isWhole
	// All below are in the middle of the object.
	atMemberOrEnd
	atMember
	atColon
	atValue
	atValueOrEnd
	afterValue
	inText
	inEscape
	inHex
	inWord
	// All below are in a number.
	afterMinus
	afterZero
	inInteger
	afterPoint
	inFraction
	afterE
	afterESign
	inExponent
)

// deepest is how deep encoding/json reads.
const deepest = 10000

// Write reads the next piece.
func (a *CallArguments) Write(piece string) {
	for i := 0; i < len(piece) && a.state != notJSON; i++ {
		a.read(piece[i])
	}
}

// CutOff says that the arguments began an object and end before it does.
func (a *CallArguments) CutOff() bool { return a.state > isWhole }

func (a *CallArguments) read(c byte) {
	switch a.state {
	case inText:
		switch {
		case c == '\\':
			a.state = inEscape
		case c == '"' && a.name:
			a.state = atColon
		case c == '"':
			a.state = afterValue
		case c < ' ':
			a.state = notJSON
		}
		return
	case inEscape:
		switch {
		case c == 'u':
			a.state, a.hex = inHex, 4
		case strings.IndexByte(`"\/bfnrt`, c) >= 0:
			a.state = inText
		default:
			a.state = notJSON
		}
		return
	case inHex:
		if a.hex--; strings.IndexByte("0123456789abcdefABCDEF", c) < 0 {
			a.state = notJSON
		} else if a.hex == 0 {
			a.state = inText
		}
		return
	case inWord:
		if a.rest[0] != c {
			a.state = notJSON
		} else if a.rest = a.rest[1:]; a.rest == "" {
			a.state = afterValue
		}
		return
	}
	if a.state >= afterMinus {
		if a.state = a.number(c); a.state != afterValue {
			return
		} // else c stands behind the number
	}
	if c == ' ' || c == '\t' || c == '\n' || c == '\r' {
		return
	}
	switch {
	case a.state == notBegun && c == '{':
		a.begin('}', atMemberOrEnd)
	case (a.state == atMemberOrEnd || a.state == atMember) && c == '"':
		a.state, a.name = inText, true
	case a.state == atColon && c == ':':
		a.state = atValue
	case a.state == atValue || a.state == atValueOrEnd && c != ']':
		a.value(c)
	case a.state == afterValue && c == ',':
		a.state = atMember
		if a.open[len(a.open)-1] == ']' {
			a.state = atValue
		}
	case (a.state == afterValue || a.state == atMemberOrEnd || a.state == atValueOrEnd) && c == a.open[len(a.open)-1]:
		a.open = a.open[:len(a.open)-1]
		a.state = afterValue
		if len(a.open) == 0 {
			a.state = isWhole
		}
	default:
		a.state = notJSON
	}
}

func (a *CallArguments) begin(end byte, state argumentsState) {
	a.open, a.state = append(a.open, end), state
	if len(a.open) > deepest {
		a.state = notJSON
	}
}

// value begins the value whose first byte is c.
func (a *CallArguments) value(c byte) {
	switch c {
	case '{':
		a.begin('}', atMemberOrEnd)
	case '[':
		a.begin(']', atValueOrEnd)
	case '"':
		a.state, a.name = inText, false
	case 't':
		a.state, a.rest = inWord, "rue"
	case 'f':
		a.state, a.rest = inWord, "alse"
	case 'n':
		a.state, a.rest = inWord, "ull"
	case '-':
		a.state = afterMinus
	case '0':
		a.state = afterZero
	case '1', '2', '3', '4', '5', '6', '7', '8', '9':
		a.state = inInteger
	default:
		a.state = notJSON
	}
}

// number is the state after c in a number, afterValue when the number ended before c.
func (a *CallArguments) number(c byte) argumentsState {
	digit := c >= '0' && c <= '9'
	switch a.state {
	case afterMinus:
		if c == '0' {
			return afterZero
		} else if digit {
			return inInteger
		}
		return notJSON
	case afterPoint:
		if digit {
			return inFraction
		}
		return notJSON
	case afterE:
		if c == '+' || c == '-' {
			return afterESign
		}
		fallthrough
	case afterESign:
		if digit {
			return inExponent
		}
		return notJSON
	}
	switch {
	case digit && a.state != afterZero:
		return a.state
	case c == '.' && (a.state == afterZero || a.state == inInteger):
		return afterPoint
	case (c == 'e' || c == 'E') && a.state != inExponent:
		return afterE
	}
	return afterValue
}
