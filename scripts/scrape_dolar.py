"""
Scraper diario del dólar en Bolivia.

Fuentes:
  BCB venta:      valor_referencial_venta_svg.php       (SVG — precio + historial)
  BCB compra:     valor_referencial_compra_svg_v2.php   (HTML — precio + volumen por banco)
  USDT:           mauforonda/dolares, CC BY 4.0 (datos/binance: promedio diario de las medianas)

Salidas:
  data/dolar.csv        — serie diaria (fuente de verdad)
  data/historico.json   — dashboard: evolución de precios y volúmenes
  data/bancos.json      — dashboard: stacked area por banco + tabla de hoy
"""

import csv
import io
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import requests
from bs4 import BeautifulSoup

# ── Endpoints ─────────────────────────────────────────────────────────────────
BCB_VENTA_SVG  = "https://www.bcb.gob.bo/valor_referencial_venta_svg.php"
BCB_V2_HTML    = "https://www.bcb.gob.bo/valor_referencial_compra_svg_v2.php"
# USDT/BOB en Binance P2P, del registro abierto de Mauricio Foronda (CC BY 4.0).
# ⚠️ LOS NOMBRES VAN CRUZADOS. La fuente nombra desde el lado del USUARIO: su
#   «compra» (BUY: el usuario compra USDT y paga bolivianos) es el precio al que
#   el mercado VENDE, nuestra columna `usdt_venta`; su «venta» (SELL) es nuestra
#   `usdt_compra`. Leerlos al revés corre la serie unos 0,4 Bs sin que nada falle.
# El 23-dic-2026 la fuente borró `buy.csv` y `sell.csv` de su raíz y esta serie
# quedó seis días quieta con las corridas en verde. Estos dos archivos son los
# mismos, byte a byte (comparados en 22b1451f, el último commit que los tuvo
# juntos). Se pide `HEAD` para no depender del nombre de la rama.
MAU_BASE     = "https://raw.githubusercontent.com/mauforonda/dolares/HEAD/datos/binance/"
MAU_BUY_CSV  = MAU_BASE + "compra.csv"   # → usdt_venta
MAU_SELL_CSV = MAU_BASE + "venta.csv"    # → usdt_compra
MAX_DIAS_USDT = 1   # el P2P opera 24/7: lo normal es tener dato de hoy; ayer se tolera

DATA_DIR   = Path(__file__).parent.parent / "data"
CSV_FILE   = DATA_DIR / "dolar.csv"
HIST_JSON  = DATA_DIR / "historico.json"
BANCOS_JSON = DATA_DIR / "bancos.json"
CSV_FIELDS = ["fecha", "bcb_venta", "bcb_compra", "usdt_venta", "usdt_compra", "timestamp_utc"]

BOT = timezone(timedelta(hours=-4))  # hora Bolivia, para la fecha de calendario

HEADERS_BCB = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}

MONTHS_ES = {
    "ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6,
    "jul": 7, "ago": 8, "sep": 9, "oct": 10, "nov": 11, "dic": 12,
}

# Nombre corto para leyendas y tooltips
BANCO_ALIAS = {
    "BANCO BISA": "BISA",
    "BANCO DE CRÉDITO": "BCR",
    "BANCO DE CREDITO": "BCR",
    "BANCO DE LA NACIÓN ARGENTINA": "BNA",
    "BANCO DE LA NACION ARGENTINA": "BNA",
    "BANCO ECONÓMICO": "ECONÓMICO",
    "BANCO ECONOMICO": "ECONÓMICO",
    "BANCO FIE": "FIE",
    "BANCO FORTALEZA": "FORTALEZA",
    "BANCO GANADERO": "GANADERO",
    "BANCO MERCANTIL SANTA CRUZ": "MERCANTIL",
    "BANCO NACIONAL DE BOLIVIA": "BNB",
    "BANCO PRODEM": "PRODEM",
    "BANCO PYME DE LA COMUNIDAD": "PYME COM.",
    "BANCO PYME ECOFUTURO": "ECOFUTURO",
    "BANCO SOLIDARIO": "SOLIDARIO",
    "BANCO UNIÓN": "UNIÓN",
    "BANCO UNION": "UNIÓN",
}

