"""Calcula el estado de cada app del mapa y lo guarda en estado_apps.json (lo lee index.html).

Uso:
  python scripts/estado_apps.py [CARPETA_RESULTADOS]

CARPETA_RESULTADOS contiene los resultado*.json que escribe despertar_apps.py (si la app respondió).
Sin carpeta, se toma como que todas las apps respondieron.

Además escribe avisos_estado.md con los problemas a avisar (lo usa el workflow para abrir, actualizar o cerrar el
aviso en GitHub): solo durante la campaña (1/01 al 1/10), apps sin respuesta, clima atrasado y estaciones que no
informan hace más de ESTACION_DIAS días (la app usa datos provisorios).

Estados:
  ok              app responde y datos de estación (≥ 80 % observados) al día
  estimada        app responde y datos al día, pero mayormente estimados (reanálisis o pronósticos)
  desactualizada  app responde, pero los datos no llegan a la fecha esperada
  caida           la app no respondió en la última verificación
"""

from __future__ import annotations

import csv
import io
import json
import re
import sys
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
INDEX = RAIZ / "index.html"
SALIDA = RAIZ / "estado_apps.json"
TOLERANCIA_DIAS = 3          # durante la campaña, los datos pueden venir hasta 3 días atrasados
MIN_OBSERVADOS = 0.80        # proporción mínima de días observados para considerarlos "de estación"
FIN_CAMPANIA = (10, 1)       # 1 de octubre
ESTACION_DIAS = 7            # días sin datos de la estación antes de avisar
AVISOS = RAIZ / "avisos_estado.md"
HOY = datetime.now(timezone(timedelta(hours=-3))).date()


def apps_del_mapa() -> list[dict]:
    html = INDEX.read_text(encoding="utf-8")
    patron = re.compile(r"name:\s*'([^']+)'\s*,\s*url:\s*'([^']+)'\s*,\s*repo:\s*'([^']+)'")
    return [{"nombre": n, "url": u, "repo": r} for n, u, r in patron.findall(html)]


