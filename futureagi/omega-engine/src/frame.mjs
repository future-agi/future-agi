/*
 * One frame is 4 bytes with a big-endian length and then one JSON object in UTF-8.
 * The limits count the object without the 4 bytes, and so does the host.
 */
const LARGEST_FRAME = { run: 64 * 1024, memory: 1024 * 1024 };
const HEADER_BYTES = 4;

/** The host broke the protocol. `code` is all it is told; no text of a frame is kept. */
export class ProtocolError extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

function parse(body) {
  try {
    const frame = JSON.parse(
      new TextDecoder("utf-8", { fatal: true }).decode(body),
    );
    return typeof frame === "object" && !Array.isArray(frame) ? frame : null;
  } catch {
    return null;
  }
}

/** One socket. A frame that is too large or broken closes it, without an answer. */
export class Connection {
  #socket;
  #largest;
  #chunks = [];
  #bytes = 0; // in `#chunks`
  #size; // of the frame whose header has been read
  #unread; // a frame that came before `receive` asked for it
  #waiter;
  #closing = new AbortController();

  /** Bytes of the newest frame, without its header. */
  size = 0;

  constructor(socket, role) {
    this.#socket = socket;
    this.#largest = LARGEST_FRAME[role];
    socket.on("data", (chunk) => this.#read(chunk));
    socket.on("close", () => this.#close());
    socket.on("error", () => this.#close());
  }

  /** Aborted when the socket closes, which is the only cancel there is. */
  get signal() {
    return this.#closing.signal;
  }

  get closed() {
    return this.signal.aborted;
  }

  send(frame) {
    this.signal.throwIfAborted();
    const body = Buffer.from(JSON.stringify(frame));
    const header = Buffer.alloc(HEADER_BYTES);
    header.writeUInt32BE(body.length);
    this.#socket.write(Buffer.concat([header, body]));
  }

  async receive() {
    this.signal.throwIfAborted();
    if (this.#unread) {
      const frame = this.#unread;
      this.#unread = undefined;
      return frame;
    }
    this.#waiter = Promise.withResolvers();
    return this.#waiter.promise;
  }

  /** Close it after everything that was sent has been written. */
  end() {
    this.#close();
    this.#socket.end();
  }

  // Chunks are joined only when a whole part is there, so a large frame that comes in
  // small pieces is not copied again and again.
  #read(chunk) {
    if (this.closed) return;
    this.#chunks.push(chunk);
    this.#bytes += chunk.length;
    while (!this.closed && this.#bytes >= (this.#size ?? HEADER_BYTES)) {
      const end = this.#size ?? HEADER_BYTES;
      const joined = Buffer.concat(this.#chunks);
      this.#chunks = [joined.subarray(end)];
      this.#bytes -= end;
      if (this.#size === undefined) {
        this.#size = joined.readUInt32BE(0);
        if (this.#size > this.#largest) this.#close();
      } else {
        this.size = this.#size;
        this.#size = undefined;
        this.#take(parse(joined.subarray(0, end)));
      }
    }
  }

  #take(frame) {
    // The host sends one frame and waits. More than one ahead of time is not kept,
    // or a host gone wrong could fill the memory of all runs.
    if (frame === null || this.#unread) return this.#close();
    const waiter = this.#waiter;
    this.#waiter = undefined;
    if (waiter) waiter.resolve(frame);
    else this.#unread = frame;
  }

  // Whoever waits for a frame or sends one now gets an error, and then calls `end`.
  #close() {
    if (this.closed) return;
    this.#closing.abort(new Error("closed"));
    this.#chunks = [];
    this.#waiter?.reject(this.signal.reason);
  }
}
