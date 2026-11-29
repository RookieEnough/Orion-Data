// Pruebas de las compuertas de contenido del catálogo.
//
// La que importa: un catálogo con defectos tiene que salir con código 1. La primera versión
// del script devolvía 0 en ese caso —el `else` del ternario estaba colgando del `print`—, así
// que la compuerta se habría puesto verde con 232 fichas sin paquete. Se cazó al comprobarlo
// contra el catálogo real, no al leerlo.
const test = require("node:test");
const assert = require("node:assert");
const { execFileSync, spawnSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const SCRIPT = path.join(__dirname, "..", "scripts", "verificar_catalogo.py");
const corre = (args) => spawnSync("python3", [SCRIPT, ...args], { encoding: "utf8" });

test("un catálogo limpio sale con 0 y SIN FALLOS", () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "cat-"));
  const f = path.join(d, "apps.json");
  fs.writeFileSync(f, JSON.stringify([{
    id: "a", name: "A", category: "Utility", platform: "Android",
    packageName: "com.a.b", githubRepo: "Acme/A", icon: "https://x/i.png", version: "1.0",
  }]));
  const r = corre(["--catalogo", f]);
  assert.strictEqual(r.status, 0, r.stdout);
  assert.match(r.stdout, /SIN FALLOS/);
});

test("un catálogo con fichas sin paquete o sin repositorio sale con 1 (el bug del ternario)", () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "cat-"));
  const f = path.join(d, "apps.json");
  fs.writeFileSync(f, JSON.stringify([
    { id: "a", name: "A", category: "Utility", platform: "Android",
      packageName: "", githubRepo: "", version: "1.0", icon: "https://x/i.png" },
  ]));
  const r = corre(["--catalogo", f]);
  assert.strictEqual(r.status, 1, "una compuerta con defectos no puede salir en verde");
});

test("dos fichas con el mismo packageName se detectan", () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "cat-"));
  const f = path.join(d, "apps.json");
  const base = { category: "Utility", platform: "Android", version: "1.0",
    icon: "https://x/i.png", packageName: "com.mismo.paquete" };
  fs.writeFileSync(f, JSON.stringify([
    { ...base, id: "a", name: "A", githubRepo: "Acme/A" },
    { ...base, id: "b", name: "B", githubRepo: "Acme/B" },
  ]));
  const r = corre(["--catalogo", f]);
  assert.strictEqual(r.status, 1);
  assert.match(r.stdout, /paquete en dos fichas/);
});

test("modo baseline: no falla si no empeora, y falla si empeora", () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "cat-"));
  const f = path.join(d, "apps.json");
  const b = path.join(d, "baseline.json");
  const una = { id: "a", name: "A", category: "Utility", platform: "Android", version: "1",
    icon: "https://x/i.png", githubRepo: "Acme/A", packageName: "" };
  fs.writeFileSync(f, JSON.stringify([una]));
  fs.writeFileSync(b, JSON.stringify({ "sin paquete": 1, "sin fuente": 0, "paquetes repetidos": 0 }));
  assert.strictEqual(corre(["--catalogo", f, "--baseline", b]).status, 0, "igual que el baseline: pasa");
  fs.writeFileSync(f, JSON.stringify([una, { ...una, id: "b", name: "B" }]));
  assert.strictEqual(corre(["--catalogo", f, "--baseline", b]).status, 1, "empeora: falla");
});
