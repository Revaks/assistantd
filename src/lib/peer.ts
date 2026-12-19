import { ipInCidr, normalizeClientIp } from "@/core/policy";

/**
 * Внутренний заголовок, который выставляет только наш server.mjs по реальному
 * TCP peer (req.socket.remoteAddress). Входящее значение всегда удаляется
 * сервером, поэтому клиент не может подделать адрес через X-Forwarded-For.
 */
export const PEER_IP_HEADER = "x-assistantd-peer-ip";

export function requestPeerIp(request: Request): string {
  return normalizeClientIp(request.headers.get(PEER_IP_HEADER));
}

export function isLoopbackIp(value: string | null | undefined): boolean {
  const ip = normalizeClientIp(value);
  return ipInCidr(ip, "127.0.0.0/8") || ipInCidr(ip, "::1/128");
}

/** Панель по умолчанию доступна только с loopback; удалённо — только при явном opt-in. */
export function isPanelPeerAllowed(rawPeerIp: string | null | undefined): boolean {
  if (process.env.ASSISTANTD_ALLOW_REMOTE_PANEL === "1") return true;
  return isLoopbackIp(rawPeerIp);
}
