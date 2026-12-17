import { useEffect, useRef, useState, useCallback } from "react";

export function useWebSocket(url: string, maxMessages = 200) {
  const [messages, setMessages] = useState<string[]>([]);
  const [connected, setConnected] = useState(false);
  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimer = useRef<ReturnType<typeof setTimeout>>(undefined);

  const connect = useCallback(() => {
    if (wsRef.current?.readyState === WebSocket.OPEN) return;

    const ws = new WebSocket(url);
    wsRef.current = ws;

    ws.onopen = () => setConnected(true);

    ws.onmessage = (event) => {
      setMessages((prev) => {
        const next = [...prev, event.data];
        return next.length > maxMessages ? next.slice(-maxMessages) : next;
      });
    };

    ws.onclose = (event) => {
      setConnected(false);
      // Do not spin-reconnect on auth failure (1008 Policy Violation)
      if (event.code !== 1008) {
        reconnectTimer.current = setTimeout(connect, 3000);
      }
    };

    ws.onerror = () => ws.close();
  }, [url, maxMessages]);

  useEffect(() => {
    connect();
    return () => {
      clearTimeout(reconnectTimer.current);
      wsRef.current?.close();
    };
  }, [connect]);

  return { messages, connected };
}
