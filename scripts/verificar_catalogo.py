#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verificar_catalogo.py · las compuertas del catálogo, en un comando y sin red.

POR QUÉ EXISTE
--------------
El `data_guard` de este repositorio comprobaba el formato del plano de datos (que las
codificaciones ida y vuelta cuadren) pero no el **contenido** del catálogo. Así se acumularon,
medidos el 2026-11-29 en `apps.json`:

  · 232 fichas sin `packageName`  → sin paquete, la app no se puede comparar ni actualizar
  · 222 fichas sin ningún repositorio → no hay nada que medir ni de dónde descargar
  · 11 paquetes declarados por dos fichas distintas → dos entradas de la misma app
  · 4 fichas sin `version`

Nada de esto rompía nada: por eso creció. Esta compuerta lo dice y falla.

QUÉ COMPRUEBA
-------------
  C1 · estructura: `id` y `name` únicos y no vacíos; `category` y `platform` presentes.
  C2 · `packageName` con forma de paquete Android, **solo en las fichas Android**: un programa
       de PC o de TV no tiene paquete Android y no se le puede exigir. Medido el 29-11: de las
       232 fichas sin `packageName`, **201 son de PC y 29 de TV, y ninguna es Android**. La
       primera versión de esta compuerta las contaba todas como fallo: un falso positivo de
       232 que se vio al mirar el dato en vez de la cifra.
  C3 · un `packageName` no puede estar en dos fichas.
  C4 · toda ficha declara al menos una forja (`githubRepo`, `codebergRepo`, `gitlabRepo`,
       `repoUrl`) o `officialSite`.
  C5 · los repositorios están normalizados: `owner/repo`, sin URL y sin `.git`.
  C6 · `icon` y `officialSite` son `http(s)://` si están.
  C7 · `version` no vacía.

MODO
----
  python3 scripts/verificar_catalogo.py            # informe y salida 1 si hay fallos
  python3 scripts/verificar_catalogo.py --resumen  # solo los recuentos
  python3 scripts/verificar_catalogo.py --baseline baseline.json
        compara con un recuento anterior y falla solo si EMPEORA. Es el modo que puede
        entrar en la CI de un catálogo que ya tiene 232 fichas sin paquete: no se puede
        arreglar el pasado en un día, pero sí dejar de empeorarlo.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
CATALOGO = RAIZ / "apps.json"

RE_PAQUETE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z0-9_]+)+$")
RE_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
FORJAS = ("githubRepo", "codebergRepo", "gitlabRepo", "repoUrl")


def cargar(ruta: Path) -> list[dict]:
    datos = json.loads(ruta.read_text(encoding="utf-8"))
    if not isinstance(datos, list):
        raise SystemExit(f"{ruta.name}: se esperaba un array")
    return datos


def revisar(apps: list[dict]) -> tuple[Counter, dict[str, list], dict[str, list]]:
    """Devuelve (recuentos, fallos, avisos). Un fallo rompe la compuerta; un aviso no."""
    fallos: dict[str, list] = defaultdict(list)
    avisos: dict[str, list] = defaultdict(list)
    cuenta = Counter()
    cuenta["fichas"] = len(apps)

    ids = Counter(a.get("id") for a in apps)
    for i, n in ids.items():
        if n > 1:
            fallos["C1 id duplicado"].append({"id": i, "veces": n})
    nombres = Counter((a.get("name") or "").strip().lower() for a in apps)
    for n, c in nombres.items():
        if c > 1 and n:
            fallos["C1 nombre duplicado"].append({"name": n, "veces": c})

    por_paquete: dict[str, list[str]] = defaultdict(list)
    for a in apps:
        if not (a.get("id") or "").strip():
            fallos["C1 sin id"].append(a.get("name"))
        if not (a.get("name") or "").strip():
            fallos["C1 sin nombre"].append(a.get("id"))
        for campo in ("category", "platform"):
            if not (a.get(campo) or "").strip():
                fallos[f"C1 sin {campo}"].append(a.get("id"))
        p = (a.get("packageName") or "").strip()
        plataforma = (a.get("platform") or "").strip().lower()
        es_android = plataforma == "android"
        if not p:
            if es_android:
                cuenta["android sin paquete"] += 1
                fallos["C2 Android sin packageName"].append(a.get("id"))
            else:
                cuenta["no-android sin paquete"] += 1
        else:
            por_paquete[p.lower()].append(a.get("id") or "")
            if es_android and not RE_PAQUETE.match(p):
                fallos["C2 packageName con forma inválida"].append({"id": a.get("id"), "packageName": p})
        if not any((a.get(c) or "").strip() for c in FORJAS) and not (a.get("officialSite") or "").strip():
            cuenta["sin fuente"] += 1
            fallos["C4 sin repositorio ni web"].append(a.get("id"))
        for c in ("githubRepo", "codebergRepo"):
            v = (a.get(c) or "").strip()
            if v and not RE_REPO.match(v):
                avisos["C5 repositorio sin normalizar"].append({"id": a.get("id"), c: v})
        for c in ("icon", "officialSite"):
            v = (a.get(c) or "").strip()
            if v and v not in ("default",) and not v.startswith(("http://", "https://")):
                fallos["C6 url inválida"].append({"id": a.get("id"), c: v})
        if not (a.get("version") or "").strip():
            fallos["C7 sin version"].append(a.get("id"))

    for p, fichas in por_paquete.items():
        if len(fichas) > 1:
            fallos["C3 paquete en dos fichas"].append({"packageName": p, "fichas": fichas})
    cuenta["paquetes distintos"] = len(por_paquete)
    cuenta["paquetes repetidos"] = sum(1 for f in por_paquete.values() if len(f) > 1)
    return cuenta, fallos, avisos


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--catalogo", default=str(CATALOGO))
    ap.add_argument("--resumen", action="store_true")
    ap.add_argument("--baseline", help="JSON con los recuentos de una pasada anterior")
    args = ap.parse_args(argv[1:])

    apps = cargar(Path(args.catalogo))
    cuenta, fallos, avisos = revisar(apps)

    print(f"{Path(args.catalogo).name}: {cuenta['fichas']} fichas · "
          f"{cuenta['paquetes distintos']} paquetes · "
          f"{cuenta['android sin paquete']} Android sin paquete · "
          f"{cuenta['no-android sin paquete']} fichas de PC/TV sin paquete (correcto) · "
          f"{cuenta['sin fuente']} sin repositorio ni web · {cuenta['paquetes repetidos']} paquetes repetidos")
    if not args.resumen:
        for clase, lista in sorted(fallos.items(), key=lambda kv: -len(kv[1])):
            print(f"  {len(lista):5}  {clase}")
            for ejemplo in lista[:3]:
                print(f"         p. ej. {ejemplo}")
        if avisos:
            print("  avisos (no rompen la compuerta):")
            for clase, lista in sorted(avisos.items(), key=lambda kv: -len(kv[1])):
                print(f"  {len(lista):5}  {clase}")

    if args.baseline:
        antes = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        empeora = []
        for clave in ("android sin paquete", "sin fuente", "paquetes repetidos"):
            if cuenta[clave] > antes.get(clave, 0):
                empeora.append(f"{clave}: {antes.get(clave, 0)} → {cuenta[clave]}")
        if empeora:
            print("\nEMPEORA respecto al baseline:")
            for e in empeora:
                print("  ✗", e)
            return 1
        print(f"\nsin empeorar respecto al baseline ({Path(args.baseline).name}): OK")
        return 0

    total = sum(len(v) for v in fallos.values())
    print(f"\n{total} fallo(s)" if total else "\nSIN FALLOS")
    return 1 if total else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
