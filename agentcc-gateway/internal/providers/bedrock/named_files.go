package bedrock

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"net/http"
	"runtime/debug"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/room"
)

const (
	// maxNamedFilesBytes is the most that the files of one request have together, as
	// the base64 text that goes to Bedrock. InvokeModel takes no larger body:
	// https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_InvokeModel.html
	maxNamedFilesBytes = 25_000_000

	// smallNamedFilesBytes is the most text that has room among the small ones.
	smallNamedFilesBytes = 1_000_000

	// memoryOfNamedFiles is the memory for each byte of that text until the request
	// is ready to be sent. From then on only the request holds it, once.
	memoryOfNamedFiles = 5

	// maxNamedFilesMemory is the memory limit above which the rooms grow no more.
	maxNamedFilesMemory = 16 << 30
)

// namedFilesRooms is the memory for the files of all requests, together an eighth of
// the Go memory limit, and what one request can need at least. Requests whose files are
// small have a quarter of it to themselves, so they do not wait for large ones.
var namedFilesRooms = sync.OnceValue(func() (rooms struct{ small, any *room.Room }) {
	const small, most = smallNamedFilesBytes * memoryOfNamedFiles, maxNamedFilesBytes * memoryOfNamedFiles
	part := min(debug.SetMemoryLimit(-1), maxNamedFilesMemory) / 32
	rooms.small = room.New(max(part, 2*small), small)
	rooms.any = room.New(max(3*part, most), 0)
	return rooms
})

// errNoRoom is the error of a file that is only measured.
var errNoRoom = errors.New("no room for the files of the request")

// namedFiles loads the files that one request names by address. When they do not fit,
// the request only measures the rest of them. Then it lets go of all, waits for the room
// that they need, and loads them again.
type namedFiles struct {
	ctx        context.Context
	small, any *room.Share
	size       int64 // of the base64 text of the files so far
	most       int64 // that size at its highest, with files that broke off
	measures   bool  // the files do not fit: they are read, and not kept
	waited     bool
	err        error // why the request cannot be sent, nil when it can
}

func newNamedFiles(ctx context.Context) *namedFiles {
	rooms, caller := namedFilesRooms(), admission.Caller(ctx)
	return &namedFiles{ctx: ctx, small: rooms.small.Share(caller), any: rooms.any.Share(caller)}
}

// again reports whether the request is to be translated again, after the wait for room.
// Nothing may hold the files of the last time any more.
func (f *namedFiles) again() bool {
	if f.err != nil || !f.measures {
		return false
	}
	f.close()
	need := f.most
	if f.waited { // the files are not what they were
		need = maxNamedFilesBytes
	}
	share := f.any
	if need <= smallNamedFilesBytes {
		share = f.small
	}
	f.size, f.measures, f.waited = 0, false, true
	if share.Wait(f.ctx, need*memoryOfNamedFiles) != nil {
		f.err = models.ErrEndedBeforeSend(f.ctx)
		return false
	}
	return true
}

// ready gives back the room that only the preparation of the request needed. A small
// request leaves the room of the small ones if it can, so that those which wait for
// Bedrock do not hold up those which load.
func (f *namedFiles) ready() {
	f.any.Keep(f.size)
	if f.any.Grow(f.size) {
		f.small.Close()
	}
	f.small.Keep(f.size)
}

func (f *namedFiles) close() {
	f.small.Close()
	f.any.Close()
}

// fits gets the room for size bytes of text, and reports whether it did. The files so far
// and this one have total bytes, 0 when that is not known. Large files get the room for
// all of them at once, small ones only for what has arrived, so a slow server does not
// take the room of other small ones.
func (f *namedFiles) fits(size, total int64) bool {
	total = max(size, total)
	if total <= smallNamedFilesBytes && f.any.Held() == 0 && f.small.Grow(size*memoryOfNamedFiles) {
		return true
	}
	if f.any.Grow(total * memoryOfNamedFiles) {
		f.small.Close()
		return true
	}
	return false
}

