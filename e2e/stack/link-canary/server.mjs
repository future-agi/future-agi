// Owned negative-check listener: offline link evaluators must leave its journal
// empty, even for public-numbered, private-host or redirecting destinations.
// Evaluator-facing networks are internal; a separate bridge exposes the host-only
// journal. No outbound requests are made.
import http from "node:http";

const requests = [];
http
  .createServer((req, res) => {
    const url = new URL(req.url, "http://canary");
    if (req.method === "GET" && url.pathname === "/health") {
      res.writeHead(204, { Connection: "close" });
      res.end();
      return;
    }
    if (req.method === "GET" && url.pathname === "/requests") {
      const prefix = url.searchParams.get("prefix");
      // A poll can land exactly when Node expires an idle keep-alive socket.
      // Do not put the journal connection back in the harness client's pool.
      res.setHeader("Connection", "close");
      res.setHeader("Content-Type", "application/json");
      res.end(
        JSON.stringify(
          requests.filter((row) => !prefix || row.path.includes(prefix)),
        ),
      );
      return;
    }
    requests.push({
      method: req.method,
      host: req.headers.host,
      path: req.url,
    });
    if (url.pathname.startsWith("/redirect/")) {
      res.writeHead(302, {
        Location: `http://private.example/redirect-target${url.pathname}`,
      });
    } else {
      res.writeHead(200);
    }
    res.end();
  })
  .listen(80, "0.0.0.0", () => console.info("Link canary listening on port 80"));
