package realtime

import (
	"log/slog"

	"github.com/gorilla/websocket"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// WithoutProviderMetadata returns a provider-frame filter for the speech
// relay: filter, when not nil (a speech policy's post-stage inspector), and
// then, on every text frame it releases, models.StripReservedKeys. The
// gateway alone writes agentcc_metadata (models.ReservedMetadataKey), so a
// member whose key reads as it, at any depth, in any case or escaped, is
// removed from what a speech vendor sends before the client gets it. Nothing
// else in the frame changes: its transcript, its text and every other member
// keep their bytes and their order.
//
// filter sees each frame exactly as the vendor sent it, so its decision
// (release, hold or refuse) is the one it made before the key was removed;
// only the frames it releases are cleaned. Binary frames are not JSON and
// pass as they are. A text frame that names the key but is not readable JSON
// is not relayed (a lenient client could still read the key in it); with an
// inspector, such a frame is one it refuses already.
func WithoutProviderMetadata(filter func(messageType int, data []byte) ([]Frame, error)) func(messageType int, data []byte) ([]Frame, error) {
	return func(messageType int, data []byte) ([]Frame, error) {
		frames := []Frame{{MessageType: messageType, Data: data}}
		if filter != nil {
			released, err := filter(messageType, data)
			if err != nil {
				return nil, err
			}
			frames = released
		}
		var out []Frame
		for _, frame := range frames {
			if frame.MessageType != websocket.TextMessage || !models.MentionsReservedKey(frame.Data) {
				out = append(out, frame)
				continue
			}
			stripped, _, readable := models.StripReservedKeys(frame.Data)
			if !readable {
				slog.Warn("speech provider frame not relayed: it names agentcc_metadata but is not readable JSON")
				continue
			}
			out = append(out, Frame{MessageType: frame.MessageType, Data: stripped})
		}
		return out, nil
	}
}