# ── Utilidades numéricas y de fecha ───────────────────────────────────────────

def parse_num(texto: str) -> float | None:
    """
    Parsea números en formato BCB Bolivia:
    - Con coma: decimal ('8,84' → 8.84; '10.789,50' → 10789.50)
    - Sin coma, punto único con 3 dígitos tras él: miles ('1.310' → 1310)
    - Sin coma, punto único con 1-2 dígitos tras él: decimal ('8.84' → 8.84)
    - Múltiples puntos sin coma: miles ('10.789.184' → 10789184)
    """
    texto = (texto or "").replace("\xa0", "").strip()
    if not texto or texto in ("—", "-", ""):
        return None
    if "," in texto:
        # Formato europeo: punto=miles, coma=decimal
        cleaned = texto.replace(".", "").replace(",", ".")
    else:
        partes = texto.split(".")
        if len(partes) > 2:
            # Múltiples puntos → separadores de miles
            cleaned = texto.replace(".", "")
        elif len(partes) == 2 and len(partes[1]) == 3:
            # Un punto con exactamente 3 dígitos → separador de miles (p.ej. "1.310")
            cleaned = texto.replace(".", "")
        else:
            # Un punto con 1-2 dígitos → decimal (p.ej. "8.84")
            cleaned = texto
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_precio(texto: str) -> float | None:
    """Extrae primer número en rango válido BOB/USD (5–25)."""
    for m in re.finditer(r"\b(\d{1,2}[,\.]\d{2,4})\b", texto):
        val = float(m.group(1).replace(",", "."))
        if 5.0 < val < 25.0:
            return val
    return None


def parse_fecha_es(texto: str) -> str | None:
    """Convierte 'D de Mes de YYYY' → 'YYYY-MM-DD'."""
    pat = re.compile(
        r"\b(\d{1,2})\s+de\s+(" + "|".join(MONTHS_ES.keys()) + r")\s+de\s+(\d{4})\b",
        re.IGNORECASE,
    )
    m = pat.search(texto)
    if m:
        dia, mes_str, anio = m.groups()
        return f"{anio}-{MONTHS_ES[mes_str.lower()]:02d}-{int(dia):02d}"
    return None


def resolver_fechas_header(celdas, start_month: int, start_year: int) -> list[str | None]:
    """
    Convierte encabezados '1-dic', '5-ene'... en fechas ISO, manejando cambio de año.
    """
    fechas = []
    mes_prev = start_month
    anio = start_year
    for celda in celdas:
        texto = celda.get_text(strip=True)
        m = re.match(r"^(\d{1,2})-(\w{3})$", texto)
        if not m:
            fechas.append(None)
            continue
        dia = int(m.group(1))
        mes_abr = m.group(2).lower()
        mes = MONTHS_ES.get(mes_abr)
        if mes is None:
            fechas.append(None)
            continue
        if mes < mes_prev:
            anio += 1
        mes_prev = mes
        fechas.append(f"{anio}-{mes:02d}-{dia:02d}")
    return fechas


def alias_banco(nombre: str) -> str:
    nombre_up = nombre.upper().strip()
    return BANCO_ALIAS.get(nombre_up, nombre_up.replace("BANCO ", "")[:14])


# ── HTTP con reintentos ────────────────────────────────────────────────────────

# El WAF del BCB devuelve 403 intermitente a las IPs de los runners de GitHub.
# Reintentamos con backoff antes de rendirnos; quien llama decide si degradar.
RETRY_STATUS = {403, 429, 500, 502, 503, 504}
BACKOFF_SEGS = [5, 15, 30]  # esperas entre intentos (nº de reintentos = len)


