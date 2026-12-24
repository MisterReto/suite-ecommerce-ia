"use client";

import { useEffect, useRef, useState } from "react";
import { CheckCircle2, ExternalLink, Loader2 } from "lucide-react";

export type Publication = { job_id?: string; error?: string };
export type WooJob = { id: string; status: string; message: string; product_url?: string; uncertain?: boolean };
export type StockApproval = { stock_confirmed: boolean; local_stock?: number };
export type WooReview = {
  token: string;
  name: string;
  sku: string;
  price: string;
  stock: number | null;
  current_stock: {
    manage_stock: boolean | "parent" | null;
    stock_quantity: number | null;
    stock_status: string | null;
    backorders: string | null;
  } | null;
  local_stock: number | null;
  review_stock: boolean;
  store: string;
  status: "new" | "draft" | "publish";
  parent_sku: string;
  parent_status?: "draft" | "publish";
};

const labels = { new: "Nuevo", draft: "Borrador", publish: "Publicado" };
const actions = { new: "Crear y publicar", draft: "Actualizar y publicar", publish: "Actualizar publicación" };

export function PublicationReview({ review, cancel, confirm, retry }: {
  review: WooReview; cancel: () => void; confirm: (approval: StockApproval) => void; retry: boolean;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [count, setCount] = useState("");
  const [checked, setChecked] = useState(false);
  const current = review.current_stock;
  const existing = review.status !== "new";
  const needsCount = review.local_stock === null;
  const validCount = /^\d{1,7}$/.test(count) && Number(count) <= 1_000_000;
  const available = typeof review.review_stock === "boolean" && (!existing || !!current);
  const canConfirm = available && (!needsCount || validCount) && (!review.review_stock || checked);
  const management = current?.manage_stock === "parent" ? "Gestionado por la familia" :
    current?.manage_stock === false ? "Sin gestión de cantidad" : "";
  const currentLabel = current?.stock_quantity == null ? management || "Sin cantidad verificable" :
    [String(current.stock_quantity), management].filter(Boolean).join(" · ");
  useEffect(() => { dialog.current?.showModal(); }, []);
  return (
    <dialog className="woo-review" ref={dialog} onCancel={cancel} aria-labelledby="woo-review-title">
      <h2 id="woo-review-title">{actions[review.status]} en WooCommerce</h2>
      <strong>{review.name}</strong>
      <dl>
        <dt>SKU</dt><dd>{review.sku}</dd>
        <dt>Precio</dt><dd>${review.price} MXN</dd>
        <dt>Stock actual en WooCommerce</dt><dd>{existing ? currentLabel : "SKU nuevo"}</dd>
        <dt>Stock propuesto en WooCommerce</dt>
        <dd>{existing ? (review.stock == null ? "Sin cambios" : review.stock + " · Sin cambios") : review.stock}</dd>
        {!needsCount && <><dt>{retry ? "Stock local guardado" : "Stock local inicial"}</dt><dd>{review.local_stock}</dd></>}
        <dt>Tienda</dt><dd>{review.store}</dd>
        <dt>Estado actual</dt><dd>{labels[review.status]}</dd>
      </dl>
      {review.parent_sku && <p>Familia {review.parent_sku} · {labels[review.parent_status || "new"]}.
        {review.parent_status === "publish" ? " La variante podrá verse de inmediato." : " También se publicará la familia."}</p>}
      <p>{retry ? "Ya se guardó en Drive." : "Primero se guardará en Drive."}{" "}
        {existing && "Se actualizarán los datos y las imágenes. Se conserva el inventario de la tienda."}</p>
      {!available && <p role="alert">No se pudo verificar el inventario. Vuelve a consultar el SKU.</p>}
      {available && review.review_stock && <section className="woo-stock-review">
        {needsCount ? <>
          <p>WooCommerce no indica una cantidad utilizable para este SKU. Verifica las unidades en tu inventario.</p>
          <label>Existencias locales verificadas
            <input type="number" inputMode="numeric" min={0} max={1000000} step={1} value={count}
              onChange={event => { setCount(event.target.value); setChecked(false); }} />
          </label>
        </> : <p>Revisa las existencias locales antes de reintentar. La publicación conserva ambos inventarios.</p>}
        <label><input type="checkbox" checked={checked} disabled={needsCount && !validCount}
          onChange={event => setChecked(event.target.checked)} />
          {needsCount ? "Confirmo la cantidad solo para el inventario local." :
            "Revisé las existencias y confirmo que deben conservarse por separado."}
        </label>
      </section>}
      <div>
        <button className="button secondary" onClick={cancel}>Cancelar</button>
        <button className="button woo-button" disabled={!canConfirm}
          onClick={() => confirm({ stock_confirmed: checked, ...(needsCount ? { local_stock: Number(count) } : {}) })}>
          {actions[review.status]}
        </button>
      </div>
    </dialog>
  );
}

// Poll only the active capture's job. A lost status response is never a reason
// to submit another write, and a restored draft can resume the same poll.
export function usePublication(jobId: string | undefined, read: (id: string) => Promise<WooJob>) {
  const [job, setJob] = useState<WooJob>();
  const [warning, setWarning] = useState("");
  useEffect(() => {
    setWarning("");
    if (!jobId) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    async function poll(id: string) {
      try {
        const result = await read(id);
        if (stopped) return;
        setWarning("");
        setJob(result);
        if (["completed", "failed", "cancelled"].includes(result.status)) return;
        timer = setTimeout(() => poll(id), 2500);
      } catch {
        if (stopped) return;
        setWarning("Sin conexión. Volviendo a consultar la publicación…");
        timer = setTimeout(() => poll(id), 8000);
      }
    }
    poll(jobId);
    return () => { stopped = true; clearTimeout(timer); };
  }, [jobId, read]);
  const current = job?.id === jobId ? job : undefined;
  const failed = current && ["cancelled", "failed"].includes(current.status);
  return {
    publishing: !!jobId && !failed && current?.status !== "completed",
    link: current?.status === "completed" ? current.product_url : undefined,
    failure: failed ? current.message : current?.status === "completed" && !current.product_url
      ? "Falta verificar el enlace de la publicación." : "",
    warning,
  };
}

export function PublicationStatus({ link, progress, error }: { link?: string; progress: string; error?: string }) {
  if (link) return <a className="button woo-link" href={link} target="_blank" rel="noopener noreferrer">
    <CheckCircle2 size={17} /> Producto publicado · Ver producto <ExternalLink size={15} />
  </a>;
  if (progress) return <span className="button woo-button" role="status"><Loader2 size={17} className="spin" /> {progress}</span>;
  return error ? <span role="alert" className="woo-error">{error}</span> : null;
}