// image is the block of an image part, nil when the image cannot be sent. Claude on
// Bedrock takes images as base64 only, so one with an address is loaded.
func (f *namedFiles) image(address string) *bedrockContentBlock {
	if !strings.HasPrefix(address, "http://") && !strings.HasPrefix(address, "https://") {
		return convertImageToBedrock(address)
	}
	mediaType, data, err := f.load(address)
	if err != nil {
		return nil
	}
	return &bedrockContentBlock{Type: "image", Source: &imageSource{Type: "base64", MediaType: mediaType, Data: data}}
}

// load returns the media type and the base64 text of the file at address. An error is
// about this file alone unless f.err is set.
func (f *namedFiles) load(address string) (mediaType, data string, err error) {
	if f.err != nil {
		return "", "", f.err
	}
	file := &namedFile{files: f}
	if mediaType, err = file.download(address); err != nil {
		if f.err == nil && f.ctx.Err() != nil {
			f.err = models.ErrEndedBeforeSend(f.ctx)
		}
		return "", "", err
	}
	f.size += max(file.total-f.size, textBytes(file.bytes))
	if f.measures {
		return "", "", errNoRoom
	}
	return mediaType, file.text.String(), nil
}

// namedFile is one download. It writes the file to text as base64.
type namedFile struct {
	files *namedFiles
	text  strings.Builder
	coder io.WriteCloser // to text
	bytes int64
	total int64 // text of the files so far with all of this one, 0 when it is not known
}

func (n *namedFile) download(address string) (mediaType string, err error) {
	// The download ends with the call, but it is not the call: what watches the call's
	// own request, on its context, must not see this one.
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	defer context.AfterFunc(n.files.ctx, cancel)()

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, address, nil)
	if err != nil {
		return "", fmt.Errorf("downloading file: %w", err)
	}
	resp, err := sharedDownloadClient.Do(req)
	if err != nil {
		return "", fmt.Errorf("downloading file: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("downloading file: HTTP %d", resp.StatusCode)
	}
	if resp.ContentLength > 0 {
		n.total = n.files.size + textBytes(resp.ContentLength)
		if err := n.files.tooLarge(n.total); err != nil {
			return "", err
		}
	}

	n.coder = base64.NewEncoder(base64.StdEncoding, &n.text)
	if _, err := io.Copy(n, resp.Body); err != nil && err != errMeasured {
		return "", fmt.Errorf("reading file: %w", err)
	}
	_ = n.coder.Close()

	mediaType, _, _ = strings.Cut(resp.Header.Get("Content-Type"), ";")
	if mediaType = strings.TrimSpace(mediaType); mediaType == "" {
		mediaType = inferMediaType(address)
	}
	return mediaType, nil
}

// errMeasured ends the download of a file whose length its server has said.
var errMeasured = errors.New("the length of the file is known")

// Write gets the room for p before p is kept.
func (n *namedFile) Write(p []byte) (int, error) {
	n.bytes += int64(len(p))
	size := n.files.size + textBytes(n.bytes)
	if err := n.files.tooLarge(size); err != nil {
		return 0, err
	}
	n.files.most = max(n.files.most, size, n.total)
	if !n.files.measures && !n.files.fits(size, n.total) {
		n.files.measures = true
	}
	switch {
	case !n.files.measures:
		return n.coder.Write(p)
	case n.total > 0:
		return 0, errMeasured
	}
	return len(p), nil
}

// textBytes is the length of n bytes as base64.
func textBytes(n int64) int64 { return (n + 2) / 3 * 4 }

// tooLarge refuses the request when its files have size bytes of text and Bedrock takes
// no request with that much.
func (f *namedFiles) tooLarge(size int64) error {
	if size <= maxNamedFilesBytes {
		return nil
	}
	f.err = &models.APIError{
		NotSent: true,
		Status:  http.StatusRequestEntityTooLarge,
		Type:    models.ErrTypeInvalidRequest,
		Code:    "request_too_large",
		Message: fmt.Sprintf("bedrock: the files that the request names by address are together larger than %d bytes, the most that Bedrock accepts", maxNamedFilesBytes/4*3),
	}
	return f.err
}
