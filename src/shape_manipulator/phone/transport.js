// Both JSON and streaming calls use the same private origin. The credential
// stays in the browser's cookie jar, even for the initial exchange.
class Failure extends Error {
  constructor(status, code) {
    super(code);
    this.status = status;
  }
}

async function request(path, { body, headers, signal, stream } = {}) {
  const response = await fetch("/v1/phone/" + path, {
    method: body == null ? "GET" : "POST",
    mode: "same-origin", credentials: "same-origin", redirect: "error", cache: "no-store",
    headers: {
      "X-Sm-Phone": document.documentElement.dataset.build,
      ...(body == null ? {} : { "Content-Type": "application/json" }),
      ...headers,
    },
    body, signal: signal || AbortSignal.timeout(10000),
  });
  if (response.ok && stream) return response.body.getReader();
  const data = await response.json();
  if (!response.ok) {
    if (data.error === "app_updated") location.reload();
    throw new Failure(response.status, data.error);
  }
  return data;
}

// Read SSE over fetch so reconnects can set Last-Event-ID and streams can
// also use POST. The service sends UTF-8 JSON and periodic comment frames.
async function streamEvents(path, options, receive) {
  const controller = new AbortController();
  const abort = () => controller.abort();
  options.signal.addEventListener("abort", abort, { once: true });
  let deadline;
  function reset(ms = 10000) {
    clearTimeout(deadline);
    deadline = setTimeout(abort, ms);
  }
  try {
    reset(options.openTimeout);
    const reader = await request(path, { ...options, signal: controller.signal, stream: true });
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) throw new Error("disconnected");
      reset();
      buffer += decoder.decode(value, { stream: true });
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop();
      for (const frame of frames) {
        let kind, id;
        const data = [];
        for (const line of frame.split(/\r?\n/)) {
          if (line.startsWith("event:")) kind = line.slice(6).trim();
          if (line.startsWith("id:")) id = line.slice(3).trim();
          if (line.startsWith("data:")) data.push(line.slice(5));
        }
        if (data.length) receive(kind, JSON.parse(data.join("\n")), id);
      }
    }
  } finally {
    clearTimeout(deadline);
    options.signal.removeEventListener("abort", abort);
    abort();
  }
}
