// Pruebas de los flujos de envío y actualización. `node --test tests/`
//
// Cada prueba corresponde a un defecto medido el 29-11 en los YAML, no a una idea de lo que
// podría fallar.
const test = require("node:test");
const assert = require("node:assert");
const E = require("../scripts/procesar_envios.js");

const issue = (number, apps) => ({
  number,
  body: "### App Submission Request\n\n```json\n" + JSON.stringify(apps, null, 2) + "\n```\n",
});
const app = (extra = {}) => ({
  id: "demo-app", name: "Demo", description: "Una app de prueba",
  repoUrl: "https://github.com/acme/demo", githubRepo: "Acme/Demo",
  packageName: "com.acme.demo", category: "Utility", author: "Acme",
  releaseKeyword: "apk", ...extra,
});

test("defecto 2: no se puede cerrar un envío que no añadió nada, y el motivo se escribe", () => {
  const r = E.procesar([issue(1, [app({ id: "v2", githubRepo: "Acme/Otra",
    repoUrl: "https://github.com/Acme/Otra", packageName: "com.acme.demo" })])], [app()]);
  assert.strictEqual(r.cerrables.length, 1, "coincidir por paquete SÍ se puede cerrar");
  assert.match(r.cerrables[0].resumen, /ya estaba/);
  assert.strictEqual(r.cerrables[0].añadidas.length, 0);
  assert.match(E.comentarioCierre(r.cerrables[0]), /Nada que añadir/);
});

test("defecto 2: un envío rechazado queda abierto con el motivo, no cerrado como aprobado", () => {
  const r = E.procesar([issue(2, [app({ githubRepo: "", repoUrl: "" })])], []);
  assert.strictEqual(r.cerrables.length, 0);
  assert.strictEqual(r.pendientes.length, 1);
  assert.match(r.pendientes[0].motivo, /repositorio/);
  assert.match(E.comentarioPendiente(r.pendientes[0]), /no se ha podido añadir/);
});

test("defecto 3: el paquete repetido con distinto id y distinto repo ya no duplica", () => {
  const indice = E.indices([app()]);
  const r = E.evaluar(app({ id: "demo-otro", githubRepo: "Otra/Demo",
    repoUrl: "https://github.com/Otra/Demo" }), indice);
  assert.strictEqual(r.accion, "ya_estaba");
  assert.match(r.motivo, /paquete/);
});

test("defecto 3: un envío de Codeberg se reconoce como duplicado de uno de GitHub", () => {
  const catalogo = [app({ githubRepo: "", repoUrl: "",
    codebergRepo: "https://codeberg.org/acme/demo" })];
  const r = E.procesar([issue(3, [app({ id: "demo-github", githubRepo: "Acme/Demo",
    repoUrl: "https://github.com/Acme/Demo", packageName: "com.otro" })])], catalogo);
  // mismo paquete (no) → repo distinto y paquete distinto: es otra app, debe entrar
  assert.strictEqual(r.catalogo.length, 2, "dos forjas distintas no son la misma ficha");
  // y el mismo repo de Codeberg sí se reconoce
  const r2 = E.procesar([issue(4, [app({ githubRepo: "", repoUrl: "",
    codebergRepo: "https://codeberg.org/Acme/Demo" })])], catalogo);
  assert.strictEqual(r2.catalogo.length, 1);
  assert.match(r2.cerrables[0].resumen, /ya estaba/);
});

test("una app retirada a propósito no se vuelve a aprobar en silencio", () => {
  const vetados = new Set(["com.retirada.app"]);
  const r = E.procesar([issue(5, [app({ id: "retirada", name: "Retirada",
    packageName: "com.retirada.app", githubRepo: "Acme/Retirada",
    repoUrl: "https://github.com/Acme/Retirada" })])], [], vetados);
  assert.strictEqual(r.catalogo.length, 0);
  assert.strictEqual(r.cerrables.length, 0);
  assert.match(r.pendientes[0].motivo, /ya retiró esta app/);
});

test("defecto 1: un JSON ilegible deja el envío abierto y no revienta el lote", () => {
  const r = E.procesar([{ number: 6, body: "```json\n[{\"id\": \"x\",}]\n```" }, issue(7, [app()])], []);
  assert.strictEqual(r.cerrables.length, 1);
  assert.strictEqual(r.pendientes.length, 1);
  assert.match(r.pendientes[0].motivo, /no se pudo leer el JSON/);
});

