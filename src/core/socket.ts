import net from "node:net";
import { RPC_CODES, RpcError } from "@/lib/rpc";

/**
 * Клиент Unix-сокета боевого демона (JSON-RPC 2.0, по одному объекту на строку).
 * Используется, когда панель переключена в режим «демон».
 */
export interface SocketRequest {
  jsonrpc: "2.0";
  id: number | string;
  method: string;
  params?: Record<string, unknown>;
}

export async function socketAvailable(path: string, timeoutMs = 1500): Promise<boolean> {
  return new Promise((resolve) => {
    const socket = net.createConnection({ path });
    const timer = setTimeout(() => {
      socket.destroy();
      resolve(false);
    }, timeoutMs);
    socket.once("connect", () => {
      clearTimeout(timer);
      socket.destroy();
      resolve(true);
    });
    socket.once("error", () => {
      clearTimeout(timer);
      resolve(false);
    });
  });
}

export async function socketCall(
  path: string,
  request: SocketRequest,
  timeoutMs = 5000,
): Promise<unknown> {
  if (!path.startsWith("/")) {
    throw new RpcError(RPC_CODES.UNAVAILABLE, "ASSISTANTD_SOCKET должен быть абсолютным путём");
  }
  return new Promise((resolve, reject) => {
    const socket = net.createConnection({ path });
    let buffer = "";
    const timer = setTimeout(() => {
      socket.destroy();
      reject(new RpcError(RPC_CODES.UNAVAILABLE, `демон не ответил за ${timeoutMs} мс`));
    }, timeoutMs);

    socket.once("error", (err) => {
      clearTimeout(timer);
      reject(new RpcError(RPC_CODES.UNAVAILABLE, `сокет ${path}: ${err.message}`));
    });

    socket.on("data", (chunk) => {
      buffer += chunk.toString("utf8");
      const line = buffer.split("\n")[0];
      if (!buffer.includes("\n")) return;
      clearTimeout(timer);
      socket.destroy();
      try {
        const parsed = JSON.parse(line) as { result?: unknown; error?: { code: number; message: string } };
        if (parsed.error) {
          // daemon_reply: ошибка пришла от Python-демона (адаптер daemon.ts отличит её от транспортной)
          reject(new RpcError(parsed.error.code ?? RPC_CODES.INTERNAL_ERROR, parsed.error.message, { daemon_reply: true }));
          return;
        }
        resolve(parsed.result ?? null);
      } catch (err) {
        reject(new RpcError(RPC_CODES.INTERNAL_ERROR, `некорректный ответ демона: ${(err as Error).message}`));
      }
    });

    socket.write(`${JSON.stringify(request)}\n`);
  });
}
