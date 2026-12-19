import { createServer } from "node:http";
import next from "next";

function parseArgs(argv) {
  let hostname = process.env.HOSTNAME || "127.0.0.1";
  let port = Number(process.env.PORT || 3000);
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if ((arg === "-H" || arg === "--hostname") && argv[i + 1]) {
      hostname = argv[i + 1];
      i += 1;
    } else if (arg.startsWith("--hostname=")) {
      hostname = arg.slice("--hostname=".length);
    } else if ((arg === "-p" || arg === "--port") && argv[i + 1]) {
      port = Number(argv[i + 1]);
      i += 1;
    } else if (arg.startsWith("--port=")) {
      port = Number(arg.slice("--port=".length));
    }
  }
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error(`Некорректный порт: ${port}`);
  }
  return { hostname, port };
}

const { hostname, port } = parseArgs(process.argv.slice(2));
const dev = process.env.NODE_ENV !== "production";
const app = next({ dev, hostname, port });
const handle = app.getRequestHandler();

await app.prepare();

const server = createServer((req, res) => {
  // Реальный peer IP: всегда перезаписываем внутренний заголовок, чтобы
  // клиент не мог подделать CIDR-allowlist через X-Forwarded-For.
  delete req.headers["x-assistantd-peer-ip"];
  req.headers["x-assistantd-peer-ip"] = req.socket.remoteAddress || "unknown";
  void handle(req, res);
});

const upgrade = typeof app.getUpgradeHandler === "function" ? app.getUpgradeHandler() : null;
if (upgrade) server.on("upgrade", upgrade);

server.listen(port, hostname, () => {
  console.log(`> assistantd panel listening on http://${hostname}:${port} (${dev ? "dev" : "production"})`);
});

function shutdown() {
  server.close(() => {
    void app.close().finally(() => process.exit(0));
  });
}
process.on("SIGTERM", shutdown);
process.on("SIGINT", shutdown);