def request_bcb(url: str, timeout: int) -> requests.Response:
    """GET al BCB con reintentos+backoff ante 403/429/5xx o errores de red."""
    intentos = len(BACKOFF_SEGS) + 1
    ultimo_err: Exception | None = None
    for i in range(intentos):
        try:
            r = requests.get(url, headers=HEADERS_BCB, timeout=timeout)
            if r.status_code in RETRY_STATUS and i < intentos - 1:
                espera = BACKOFF_SEGS[i]
                print(
                    f"  Intento {i + 1}/{intentos}: {r.status_code} en {url} "
                    f"— reintentando en {espera}s...",
                    file=sys.stderr,
                )
                time.sleep(espera)
                continue
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            ultimo_err = e
            if i < intentos - 1:
                espera = BACKOFF_SEGS[i]
                print(
                    f"  Intento {i + 1}/{intentos}: {e} — reintentando en {espera}s...",
                    file=sys.stderr,
                )
                time.sleep(espera)
            else:
                raise
    # Inalcanzable salvo que el bucle termine sin return; re-lanzar por seguridad
    raise ultimo_err if ultimo_err else RuntimeError(f"Sin respuesta de {url}")


def empty_v2() -> dict:
    """Estructura v2 vacía para degradar sin romper a quien consume el dict."""
    return {
        "compra_total": {}, "vol_total": {}, "tx_total": {},
        "compra_banco": {}, "vol_banco": {}, "tx_banco": {},
    }


# ── Parsers de fuentes BCB ─────────────────────────────────────────────────────

def fetch_venta_hoy() -> tuple[float | None, str | None]:
    """Obtiene precio de venta del día desde el SVG v1."""
    r = request_bcb(BCB_VENTA_SVG, timeout=20)
    xml_text = re.sub(r'\s+xmlns(?::[^=]+)?="[^"]+"', "", r.text)
    root = ET.fromstring(xml_text)
    textos = [e.text.strip() for e in root.iter("text") if e.text and e.text.strip()]
    venta, fecha = None, None
    for t in textos:
        p = parse_precio(t)
        if p is not None:
            venta = p
        f = parse_fecha_es(t)
        if f is not None:
            fecha = f
    return venta, fecha


def parse_tabla_pivot(tabla, start_month: int, start_year: int, etiqueta_total: str):
    """
    Parsea una tabla pivot HTML del BCB (bancos × fechas).
    Devuelve (por_banco, totales):
      por_banco: {fecha: {alias_banco: valor}}
      totales:   {fecha: valor}   ← fila 'BANCOS (...)'
    """
    filas = tabla.find_all("tr")
    if not filas:
        return {}, {}
    header_celdas = filas[0].find_all(["td", "th"])[1:]  # Skip "Entidad Bancaria"
    fechas = resolver_fechas_header(header_celdas, start_month, start_year)

    por_banco: dict[str, dict[str, float]] = {}
    totales: dict[str, float] = {}

    for fila in filas[1:]:
        celdas = fila.find_all(["td", "th"])
        if not celdas:
            continue
        nombre_raw = celdas[0].get_text(strip=True).upper()
        es_total = etiqueta_total in nombre_raw

        for i, celda in enumerate(celdas[1:]):
            if i >= len(fechas) or fechas[i] is None:
                continue
            fecha = fechas[i]
            val = parse_num(celda.get_text(strip=True))
            if val is None:
                continue
            if es_total:
                totales[fecha] = val
            else:
                alias = alias_banco(nombre_raw)
                por_banco.setdefault(fecha, {})[alias] = val

    return por_banco, totales


