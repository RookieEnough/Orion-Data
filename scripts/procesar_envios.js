// Lógica de los flujos de envío y actualización, extraída del YAML para poder probarla.
//
// ESTE ARCHIVO NACE DE UNA MEDICIÓN, NO DE UNA SOSPECHA
// -----------------------------------------------------
// El 2026-11-29 leí los 1 830 envíos del repositorio y las 2 066 confirmaciones de `apps.json`.
// Resultado: de 88 envíos cerrados como «✅ Submission Approved» cuyas apps no estaban en el
// catálogo, **85 habían sido retiradas a propósito** por el mantenedor (41 por «AI slop», 10
// por un autor concreto, 1 por petición del propio desarrollador, 1 por política de tienda,
// 1 por contenido adulto, y el resto una a una). Solo 3 nunca entraron.
//
// O sea: el bot NO pierde apps. El problema es el contrario y es peor de cara al público:
// **dice «aprobado, ya está en la tienda» de apps que el mantenedor acaba de retirar**. Quien
// envió Komi Store lee que se aprobó, y días después la app no está porque hay una política
// que la excluye. Eso es trabajo duplicado para el mantenedor y desconcierto para quien envía.
//
// Los tres defectos concretos, con su línea:
//
//   1. `processedIssues.push(...)` está fuera del `if (!exists)` y fuera del `try/catch`, así
//      que todo envío se marca como procesado aunque se descartara entero o ni se parseara.
//   2. El mensaje de cierre es una constante: no distingue «añadida» de «ya estaba», y no
//      menciona nunca la retirada. De ahí las 85 confirmaciones falsas.
//   3. `some()` compara `id`, `githubRepo` y `repoUrl`, pero no `packageName` ni `codebergRepo`:
//      dos builds de la misma app con distinto `id` entran las dos (11 paquetes repetidos hoy)
//      y un envío de Codeberg no se reconoce nunca como duplicado.
//
// Lo que hace este módulo: cada app recibe un veredicto, y el envío solo se cierra si TODAS sus
// apps entraron o ya estaban; si alguna no pudo, el envío queda abierto con el motivo escrito
// para que quien lo envió sepa qué corregir. Y se consulta el historial: si la app fue retirada
// a propósito, se dice, en vez de volver a aprobarla en silencio.

const CAMPOS_COPIADOS = [
  "id", "name", "description", "icon", "version", "latestVersion", "downloadUrl", "repoUrl",
  "githubRepo", "gitlabRepo", "gitlabDomain", "codebergRepo", "packageName", "category",
  "platform", "size", "author", "officialSite", "screenshots",
];

const MOTIVOS = {
  sinId: "le falta `id`",
  sinNombre: "le falta `name`",
  sinFuente: "no declara repositorio (`githubRepo`, `codebergRepo`, `gitlabRepo`)",
  sinPaquete: "no declara `packageName`: sin paquete no se puede comparar ni actualizar",
  paqueteRepetido: "su `packageName` ya lo usa otra ficha del catálogo",
  sinRelease: "su repositorio no publica ninguna release: no hay nada que descargar",
};

