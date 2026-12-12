"use client";

import { useEffect, useState } from "react";

class UploadBusy extends Error {
  constructor(readonly retryAt: number) {
    super("Hay otra foto en curso.");
  }
}

// Solo la respuesta de admisión garantiza que la API no empezó a procesar la foto.
export function checkUploadBusy(path: string, response: Response, code: unknown) {
  if (path !== "/api/uploads" || response.status !== 429 || code !== "upload_busy") return;
  const header = response.headers.get("Retry-After")?.trim() ?? "";
  const now = Date.now();
  const deadline = /^\d+$/.test(header) ? now + Number(header) * 1000 : Date.parse(header);
  throw new UploadBusy(Number.isFinite(deadline) ? deadline : now + 1000);
}

type Pending = { file: File; scope: string; retryAt: number };

export function usePhotoRetry(
  scope: string,
  label: string,
  disabled: boolean,
  attempt: (action: () => Promise<void>) => Promise<void>,
  upload: (file: File) => Promise<void>,
) {
  const [pending, setPending] = useState<Pending>();
  const [waiting, setWaiting] = useState(false);
  useEffect(() => {
    if (!pending) return;
    if (pending.scope !== scope) {
      setPending(undefined);
      return;
    }
    const timer = window.setTimeout(() => setWaiting(false), Math.max(0, pending.retryAt - Date.now()));
    return () => window.clearTimeout(timer);
  }, [pending, scope]);

  const clear = () => setPending(undefined);
  const select = (file: File) => attempt(async () => {
    clear();
    try {
      await upload(file);
    } catch (error) {
      if (!(error instanceof UploadBusy)) throw error;
      setWaiting(true);
      setPending({ file, scope, retryAt: error.retryAt });
    }
  });

  const retry = pending && pending.scope === scope && (
    <div className="photo-retry">
      <span role="status">{label} · Hay otra carga en curso. Conservamos tu foto en esta pantalla.</span>
      <button type="button" className="button primary" disabled={disabled || waiting}
        onClick={() => {
          if (Date.now() >= pending.retryAt) select(pending.file);
        }}>
        {waiting ? "Espera para reintentar" : "Reintentar subida"}
      </button>
      <button type="button" className="button secondary" disabled={disabled} onClick={clear}>
        Descartar foto
      </button>
    </div>
  );
  return { select, retry, clear };
}