def fetch_parse_v2() -> dict:
    """Descarga y parsea el HTML v2 del BCB (compra, montos, transacciones)."""
    r = request_bcb(BCB_V2_HTML, timeout=30)
    html = r.text
    soup = BeautifulSoup(html, "lxml")
    tablas = soup.find_all("table")

    # Detectar meses/años de inicio desde fechas rango en HTML ("DD/MM/YYYY")
    rango_matches = re.findall(r"\b(\d{2})/(\d{2})/(\d{4})\b", html)
    starts = [(int(mm), int(yyyy)) for dd, mm, yyyy in rango_matches[::2]] if rango_matches else []
    defaults = [(12, 2025), (1, 2026), (4, 2026)]
    starts = (starts + defaults)[:3]

    compra_banco, compra_total = {}, {}
    vol_banco, vol_total = {}, {}
    tx_banco, tx_total = {}, {}

    if len(tablas) > 0:
        compra_banco, compra_total = parse_tabla_pivot(
            tablas[0], starts[0][0], starts[0][1], "PROMEDIO PONDERADO"
        )
    if len(tablas) > 1:
        vol_banco, vol_total = parse_tabla_pivot(
            tablas[1], starts[1][0], starts[1][1], "MONTOS TOTALES"
        )
    if len(tablas) > 2:
        tx_banco, tx_total = parse_tabla_pivot(
            tablas[2], starts[2][0], starts[2][1], "NÚMERO DE TRANSACCIONES"
        )

    return {
        "compra_total": compra_total,
        "vol_total": vol_total,
        "tx_total": tx_total,
        "compra_banco": compra_banco,
        "vol_banco": vol_banco,
        "tx_banco": tx_banco,
    }


# ── USDT desde mauforonda/dolares ────────────────────────────────────────────

@lru_cache(maxsize=None)
def _mau_series(url: str) -> dict[str, float]:
    """Descarga un CSV de mauforonda (una vez por corrida) y devuelve {fecha: promedio
    de las medianas del día}. Las columnas se buscan por su NOMBRE: si la fuente cambia
    el formato, falla con el motivo en vez de leer otra columna."""
    r = requests.get(url, headers=HEADERS_BCB, timeout=40)
    r.raise_for_status()
    lector = csv.DictReader(io.StringIO(r.text))
    faltan = {"timestamp", "median"} - set(lector.fieldnames or [])
    if faltan:
        raise ValueError(f"{url.rsplit('/', 1)[-1]}: faltan las columnas {sorted(faltan)} "
                         f"(trae {lector.fieldnames})")
    por_fecha: dict[str, list] = {}
    for fila in lector:
        try:
            por_fecha.setdefault(fila["timestamp"][:10], []).append(float(fila["median"]))
        except (TypeError, ValueError):   # lectura sin mediana
            pass
    return {f: round(sum(v) / len(v), 4) for f, v in por_fecha.items()}


def fetch_usdt(fecha: str) -> dict:
    """
    usdt_venta  = promedio diario de las medianas de MAU_BUY_CSV  (el usuario compra USDT, paga BOB)
    usdt_compra = promedio diario de las medianas de MAU_SELL_CSV (el usuario vende USDT, recibe BOB)
    Fuente: mauforonda/dolares (una lectura cada 15 a 30 minutos).
    Timestamps en BOT (-04:00) — coinciden directamente con la fecha BCB.
    """
    try:
        return {
            "venta":  _mau_series(MAU_BUY_CSV).get(fecha),
            "compra": _mau_series(MAU_SELL_CSV).get(fecha),
        }
    except Exception as e:
        print(f"[WARN] mauforonda USDT: {e}", file=sys.stderr)
        return {"venta": None, "compra": None}


FALLOS_USDT: list[str] = []   # por qué no se pudo leer la fuente en esta corrida


def verificar_usdt(csv_rows: list[dict]) -> None:
    """La serie tiene que AVANZAR. Se llama al final, con los JSON ya exportados:
    primero se publica el mejor dato que haya y después se avisa en rojo. Es la única
    guarda que mira el calendario y no la respuesta de la fuente, y por eso la única
    que ve una fuente que se mudó o se congeló."""
    con = [r["fecha"] for r in csv_rows if r.get("usdt_venta") not in (None, "")]
    ult = max(con, default=None)
    atraso = (datetime.now(BOT).date() - date.fromisoformat(ult)).days if ult else None
    if atraso is None or atraso > MAX_DIAS_USDT:
        motivo = f" Última lectura: {FALLOS_USDT[-1]}." if FALLOS_USDT else " La fuente respondió, pero sin días nuevos."
        print(f"::error::El USDT no avanza: el último dato es del {ult} ({atraso} días de atraso).{motivo}")
        sys.exit(1)
    print(f"[OK] USDT al {ult} ({atraso} día(s) de atraso)")