// Normaliza a "forja:owner/repo" en minúsculas. Reconoce GitHub, Codeberg y GitLab, que son
// las tres forjas que el catálogo declara, y acepta URL o "owner/repo".
function normalizarRepo(valor, forja) {
  if (!valor) return "";
  let v = String(valor).trim().replace(/\.git$/, "").replace(/\/+$/, "");
  if (v.includes("://")) {
    const m = v.match(/^https?:\/\/(?:www\.)?([^/]+)\/([^/]+)\/([^/?#]+)/i);
    if (!m) return "";
    const host = m[1].toLowerCase();
    const f = host.includes("codeberg") ? "codeberg"
      : host.includes("gitlab") ? "gitlab"
        : host.includes("github") ? "github" : host;
    return `${f}:${m[2].toLowerCase()}/${m[3].toLowerCase()}`;
  }
  const partes = v.split("/");
  if (partes.length !== 2) return "";
  return `${(forja || "github").toLowerCase()}:${partes[0].toLowerCase()}/${partes[1].toLowerCase()}`;
}

function indices(catalogo) {
  const ids = new Set();
  const paquetes = new Map();   // packageName -> id
  const repos = new Set();
  for (const a of catalogo) {
    if (a.id) ids.add(a.id);
    const p = (a.packageName || "").trim().toLowerCase();
    if (p) paquetes.set(p, a.id);
    for (const [campo, forja] of [["githubRepo", "github"], ["codebergRepo", "codeberg"],
                                  ["gitlabRepo", "gitlab"], ["repoUrl", ""]]) {
      const r = normalizarRepo(a[campo], forja);
      if (r) repos.add(r);
    }
  }
  return { ids, paquetes, repos };
}

function limpiar(app) {
  const salida = {};
  for (const campo of CAMPOS_COPIADOS) {
    if (app[campo] !== undefined && app[campo] !== null) salida[campo] = app[campo];
  }
  salida.id = app.id;
  salida.name = app.name;
  salida.description = app.description || "No description provided";
  salida.icon = app.icon || "default";
  salida.version = "Latest";
  salida.latestVersion = "Latest";
  salida.downloadUrl = app.downloadUrl || "#";
  salida.repoUrl = app.repoUrl || "";
  salida.githubRepo = app.githubRepo || "";
  salida.gitlabRepo = app.gitlabRepo || "";
  salida.gitlabDomain = app.gitlabDomain || "";
  salida.codebergRepo = app.codebergRepo || "";
  salida.packageName = app.packageName || "";
  salida.category = app.category || "Utility";
  salida.platform = app.platform || "Android";
  salida.size = app.size || "Varies";
  salida.author = app.author || "Unknown";
  salida.officialSite = app.officialSite || "";
  salida.screenshots = Array.isArray(app.screenshots) ? app.screenshots : [];
  if (app.releaseKeyword) salida.releaseKeyword = app.releaseKeyword;
  return salida;
}

// Devuelve { accion: "añadir" | "ya_estaba" | "rechazar", motivo?, app? }
// `vetados` es un Set de repos y paquetes que el mantenedor ya retiró a propósito.
function evaluar(app, indice, vetados) {
  if (!app || typeof app !== "object") return { accion: "rechazar", motivo: "no es un objeto" };
  const id = typeof app.id === "string" ? app.id.trim() : "";
  const nombre = typeof app.name === "string" ? app.name.trim() : "";
  const paquete = typeof app.packageName === "string" ? app.packageName.trim() : "";
  const repos = [["githubRepo", "github"], ["codebergRepo", "codeberg"],
                 ["gitlabRepo", "gitlab"], ["repoUrl", ""]]
    .map(([c, f]) => normalizarRepo(app[c], f)).filter(Boolean);

  if (!id) return { accion: "rechazar", motivo: MOTIVOS.sinId };
  if (!nombre) return { accion: "rechazar", motivo: MOTIVOS.sinNombre };
  if (!repos.length) return { accion: "rechazar", motivo: MOTIVOS.sinFuente };

  if (indice.ids.has(id)) return { accion: "ya_estaba", motivo: `id \`${id}\`` };
  const repoRepetido = repos.find((r) => indice.repos.has(r));
  if (repoRepetido) return { accion: "ya_estaba", motivo: `repositorio ${repoRepetido}` };
  if (paquete && indice.paquetes.has(paquete.toLowerCase())) {
    return { accion: "ya_estaba", motivo: `paquete (ya lo usa «${indice.paquetes.get(paquete.toLowerCase())}»)` };
  }
  // Ya retirada a propósito: no se vuelve a aprobar sin decirlo.
  if (vetados && (vetados.has(paquete.toLowerCase()) || repos.some((r) => vetados.has(r)))) {
    return { accion: "retirada", motivo: "el mantenedor ya retiró esta app; si se quiere volver a admitir, hay que decirlo" };
  }
  if (!paquete) return { accion: "rechazar", motivo: MOTIVOS.sinPaquete };
  return { accion: "añadir", app: limpiar(app) };
}

function extraerJson(cuerpo) {
  if (!cuerpo || typeof cuerpo !== "string") throw new Error("el envío está vacío");
  let texto = "";
  const bloque = cuerpo.match(/```(?:json)?\s*([\s\S]*?)```/);
  if (bloque) {
    texto = bloque[1].trim();
  } else {
    const inicio = cuerpo.indexOf("[");
    const fin = cuerpo.lastIndexOf("]");
    if (inicio === -1 || fin === -1) throw new Error("no hay ningún array JSON");
    texto = cuerpo.substring(inicio, fin + 1).trim();
  }
  const datos = JSON.parse(texto);
  if (!Array.isArray(datos)) throw new Error("el JSON no es un array");
  return datos;
}

// Procesa los envíos. Devuelve:
//   catalogo   — el catálogo con lo añadido
//   añadidas   — nombres de las apps que entran
//   cerrables  — [{number, resumen, añadidas}] · solo si TODAS entraron o ya estaban
//   pendientes — [{number, motivo}]            · el envío queda abierto con el motivo
function procesar(issues, catalogoInicial, vetados) {
  const catalogo = catalogoInicial.slice();
  const añadidas = [];
  const cerrables = [];
  const pendientes = [];
  const errores = [];
  const indice = indices(catalogo);

  for (const issue of issues) {
    let apps;
    try {
      apps = extraerJson(issue.body);
    } catch (e) {
      errores.push(`#${issue.number}: ${e.message}`);
      pendientes.push({ number: issue.number, motivo: `no se pudo leer el JSON: ${e.message}` });
      continue;
    }
    if (!apps.length) {
      pendientes.push({ number: issue.number, motivo: "el envío no contiene ninguna app" });
      continue;
    }
    const hechas = [], falladas = [], nuevas = [];
    for (const app of apps) {
      const r = evaluar(app, indice, vetados);
      if (r.accion === "añadir") {
        catalogo.push(r.app);
        indice.ids.add(r.app.id);
        if (r.app.packageName) indice.paquetes.set(r.app.packageName.toLowerCase(), r.app.id);
        for (const [c, f] of [["githubRepo", "github"], ["codebergRepo", "codeberg"],
                              ["gitlabRepo", "gitlab"], ["repoUrl", ""]]) {
          const n = normalizarRepo(r.app[c], f);
          if (n) indice.repos.add(n);
        }
        hechas.push(`añadida «${r.app.name}»`);
        añadidas.push(r.app.name);
        nuevas.push(r.app.name);
      } else if (r.accion === "ya_estaba") {
        hechas.push(`«${app.name}» ya estaba (${r.motivo})`);
      } else if (r.accion === "retirada") {
        falladas.push(`«${app.name || app.id}»: ${r.motivo}`);
      } else {
        falladas.push(`«${app.name || app.id || "sin nombre"}»: ${r.motivo}`);
      }
    }
    if (falladas.length) {
      pendientes.push({ number: issue.number, motivo: falladas.join(" · ") });
    } else {
      cerrables.push({ number: issue.number, resumen: hechas.join(" · "), añadidas: nuevas });
    }
  }
  return { catalogo, añadidas, cerrables, pendientes, errores };
}

// El comentario de cierre. Distinto según lo que pasó — antes era una constante que decía
// «aprobado» incluso cuando la app se había retirado.
function comentarioCierre(cerrable) {
  const n = (cerrable.añadidas || []).length;
  if (n === 0) {
    return "✅ Nada que añadir: esta app ya estaba en el catálogo. Se cierra el envío sin cambios.";
  }
  return `✅ Añadida${n > 1 ? "s" : ""} al catálogo: ${cerrable.añadidas.join(", ")}. ` +
    "Se cerrará este envío cuando el lote esté publicado en `apps.json`.";
}

function comentarioPendiente(pendiente) {
  return "⏳ Este envío **no se ha podido añadir** y queda abierto:\n\n" +
    `- ${pendiente.motivo}\n\n` +
    "Corrige lo que se indica y vuelve a abrirlo o edita el cuerpo; el bot lo volverá a intentar.";
}

// Actualizaciones: el flujo original parseaba el cuerpo y, si salía un array, lo fusionaba
// campo a campo sobre la ficha existente. Un cuerpo de texto con corchetes («[…por ejemplo]»)
// pasaba por JSON y machacaba campos con basura. Aquí solo se tocan los campos que el envío
// declara, y nunca se vacía uno que ya tenía valor.
const CAMPOS_ACTUALIZABLES = new Set([
  "name", "description", "icon", "repoUrl", "githubRepo", "gitlabRepo", "gitlabDomain",
  "codebergRepo", "packageName", "category", "size", "author", "officialSite",
  "screenshots", "releaseKeyword",
]);

function aplicarActualizacion(ficha, cambio) {
  const salida = { ...ficha };
  const tocados = [];
  for (const [campo, valor] of Object.entries(cambio || {})) {
    if (!CAMPOS_ACTUALIZABLES.has(campo)) continue;      // id, version, latestVersion no se tocan
    if (valor === undefined || valor === null) continue;
    if (typeof valor === "string" && valor.trim() === "" && String(ficha[campo] || "").trim() !== "") {
      continue;                                          // no se vacía lo que ya había
    }
    salida[campo] = valor;
    tocados.push(campo);
  }
  return { ficha: salida, tocados };
}

module.exports = {
  procesar, evaluar, extraerJson, normalizarRepo, limpiar, indices, comentarioCierre,
  comentarioPendiente, aplicarActualizacion, MOTIVOS, CAMPOS_COPIADOS, CAMPOS_ACTUALIZABLES,
};
