import { getEngine } from "@/core/engine";
import { ensureSession } from "@/lib/session";
import { isPanelPeerAllowed, requestPeerIp } from "@/lib/peer";
import type { EngineEvent } from "@/core/bus";

export const dynamic = "force-dynamic";

/**
 * Поток событий ядра (SSE). Замена фоновому poll'ю из прежней панели:
 * обновления приходят сами, а клики пользователя не конкурируют с опросом
 * (фикс P0-6 во второй части — очередь действий на клиенте).
 */
export async function GET(request: Request): Promise<Response> {
  if (!isPanelPeerAllowed(requestPeerIp(request))) {
    return Response.json({ error: "панель доступна только с loopback" }, { status: 403 });
  }
  await ensureSession();
  const engine = await getEngine();
  const url = new URL(request.url);
  const since = Number(url.searchParams.get("since") ?? "0") || 0;
  const encoder = new TextEncoder();

  let closed = false;
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      const write = (event: EngineEvent | { kind: string; ts: string; payload: unknown }) => {
        if (closed) return;
        try {
          controller.enqueue(encoder.encode(`event: ${event.kind}\ndata: ${JSON.stringify(event)}\n\n`));
        } catch {
          closed = true;
        }
      };

      write({ kind: "tick", ts: new Date().toISOString(), payload: { hello: engine.workerId } });
      for (const n of engine.bus.takeNotificationsAfter(since)) {
        write({ kind: "notification", ts: n.ts, payload: n });
      }

      const unsubscribe = engine.bus.subscribe(write);
      const keepalive = setInterval(() => {
        if (closed) return;
        try {
          controller.enqueue(encoder.encode(": ping\n\n"));
        } catch {
          closed = true;
        }
      }, 15_000);
      keepalive.unref?.();

      const cleanup = () => {
        if (closed) return;
        closed = true;
        clearInterval(keepalive);
        unsubscribe();
        try {
          controller.close();
        } catch {
          /* уже закрыт */
        }
      };

      request.signal.addEventListener("abort", cleanup);
      (stream as ReadableStream<Uint8Array> & { __cleanup?: () => void }).__cleanup = cleanup;
    },
    cancel() {
      (stream as ReadableStream<Uint8Array> & { __cleanup?: () => void }).__cleanup?.();
    },
  });

  return new Response(stream, {
    headers: {
      "content-type": "text/event-stream; charset=utf-8",
      "cache-control": "no-cache, no-transform",
      connection: "keep-alive",
      "x-accel-buffering": "no",
    },
  });
}
