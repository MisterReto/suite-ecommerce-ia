"use client";

import { useEffect, useRef, useState } from "react";

type Api = <T>(path: string, method?: string, body?: unknown) => Promise<T>;
const fieldLabels: Record<string,string> = {regular_price:"Precio normal",description:"Descripción larga",short_description:"Descripción corta",categories:"Categorías"};
type Row = { field_warning?: string; field_changes?: Record<string,{current:string;target:string}>; fields_updated?: string[]; key?: string; sku: string; category: string; outcome?: string; remote_status?: string; remote?: number; detail?: string; kind?: string; current_images?: string[]; app_images?: string[]; image_state?: string; published?: boolean };
type Job = { id: string; store?: string; status: string; progress: number; mode: "preview" | "apply"; message: string;
  draft_sku?: string | null; sync_fields?: boolean; field_products?: number; sync_images?: boolean; image_counts?: Record<string, number>; counts: Record<string, number>; rows?: Row[]; more?: boolean };
const base = "/api/woocommerce/reconciliation";
const labels: Record<string,string> = { product_data:"Actualizar datos del producto", fields_updated:"Datos actualizados", fields_failed:"Falló la actualización de datos", image_product:"Actualizar galería", image_variation:"Actualizar imagen de variante", identical:"Imágenes idénticas", image_skipped:"Imágenes omitidas", image_failed:"Falló la actualización de imágenes", images_updated:"Imágenes actualizadas", match:"Mantener sin cambios", missing:"Crear y publicar",
  publish:"Publicar productos en borrador", created:"Creados y publicados", published_remote:"Publicados en WooCommerce", drafted:"Movidos a borrador", skipped:"Omitidos", remove:"Pasar productos a borrador", publish_local:"Marcar publicado en la app",
  unpublish_local:"Quitar estado publicado en la app", conflict:"Coincidencia ambigua o SKU duplicado",
  independent:"Solo en WooCommerce", unverified:"Sin evidencia de creación por la app",
  orphan:"Revisar variante o padre", retired:"Baja ya aplicada", family_review:"Revisar familia con variantes",
  review:"Revisión manual", changed:"Aplicado", stale:"Cambió desde la vista previa", uncertain:"Verificar resultado en WooCommerce",
  queued:"En cola", processing:"En proceso", cancelling:"Deteniendo", cancelled:"Cancelado", failed:"Fallido", completed:"Terminado" };
const eligible = (category: string) => ["remove","missing","publish","image_product","image_variation","product_data"].includes(category);
const active = (job?: Job) => !!job && ["queued","processing","cancelling"].includes(job.status);