def rellenar_usdt_calendario(csv_rows: list[dict]) -> list[dict]:
    """
    Mantiene viva la serie USDT por fecha de CALENDARIO, independiente del valor
    referencial (congelado el 2026-06-26 por el cambio de régimen). Para cada día
    posterior a la última fecha del CSV y hasta hoy (BOT) que no tenga fila propia,
    agrega una fila SOLO-USDT (campos BCB vacíos) con la mediana diaria de
    mauforonda. Backfillea huecos (p.ej. fines de semana): el P2P opera 24/7.

    ★ Y RECALCULA LOS DÍAS QUE YA ESTABAN. Cada fila se escribía una sola vez, en
      la corrida que la creaba — y como GitHub atrasa el cron de las 20:30 BOT
      hasta pasada la medianoche, esa corrida creaba el día NUEVO con apenas la
      primera hora de snapshots, y nadie lo volvía a tocar. Medido el 2026-09-29:
      124 de 233 días distintos del promedio del día completo, el peor el 18-sep
      (11,58 guardado contra 11,92 real). Ahora cada corrida recalcula todos los
      días con lo que tiene mauforonda: el día anterior queda cerrado con sus 24
      horas, y el de hoy es «lo que va del día». Un valor que mauforonda ya no
      trae nunca borra el guardado.
    """
    if not csv_rows:
        return csv_rows
    fechas_existentes = {r["fecha"] for r in csv_rows}
    ancla = max(fechas_existentes)
    hoy = datetime.now(BOT).strftime("%Y-%m-%d")

    try:
        buy = _mau_series(MAU_BUY_CSV)
        sell = _mau_series(MAU_SELL_CSV)
        # Quien compra paga más de lo que recibe quien vende: en 877 días (ago-2024 a
        # dic-2026) no falló ni uno. Si se invierte, los archivos están cruzados.
        cruzados = [f for f in sorted(set(buy) & set(sell))[-7:] if buy[f] < sell[f]]
        if len(cruzados) > 3:
            raise ValueError(f"la compra queda por debajo de la venta en {len(cruzados)} de los "
                             f"últimos 7 días: ¿la fuente cruzó los archivos?")
    except Exception as e:
        FALLOS_USDT.append(f"{type(e).__name__}: {e}")
        print(f"::warning::No se pudo leer el USDT de mauforonda/dolares (se conserva el "
              f"último dato): {e}")
        return csv_rows

    corregidas = []
    for r in csv_rows:
        cambio = False
        for campo, serie in (("usdt_venta", buy), ("usdt_compra", sell)):
            nuevo = serie.get(r["fecha"])
            if nuevo is None:
                continue
            viejo = r.get(campo)
            if viejo in (None, "") or abs(float(viejo) - nuevo) > 0.00005:
                r[campo] = nuevo
                cambio = True
        if cambio:
            r["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
            corregidas.append(r["fecha"])
    if corregidas:
        reescribir_csv(csv_rows)
        print(f"[OK] USDT recalculado con el día completo: {len(corregidas)} día(s) "
              f"({corregidas[0]} … {corregidas[-1]})")

    nuevas = []
    for fecha in sorted(buy):
        if fecha <= ancla or fecha > hoy or fecha in fechas_existentes:
            continue
        fila = {
            "fecha":       fecha,
            "bcb_venta":   None,
            "bcb_compra":  None,
            "usdt_venta":  buy.get(fecha),
            "usdt_compra": sell.get(fecha),
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        }
        guardar_fila_csv(fila)
        csv_rows.append(fila)
        nuevas.append(fecha)

    print(f"[OK] USDT calendario: {len(nuevas)} fila(s) — {', '.join(nuevas)}" if nuevas
          else "[INFO] USDT calendario al día.")
    return csv_rows


# ── CSV ───────────────────────────────────────────────────────────────────────

def leer_csv() -> list[dict]:
    if not CSV_FILE.exists():
        return []
    with open(CSV_FILE, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def reescribir_csv(filas: list[dict]) -> None:
    """Reescribe el CSV entero (para corregir filas ya guardadas), en orden de fecha."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(CSV_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(sorted(filas, key=lambda r: r["fecha"]))


def guardar_fila_csv(fila: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    escribir_header = not CSV_FILE.exists() or CSV_FILE.stat().st_size == 0
    with open(CSV_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        if escribir_header:
            writer.writeheader()
        writer.writerow(fila)


# ── Exportar JSON ─────────────────────────────────────────────────────────────

def exportar_historico_json(csv_rows: list[dict], v2: dict) -> None:
    """Genera data/historico.json combinando CSV + historial de compra/volumen del v2."""
    csv_by_fecha = {r["fecha"]: r for r in csv_rows}

    # vol/tx anteriores: si el v2 del BCB está bloqueado (WAF) o congelado, no
    # debemos borrar el histórico ya capturado. Los hacemos "pegajosos".
    prev = {}
    if HIST_JSON.exists():
        try:
            for it in json.loads(HIST_JSON.read_text(encoding="utf-8")).get("serie", []):
                prev[it["f"]] = it
        except Exception:
            pass

    # Unir todas las fechas conocidas
    all_fechas = sorted(
        set(csv_by_fecha.keys()) | set(v2["compra_total"].keys()) | set(prev.keys())
    )

    serie = []
    for f in all_fechas:
        row = csv_by_fecha.get(f, {})
        # Compra: preferir CSV (dato final del día), fallback al v2
        compra_raw = row.get("bcb_compra") or v2["compra_total"].get(f)
        compra = float(compra_raw) if compra_raw not in (None, "") else v2["compra_total"].get(f)

        venta_raw = row.get("bcb_venta")
        venta = float(venta_raw) if venta_raw not in (None, "") else None
        if venta is None:
            venta = prev.get(f, {}).get("v")

        # vol/tx: preferir el v2 vivo; si falta (WAF/congelado), conservar lo previo
        vol = v2["vol_total"].get(f)
        if vol is None:
            vol = prev.get(f, {}).get("vol")
        tx = v2["tx_total"].get(f)
        if tx is None:
            tx = prev.get(f, {}).get("tx")
        usdt = row.get("usdt_venta")

        serie.append({
            "f": f,
            "v": venta,
            "c": float(compra) if compra else None,
            "vol": int(vol) if vol else None,
            "tx":  int(tx)  if tx  else None,
            "usdt": float(usdt) if usdt not in (None, "") else None,
        })

    hoy = serie[-1] if serie else {}
    out = {
        "actualizado": datetime.now(timezone.utc).isoformat(),
        "hoy": hoy,
        "serie": serie,
    }
    HIST_JSON.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[OK] historico.json — {len(serie)} registros")


def exportar_bancos_json(v2: dict) -> None:
    """Genera data/bancos.json con series de volumen por banco y tabla de hoy."""
    vol_banco = v2["vol_banco"]
    compra_banco = v2["compra_banco"]
    tx_banco = v2["tx_banco"]

    if not vol_banco:
        print("[WARN] Sin datos de volumen por banco.", file=sys.stderr)
        return

    fechas_vol = sorted(vol_banco.keys())

    # Ranking por volumen total acumulado
    ranking: dict[str, float] = {}
    for bancos in vol_banco.values():
        for banco, vol in bancos.items():
            ranking[banco] = ranking.get(banco, 0) + vol

    TOP_N = 7
    orden = sorted(ranking, key=lambda b: -ranking[b])
    top = orden[:TOP_N]
    otros = orden[TOP_N:]

    # Series para stacked area
    series: dict[str, list] = {}
    for banco in top:
        series[banco] = [vol_banco.get(f, {}).get(banco, 0) for f in fechas_vol]
    if otros:
        series["OTROS"] = [
            sum(vol_banco.get(f, {}).get(b, 0) for b in otros)
            for f in fechas_vol
        ]

    # Serie de compra promedio ponderado alineada a las fechas de volumen
    compra_series = [v2["compra_total"].get(f) for f in fechas_vol]

    # Tabla de hoy (último día con datos de volumen)
    fecha_hoy = fechas_vol[-1]
    todos_bancos = sorted(
        {b for d in vol_banco.values() for b in d} |
        {b for d in compra_banco.values() for b in d}
    )
    tabla_hoy = []
    for banco in todos_bancos:
        compra = compra_banco.get(fecha_hoy, {}).get(banco)
        vol    = vol_banco.get(fecha_hoy, {}).get(banco)
        tx     = tx_banco.get(fecha_hoy, {}).get(banco)
        if vol or compra:
            tabla_hoy.append({
                "banco":  banco,
                "compra": compra,
                "vol":    int(vol) if vol else None,
                "tx":     int(tx)  if tx  else None,
            })
    tabla_hoy.sort(key=lambda x: -(x.get("vol") or 0))

    bancos_leyenda = top + (["OTROS"] if otros else [])
    out = {
        "bancos": bancos_leyenda,
        "fechas": fechas_vol,
        "series": series,
        "compra_serie": compra_series,
        "tabla_hoy": tabla_hoy,
        "fecha_hoy": fecha_hoy,
    }
    BANCOS_JSON.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[OK] bancos.json — {len(fechas_vol)} fechas, {len(bancos_leyenda)} bancos")


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    print("Obteniendo datos...")

    # 1. BCB — determinar fecha antes de pedir USDT.
    # El WAF del BCB devuelve 403 intermitente a los runners de GitHub. Tras
    # agotar los reintentos degradamos: conservamos el último dato (el CSV es la
    # fuente de verdad) y NO tumbamos el workflow por un bloqueo transitorio.
    fallo_bcb = False
    try:
        venta, fecha = fetch_venta_hoy()
    except requests.RequestException as e:
        print(f"[WARN] BCB venta no disponible (se conserva último dato): {e}", file=sys.stderr)
        venta, fecha = None, None
        fallo_bcb = True

    try:
        v2 = fetch_parse_v2()
    except requests.RequestException as e:
        print(f"[WARN] BCB v2 no disponible (se conserva último dato): {e}", file=sys.stderr)
        v2 = empty_v2()
        fallo_bcb = True

    fecha_v2 = max(v2["compra_total"].keys()) if v2["compra_total"] else None
    compra = v2["compra_total"].get(fecha_v2) if fecha_v2 else None
    fecha = fecha or fecha_v2 or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # 2. USDT (mauforonda/dolares, VWAP diario para la fecha BCB)
    usdt = fetch_usdt(fecha)

    # 3. Verificar si ya existe en CSV
    csv_rows = leer_csv()
    fechas_existentes = {r["fecha"] for r in csv_rows}

    # No escribir una fila nueva sin ningún dato BCB (evita filas en blanco
    # cuando el WAF bloquea); regeneramos el JSON desde el CSV ya existente.
    if fecha not in fechas_existentes and venta is None and compra is None:
        print(f"[WARN] Sin dato BCB para {fecha}; no se agrega fila. Se regenera JSON.", file=sys.stderr)
    elif fecha not in fechas_existentes:
        nueva_fila = {
            "fecha":       fecha,
            "bcb_venta":   venta,
            "bcb_compra":  compra,
            "usdt_venta":  usdt.get("venta"),
            "usdt_compra": usdt.get("compra"),
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        }
        guardar_fila_csv(nueva_fila)
        csv_rows.append(nueva_fila)
        print(json.dumps(nueva_fila, indent=2, ensure_ascii=False))
    else:
        print(f"[INFO] {fecha} ya en CSV — actualizando JSON.")

    # 3b. Continuidad de la serie USDT por fecha de calendario. Tras el cambio de
    # régimen el referencial quedó congelado, así que el USDT (paralelo) ya no se
    # capturaba. Lo mantenemos vivo independientemente del BCB.
    csv_rows = rellenar_usdt_calendario(csv_rows)

    # 4. Exportar JSON
    exportar_historico_json(csv_rows, v2)
    exportar_bancos_json(v2)

    # 5. Recién con todo exportado: si el USDT dejó de avanzar, la corrida va a rojo.
    verificar_usdt(csv_rows)


if __name__ == "__main__":
    main()