def leer_resultados(carpeta: Path | None) -> dict[str, bool]:
    if carpeta is None:
        return {}
    res = {}
    for f in carpeta.rglob("resultado*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        res[d["nombre"]] = bool(d["ok"])
    return res


def descargar(url: str) -> str:
    with urllib.request.urlopen(url, timeout=30) as r:  # noqa: S310
        return r.read().decode("utf-8", errors="replace")


def analizar_datos(repo: str) -> dict:
    texto = descargar(f"https://raw.githubusercontent.com/{repo}/HEAD/meteo_daily.csv")
    filas = list(csv.DictReader(io.StringIO(texto)))
    claves = {k.lower(): k for k in (filas[0].keys() if filas else [])}
    col_tipo = claves.get("tipodato") or claves.get("tipo")
    col_fuente = claves.get("fuente")
    fechas, observados, fuentes, obs_fechas = [], 0, {}, []
    for f in filas:
        try:
            dia = date.fromisoformat(str(f.get("Fecha", "")).strip()[:10])
        except ValueError:
            continue
        tipo = str(f.get(col_tipo, "")).strip().lower() if col_tipo else ""
        if tipo.startswith("pron") and dia > HOY:
            continue  # días de pronóstico futuro: no cuentan como carga
        fechas.append(dia)
        fuente = str(f.get(col_fuente, "")).strip() if col_fuente else ""
        fuentes[fuente] = fuentes.get(fuente, 0) + 1
        if tipo == "observado" or fuente.upper().startswith("SIGA"):
            observados += 1
        if tipo == "observado" or (not col_tipo and fuente.upper().startswith("SIGA")):
            obs_fechas.append(dia)  # dato de la estación (no cuenta el provisorio que la reemplaza)
    if not fechas:
        raise ValueError("meteo_daily.csv sin fechas válidas")
    principal = max(fuentes, key=fuentes.get) if fuentes else ""
    return {
        "ultima_fecha": max(fechas).isoformat(),
        "dias": len(fechas),
        "pct_observado": round(100 * observados / len(fechas)),
        "fuente_principal": principal,
        "ultima_estacion": max(obs_fechas).isoformat() if obs_fechas else None,
    }


def fecha_esperada() -> date:
    fin = date(HOY.year, *FIN_CAMPANIA)
    if HOY >= fin:
        return fin                                   # campaña cerrada: datos completos hasta el 1/10
    if (HOY - date(HOY.year, 1, 1)).days < TOLERANCIA_DIAS:
        # primeros días de enero: los actualizadores todavía pueden no haber armado la campaña nueva
        return date(HOY.year - 1, *FIN_CAMPANIA)
    return HOY - timedelta(days=TOLERANCIA_DIAS)     # campaña en curso: casi al día


def en_campania() -> bool:
    return date(HOY.year, 1, 1) <= HOY < date(HOY.year, *FIN_CAMPANIA)


def problemas(nombre: str, info: dict) -> list[str]:
    """Problemas de una app a avisar al administrador (solo durante la campaña)."""
    if not en_campania():
        return []
    p = []
    if info.get("estado") == "caida":
        p.append(f"**{nombre}**: la app no respondió en la última verificación.")
    if info.get("estado") == "desactualizada":
        detalle = f"último dato del {date.fromisoformat(info['ultima_fecha']):%d/%m}" if info.get("ultima_fecha") \
            else info.get("error", "no se pudo leer meteo_daily.csv")
        p.append(f"**{nombre}**: el clima está atrasado ({detalle}).")
    est = info.get("ultima_estacion")
    if est and (HOY - date.fromisoformat(est)).days > ESTACION_DIAS and HOY.timetuple().tm_yday > ESTACION_DIAS:
        p.append(f"**{nombre}**: la estación no informa desde el {date.fromisoformat(est):%d/%m}; la app usa datos "
                 "provisorios del modelo.")
    return p


def describir_fuente(fuente: str) -> str:
    f = fuente.upper()
    if f.startswith("SIGA"):
        return "estación SIGA–INTA"
    if "ERA5" in f:
        return "reanálisis ERA5"
    if "METEOBAHIA" in f:
        return "pronósticos MeteoBahía archivados"
    if "ECMWF" in f:
        return "modelo ECMWF"
    return fuente or "sin dato"


def main() -> None:
    carpeta = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    respondio = leer_resultados(carpeta)
    esperada = fecha_esperada()
    salida = {
        "generado": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "fecha_esperada": esperada.isoformat(),
        "apps": {},
    }
    avisos: list[str] = []
    for app in apps_del_mapa():
        info: dict = {"repo": app["repo"], "app_responde": respondio.get(app["nombre"], True)}
        try:
            info.update(analizar_datos(app["repo"]))
            info["fuente"] = describir_fuente(info.pop("fuente_principal"))
            al_dia = date.fromisoformat(info["ultima_fecha"]) >= esperada
            if not info["app_responde"]:
                info["estado"] = "caida"
            elif not al_dia:
                info["estado"] = "desactualizada"
            elif info["pct_observado"] < MIN_OBSERVADOS * 100:
                info["estado"] = "estimada"
            else:
                info["estado"] = "ok"
        except Exception as error:  # noqa: BLE001
            info["estado"] = "caida" if not info["app_responde"] else "desactualizada"
            info["error"] = f"{type(error).__name__}: {error}"[:200]
        salida["apps"][app["nombre"]] = info
        avisos += problemas(app["nombre"], info)
        print(f"{app['nombre']}: {info['estado']} {info.get('ultima_fecha', '')} {info.get('pct_observado', '')}%")
    SALIDA.write_text(json.dumps(salida, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if avisos:
        AVISOS.write_text("\n".join(f"- {a}" for a in avisos) + "\n", encoding="utf-8")
    elif AVISOS.exists():
        AVISOS.unlink()


if __name__ == "__main__":
    main()