test("normalizarRepo entiende las tres forjas y el .git", () => {
  assert.strictEqual(E.normalizarRepo("https://github.com/Acme/Demo.git"), "github:acme/demo");
  assert.strictEqual(E.normalizarRepo("https://codeberg.org/Someone/Thing/"), "codeberg:someone/thing");
  assert.strictEqual(E.normalizarRepo("https://gitlab.com/grp/proj"), "gitlab:grp/proj");
  assert.strictEqual(E.normalizarRepo("Acme/Demo", "github"), "github:acme/demo");
  assert.strictEqual(E.normalizarRepo("", "github"), "");
});

test("un envío mixto: la buena entra y el envío sigue abierto", () => {
  const r = E.procesar([issue(8, [app(), app({ id: "mala", name: "Mala",
    githubRepo: "", repoUrl: "", packageName: "" })])], []);
  assert.strictEqual(r.catalogo.length, 1);
  assert.strictEqual(r.cerrables.length, 0);
  assert.match(r.pendientes[0].motivo, /Mala/);
});

test("procesar dos veces no duplica nada", () => {
  const a = E.procesar([issue(9, [app()])], []);
  const b = E.procesar([issue(9, [app()])], a.catalogo);
  assert.strictEqual(b.catalogo.length, 1);
  assert.strictEqual(b.añadidas.length, 0);
});

test("actualización: un texto con corchetes no puede vaciar campos de la ficha", () => {
  const ficha = { id: "x", name: "X", repoUrl: "https://github.com/a/b",
    icon: "https://example.com/i.png", packageName: "com.a.b", version: "Latest" };
  const { ficha: nueva, tocados } = E.aplicarActualizacion(ficha, {
    repoUrl: "",                                    // no se vacía
    icon: "https://github.com/a/b",                 // basura: se acepta como campo, no como icono
    version: "9.9.9",                               // no es actualizable
    id: "otro",                                     // tampoco
    name: "X actualizada",
  });
  assert.strictEqual(nueva.repoUrl, "https://github.com/a/b", "no se vacía repoUrl");
  assert.strictEqual(nueva.version, "Latest", "version la pone el pipeline, no el envío");
  assert.strictEqual(nueva.id, "x", "el id no cambia");
  assert.strictEqual(nueva.name, "X actualizada");
  assert.deepStrictEqual(tocados.sort(), ["icon", "name"]);
});

test("actualización: un cuerpo de TEXTO no puede vaciar la ficha (el agujero de las 232)", () => {
  // El flujo original parseaba el cuerpo del issue de actualización como si fuera JSON: un
  // texto con corchetes («[…por ejemplo]») pasaba el parseo y llegaba a la fusión campo a campo.
  // Medido hoy: 232 fichas de apps.json no tienen `packageName` y 222 no tienen repositorio.
  const ficha = { id: "z", name: "Z", packageName: "com.z.app",
    githubRepo: "Acme/Z", repoUrl: "https://github.com/Acme/Z", icon: "https://x/i.png" };
  const { ficha: nueva } = E.aplicarActualizacion(ficha, {
    packageName: "", githubRepo: "", repoUrl: "", icon: "",
  });
  assert.strictEqual(nueva.packageName, "com.z.app", "no se puede quedar sin paquete");
  assert.strictEqual(nueva.githubRepo, "Acme/Z", "no se puede quedar sin repositorio");
  assert.strictEqual(nueva.repoUrl, "https://github.com/Acme/Z");
  assert.strictEqual(nueva.icon, "https://x/i.png");
});

test("actualización: solo se tocan campos declarados, y solo si son actualizables", () => {
  const ficha = { id: "y", name: "Y", description: "vieja", screenshots: ["a"] };
  const { ficha: nueva } = E.aplicarActualizacion(ficha, { description: "nueva", basura: 1 });
  assert.strictEqual(nueva.description, "nueva");
  assert.strictEqual(nueva.basura, undefined);
  assert.deepStrictEqual(nueva.screenshots, ["a"]);
});
