// Same two listeners as Relay, with local TLS in place of the host's Caddy terminator.
import { once } from "node:events";
import { readFileSync } from "node:fs";
import { connect } from "node:net";
import { DatabaseSync } from "node:sqlite";
import { createServer } from "node:tls";
import { gateway } from "./gateway/main.ts";
import { openQueue } from "./gateway/queue.ts";

const db = new DatabaseSync("queue.sqlite", { timeout: 3000 });
const queue = openQueue(db, () => Number(readFileSync("clock", "utf8")), 10000);
const { server, peer } = gateway("config", queue);
// Drop the successful reservation at the HTTP boundary, before any bytes reach the runner.
server.prependListener("request", (req, res) => {
  if (req.url !== "/api/builds/v1/reserve" || !req.headers["x-drop-reply"]) return;
  const write = res.writeHead.bind(res);
  res.writeHead = (status, ...args) => {
    if (status === 200) res.destroy();
    return write(status, ...args);
  };
});
async function listen(listener, port = 0) {
  listener.listen(port, "127.0.0.1");
  await once(listener, "listening");
  return listener.address().port;
}
const port = await listen(peer.server);
const tls = createServer({ cert: readFileSync("cert"), key: readFileSync("key") }, client => {
  const upstream = connect(port, "127.0.0.1");
  for (const [a, b] of [[client, upstream], [upstream, client]]) {
    a.on("error", () => b.destroy());
    a.on("close", () => b.destroy());
    a.pipe(b);
  }
});
console.log(JSON.stringify({ tls: await listen(tls, Number(process.argv[2])), http: await listen(server) }));
process.stdin.resume();
process.stdin.on("end", () => process.exit());