export default function WooCommerceReconciliation({api,online,initialSku="",draftOnly=false}:{api: Api; online: boolean; initialSku?: string; draftOnly?: boolean}) {
  const [job,setJob] = useState<Job>();
  const [syncFields,setSyncFields] = useState(true);
  const [syncImages,setSyncImages] = useState(true);
  const [draftSku,setDraftSku] = useState(initialSku);
  const [expanded,setExpanded] = useState("");
  const [page,setPage] = useState(0);
  const [last,setLast] = useState<string | null>(null);
  const [keys,setKeys] = useState<string[]>([]);
  const [all,setAll] = useState(false);
  const [publications,setPublications] = useState(false);
  const [confirm,setConfirm] = useState(false);
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const client = useRef(api);
  client.current = api;
  useEffect(() => {
    let live = true;
    if (online) client.current<{job: Job | null; last_sync:string | null}>(base).then(result => {
      if (live) { setJob(!draftOnly || (initialSku && result.job?.draft_sku === initialSku) ? result.job || undefined : undefined); setLast(result.last_sync); }
    }).catch(e => { if (live) setError(e.message); });
    return () => { live=false; };
  },[online,draftOnly,initialSku]);
  const id = job?.id, status = job?.status;
  useEffect(() => {
    if (!id || !online) return;
    let live=true;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        const result = await client.current<Job>(base+"/"+id+"?page="+page);
        if (live) {
          setJob(result); setError("");
          if (result.mode==="apply" && result.status==="completed") {
            const info = await client.current<{last_sync:string | null}>(base);
            if (live) setLast(info.last_sync);
          }
          if (active(result)) timer=setTimeout(refresh,5000);
        }
      } catch(e) {
        if (live) { setError((e as Error).message); if (["queued","processing","cancelling"].includes(status || "")) timer=setTimeout(refresh,10000); }
      }
    }
    void refresh();
    return () => { live=false; clearTimeout(timer); };
  },[id,page,online,status]);
  useEffect(() => {
    if (confirm) dialog.current?.showModal();
    else dialog.current?.close();
  },[confirm]);
  async function submit(path:string,body?:unknown) {
    if (busy) return;
    setBusy(true); setError(""); setConfirm(false);
    try {
      const result=await api<Job>(path,"POST",body);
      setJob(result); setExpanded(""); setPage(0); setKeys([]); setAll(false); setPublications(false);
    } catch(e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }
  function reviewDraft(sku: string) {
    return submit(base+"/draft-images",{sku});
  }
  const canReview = job?.mode==="preview" && job.status==="completed" && !!job.rows;
  const total = Object.values(job?.counts || {}).reduce((n,v)=>n+v,0);
  const available = Object.entries(job?.counts || {}).reduce((n,[k,v])=>n+(eligible(k)?v:0),0);
  const counts = job?.counts || {};
  const statuses = counts.publish || 0;
  const warnings = ["conflict","unverified","orphan","family_review","review"].reduce((n,k)=>n+(counts[k] || 0),0);
  return <section className="p-card" aria-label={draftOnly ? "Galería de un borrador" : "Sincronización del catálogo"}>
    {!draftOnly && <><h2>Sincronizar o publicar catálogo</h2>
    <label><input type="checkbox" checked={syncFields} onChange={e=>setSyncFields(e.target.checked)} disabled={busy || active(job)}/> Sincronizar precio normal, descripciones y categorías</label>
    <label><input type="checkbox" checked={syncImages} onChange={e=>setSyncImages(e.target.checked)} disabled={busy || active(job)}/> Sincronizar imágenes de productos existentes en la próxima vista previa</label>
    <button className="button" disabled={!online || busy || active(job)} onClick={()=>void submit(base+"?sync_fields="+syncFields+"&sync_images="+syncImages)}>Sincronizar catálogo con WooCommerce</button>
    <p className="p-muted">Dirección: app → WooCommerce. Revisa qué se creará, publicará o pasará a borrador en la tienda. Para crear una familia selecciona el padre y todas sus variantes.</p></>}
    <h2>Actualizar solo imágenes de un borrador</h2>
    <p className="p-muted">El producto debe existir como borrador en WooCommerce. Esta acción no cambia su estado, precio ni descripción.</p>
    <div className="p-toolbar">
      <label>SKU exacto del borrador <input value={draftSku} maxLength={80} onChange={e=>setDraftSku(e.target.value)} disabled={busy || active(job)} /></label>
      <button className="button secondary" disabled={!online || busy || active(job) || !/^[A-Za-z0-9_-]+$/.test(draftSku.trim())}
        onClick={()=>void reviewDraft(draftSku.trim())}>Revisar imágenes del borrador</button>
    </div>
    <p>Última sincronización aplicada: {last ? new Date(last).toLocaleString("es-MX") : "Sin registro"}</p>
    {error && <p role="alert" className="p-alert danger">{error}</p>}
    {job && <>
      <h3 aria-live="polite">{job.mode==="preview" ? "Vista previa" : "Resultado de sincronización"} · {labels[job.status] || job.status}</h3>
      {active(job) && <><progress max={100} value={job.progress} aria-label="Avance de la sincronización"/>
        <button className="button secondary" disabled={busy || job.status==="cancelling"} onClick={()=>void submit(base+"/"+job.id+"/cancel")}>Cancelar sincronización</button></>}
      {(active(job) || job.status==="failed") && <p role="status">{job.message}</p>}
      {job.draft_sku && <p>Galería del borrador <strong>{job.draft_sku}</strong>
        {job.mode === "apply" && job.status === "completed" && !!counts.images_updated && " · Imágenes actualizadas sin publicar"}</p>}
      {job.mode==="preview" && job.status==="completed" && !job.draft_sku && <>
        <p>Registros analizados: {total}. Coincidencias activas: {(counts.match || 0)+statuses+(counts.image_product || 0)+(counts.image_variation || 0)+(counts.identical || 0)+(counts.image_skipped || 0)+(counts.product_data || 0)}.</p>
        <ul><li>Crear y publicar: {counts.missing || 0}</li><li>Pasar productos a borrador: {counts.remove || 0}</li>
          <li>Publicar productos en borrador: {statuses}</li><li>Revisar conflictos: {warnings}</li>
          {job.sync_fields && <li>Fichas con datos por actualizar: {job.field_products || 0}</li>}
          {job.sync_images && <><li>Productos con imágenes por actualizar: {job.image_counts?.product_update || 0}</li>
          <li>Variantes con imagen por actualizar: {job.image_counts?.variation_update || 0}</li>
          <li>Imágenes idénticas: {job.image_counts?.identical || 0}</li><li>Imágenes omitidas: {job.image_counts?.image_skipped || 0}</li></>}
          <li>Mantener sin cambios: {(counts.match || 0)+(counts.identical || 0)+(counts.retired || 0)}</li></ul></>}
      {job.mode==="apply" && <><p>Resultados registrados: {total}</p>
        <ul>{Object.entries(counts).map(([k,v])=><li key={k}>{labels[k] || k}: {v}</li>)}</ul></>}
      {job.rows?.map((row,i)=><div key={row.key || i}><p>
        {canReview && eligible(row.category) && row.key && <input type="checkbox" aria-label={"Seleccionar "+row.sku}
          disabled={all || busy} checked={all || keys.includes(row.key)} onChange={e=>setKeys(old=>e.target.checked?[...old,row.key!]:old.filter(x=>x!==row.key))}/>}
        {" "}<strong>{row.sku || "Sin SKU"}</strong> · {labels[row.category]}{row.kind && " · "+row.kind}{row.remote && " · WooCommerce #"+row.remote}{row.field_warning && " · "+row.field_warning}{row.detail && " · "+row.detail}{row.image_state==="update" && canReview && " · Cambiar imágenes"}{row.published && " · Publicado en WooCommerce"}{row.outcome && " · "+labels[row.outcome]}</p>
        {canReview && Object.keys(row.field_changes || {}).length>0 && <details><summary>Revisar datos de {row.sku}</summary>
          {Object.entries(row.field_changes || {}).map(([field,v])=><div key={field}><strong>{fieldLabels[field]}</strong>
            <p>WooCommerce: {v.current || "Vacío"}</p><p>App: {v.target}</p></div>)}</details>}
        {!!row.fields_updated?.length && <p>Confirmado en WooCommerce: {row.fields_updated.map(f=>fieldLabels[f]).join(", ")}</p>}
        {canReview && !!row.app_images?.length && <button className="button secondary" aria-expanded={expanded===row.key}
          onClick={()=>setExpanded(expanded===row.key ? "" : row.key || "")}>Comparar imágenes de {row.sku}</button>}
        {expanded && expanded===row.key && <div style={{display:"grid",gridTemplateColumns:"1fr 1fr",gap:"0.5rem"}}>
          <div><strong>WooCommerce actual</strong>{!row.current_images?.length && <p>Sin imágenes</p>}{row.current_images?.map((src,n)=><img key={n} loading="lazy" referrerPolicy="no-referrer" src={src} alt={n ? "Galería "+(n+1) : "Principal actual"} style={{width:"100%",height:"auto"}}/>)}</div>
          <div><strong>Imágenes de la app</strong>{row.app_images?.map((name,n)=><img key={n} loading="lazy" src={base+"/"+job.id+"/image?page="+page+"&key="+row.key+"&position="+n} alt={name} style={{width:"100%",height:"auto"}}/>)}</div>
        </div>}
        {job.mode==="apply" && ["fields_failed","image_failed","failed","uncertain","skipped","stale"].includes(row.outcome || "") && <button className="button secondary" disabled={busy} onClick={()=>void (job.draft_sku ? reviewDraft(job.draft_sku) : submit(base+"?sync_fields="+syncFields+"&sync_images="+syncImages+"&retry_sku="+encodeURIComponent(row.sku)))}>Revisar y reintentar {row.sku}</button>}
        </div>)}
      {(page>0 || job.more) && <div className="p-toolbar">
        <button disabled={page===0} onClick={()=>setPage(page-1)}>Anterior</button><span>Página {page+1}</span>
        <button disabled={!job.more} onClick={()=>setPage(page+1)}>Siguiente</button></div>}
      {canReview && available>0 && <>
        {!job.draft_sku && <>
          {(counts.missing || counts.publish) ? <button className="button" disabled={busy} onClick={()=>{setPublications(true);setConfirm(true);}}>Publicar todos los posibles ({(counts.missing || 0)+(counts.publish || 0)})</button> : null}
          <label><input type="checkbox" checked={all} onChange={e=>setAll(e.target.checked)}/> Seleccionar todos los cambios elegibles ({available})</label>
        </>}
        <button className="button secondary" disabled={busy || (!all && !keys.length)} onClick={()=>{setPublications(false);setConfirm(true);}}>Revisar selección</button></>}
    </>}
    <dialog ref={dialog} onCancel={()=>setConfirm(false)}>
      <h3>{job?.draft_sku ? "Confirmar galería del borrador" : "Confirmar cambios de catálogo"}</h3><p>Tienda: {job?.store}</p>
      {job?.sync_fields && <p>Se actualizarán los precios normales, descripciones y categorías mostrados para los SKU seleccionados.</p>}
      {job?.sync_images && <p>Las imágenes seleccionadas se enviarán de Drive a WooCommerce. Se conservarán los adjuntos anteriores en WordPress.</p>}
      {job?.draft_sku ? <p>Reemplazar la galería de {job.draft_sku} y conservar el producto en borrador.</p> :
        publications ? <p>Crear o publicar los {(counts.missing || 0)+(counts.publish || 0)} productos elegibles. Se omitirán las bajas y los conflictos.</p> :
          <p>Aplicar {all ? available : keys.length} cambios seleccionados. Cada baja seleccionada moverá ese producto a borrador en WooCommerce. Las creaciones y publicaciones seleccionadas se harán en WooCommerce. El catálogo local se conserva.</p>}
      <div className="p-toolbar"><button autoFocus onClick={()=>setConfirm(false)}>Volver</button>
        <button className="button" disabled={busy} onClick={()=>job && void submit(base+"/"+job.id+"/apply",{confirm:true,publications,all:!publications && all,keys:all || publications?[]:keys})}>Confirmar y aplicar</button></div>
    </dialog>
  </section>;
}
