"""Arma el mapa de contenedores de Montevideo con los datos abiertos del día.

Fuentes:
  - Levantes de contenedores (catálogo de datos abiertos, Intendencia de Montevideo)
  - Circuitos de recolección vigentes con turno (GeoServer de la Intendencia)
  - Zonas censales con población, Censo 2011 (GeoServer de la Intendencia), ajustadas a la
    población 2023 por barrio (INE, Censo 2023, cuadro 15)
  - Programa Hogares Sustentables (mapa de Google My Maps publicado por la Intendencia)

Salida: data/A.txt, data/H.txt y _site/index.html (template.html con los datos adentro).
Si una fuente secundaria falla, se reutiliza el último dato guardado en data/.
"""
import csv
import datetime as dt
import io
import math
import os
import re
import sys
import time
import unicodedata
from collections import defaultdict
from xml.etree import ElementTree as ET

import numpy as np
import requests
import shapely
from scipy.spatial import cKDTree
from shapely.geometry import shape, Polygon

K = math.cos(math.radians(-34.85)) * 111320  # metros por grado de longitud
KY = 110574                                   # metros por grado de latitud
UA = {"User-Agent": "mapa-contenedores-mvd (GitHub Actions; datos abiertos)"}
CKAN = "https://catalogodatos.gub.uy/api/3/action/package_show"
LEVANTES_ID = "intendencia-montevideo-informacion-de-levantes-de-contenedores-domiciliarios"
WFS = "https://geoserver.montevideo.gub.uy/geoserver/wfs"
KML = "https://www.google.com/maps/d/kml?mid=1IkgKWP0tyeHbtZVii11NnU0tiJc3aNc&forcekml=1"
INE_BARRIOS = "https://www5.ine.gub.uy/documents/CENSO%202023/Tabulados/Personas/Cuadro_15_CAR_2023.xlsx"
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
SITE = os.path.join(HERE, "_site")
TEST = os.environ.get("TEST_DIR")  # carpeta con archivos locales para probar sin internet


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def get(url, params=None, timeout=300, stream=False):
    last = None
    for intento in range(4):
        try:
            r = requests.get(url, params=params, headers=UA, timeout=timeout, stream=stream)
            r.raise_for_status()
            return r
        except Exception as e:  # reintenta ante cortes momentáneos
            last = e
            log(f"  reintento {intento + 1} por error: {e}")
            time.sleep(10 * (intento + 1))
    raise last


def wfs(layer, props=None):
    if TEST:
        import json
        return json.load(open(os.path.join(TEST, layer.split(":")[1] + ".json"), encoding="utf-8"))
    p = {"service": "WFS", "version": "1.0.0", "request": "GetFeature", "typeName": layer,
         "outputFormat": "application/json", "srsName": "EPSG:4326"}
    if props:
        p["propertyName"] = props
    return get(WFS, p, timeout=600).json()


def fix_text(s):
    return (s or "").replace("ï¿½", "ñ").replace("�", "ñ")


def clean(s):
    return re.sub(r"\s+", " ", s or "").replace(";", ",").replace("|", ",").strip()


# ---------- geometría ----------
def to_m(coords):
    return [(x * K, y * KY) for x, y in coords]


def simplify_ring(coords, eps):
    """Simplifica un anillo (lon, lat) con tolerancia en metros."""
    if len(coords) < 4:
        return coords
    ring = Polygon(to_m(coords)).exterior.simplify(eps, preserve_topology=False)
    pts = list(ring.coords)
    if len(pts) < 4:
        pts = to_m(coords)
    return [(x / K, y / KY) for x, y in pts]


def enc_ring(coords):
    out, px, py = [], 0, 0
    for x, y in coords:
        xi, yi = round(x * 1e5), round(y * 1e5)
        out += [str(xi - px), str(yi - py)]
        px, py = xi, yi
    return " ".join(out)


def outer_rings(geom):
    if geom is None:
        return []
    if geom["type"] == "Polygon":
        return [geom["coordinates"][0]]
    if geom["type"] == "MultiPolygon":
        return [p[0] for p in geom["coordinates"]]
    return []


# ---------- 1. levantes ----------
def levantes():
    if TEST:
        txt = open(os.path.join(TEST, "levantes.csv"), encoding="utf-8").read().splitlines()
        lines = iter(txt)
    else:
        pkg = get(CKAN, {"id": LEVANTES_ID}).json()["result"]
        res = [r for r in pkg["resources"] if (r.get("format") or "").upper() == "CSV"
               and re.search(r"\d{2}-\d{4}", r.get("name") or "")]
        res.sort(key=lambda r: r.get("last_modified") or r.get("created") or "")
        url = res[-1]["url"]
        log("levantes:", res[-1]["name"].strip(), url)
        r = get(url, stream=True, timeout=900)
        r.encoding = "utf-8"
        lines = r.iter_lines(decode_unicode=True)
    rd = csv.reader(lines)
    head = next(rd)
    ix = {h.strip(): i for i, h in enumerate(head)}
    need = ["fecha_datos", "circuito", "cod_recorrido", "posicion", "cod_motivo_inactiva",
            "ult_levante", "longitud", "latitud"]
    miss = [n for n in need if n not in ix]
    if miss:
        raise RuntimeError(f"El archivo de levantes cambió de formato, faltan columnas: {miss}")
    cur, rows = None, []
    # para "levantados vs no levantados por día": contenedores activos de cada foto y levantes por día
    actd = defaultdict(int)          # (fecha de la foto, circuito) -> contenedores activos
    liftd = defaultdict(int)         # (día del levante, circuito) -> contenedores levantados
    vistos = set()
    for row in rd:
        if not row:
            continue
        f = row[ix["fecha_datos"]]
        if f != cur:  # el archivo viene ordenado por fecha: me quedo con la última foto
            cur, rows = f, []
        rows.append([row[ix[n]] for n in need])
        c = row[ix["circuito"]].strip()
        if row[ix["cod_motivo_inactiva"]].strip() in ("0", ""):
            actd[(f[:10], c)] += 1
        ult = row[ix["ult_levante"]].strip()
        if len(ult) >= 16:
            k = (row[ix["cod_recorrido"]].strip(), row[ix["posicion"]].strip(), ult[:16])
            if k not in vistos:
                vistos.add(k)
                d = ult[:10]
                if int(ult[11:13]) < 6:  # el nocturno (22 a 06) cuenta para el día en que empezó
                    d = (dt.date.fromisoformat(d) - dt.timedelta(days=1)).isoformat()
                liftd[(d, c)] += 1
    if not rows:
        raise RuntimeError("El archivo de levantes vino vacío")
    ref = dt.datetime.strptime(cur[:19], "%Y-%m-%d %H:%M:%S")
    log(f"levantes: foto del {cur} con {len(rows)} contenedores")
    out = []
    for f, circ, rec, pos, mot, ult, lon, lat in rows:
        try:
            d = (ref - dt.datetime.strptime(ult[:19], "%Y-%m-%d %H:%M:%S")).total_seconds() / 86400
            d = max(0, math.floor(d))
        except Exception:
            d = 999
        out.append(dict(c=circ.strip(), rec=rec.strip(), pos=int(float(pos)),
                        ina=(mot.strip() not in ("0", "")), d=d,
                        lon=float(lon) if lon else None, lat=float(lat) if lat else None))
    # últimos 30 días completos antes de la foto: activos (según la foto del día siguiente) y levantados
    dias = [(ref.date() - dt.timedelta(days=i)) for i in range(30, 0, -1)]
    snaps = {k[0] for k in actd}
    circs = sorted({k[1] for k in actd})
    pd = {}
    for c in circs:
        vals = []
        for d in dias:
            s = (d + dt.timedelta(days=1)).isoformat()
            if s not in snaps:  # falta la foto de ese día: se marca sin dato
                vals.append("")
                continue
            vals.append(f"{actd.get((s, c), 0)}/{liftd.get((d.isoformat(), c), 0)}")
        pd[c] = vals
    log(f"levantes por día: {len(dias)} días, {len(circs)} circuitos, {sum(1 for d in dias if (d + dt.timedelta(days=1)).isoformat() not in snaps)} días sin foto")
    return ref, out, ([d.isoformat() for d in dias], pd)


# ---------- 2. circuitos ----------
def circuitos():
    j = wfs("imm:V_DF_ZONAS_REC_TURNO_GEOM")
    feats = j["features"]
    if len(feats) < 50:
        raise RuntimeError("La capa de circuitos vino casi vacía")
    TL, circ, turno_rec = [], [], {}
    for f in feats:
        p = f["properties"]
        t = p.get("TURNO_HORARIO") or ""
        if t not in TL:
            TL.append(t)
        ti = TL.index(t)
        turno_rec[(p.get("NOMENCLATURA_CIRCUITO") or "").strip()] = ti
        rings = [enc_ring(simplify_ring(r, 10)) for r in outer_rings(f["geometry"])]
        circ.append(f"{(p.get('NOMENCLATURA_ABREVIADA') or '').strip()};{ti};{'|'.join(rings)}")
    log(f"circuitos: {len(circ)}, turnos distintos: {len(TL)}")
    return TL, circ, turno_rec


# ---------- 3. población ----------
def norm(s):
    s = unicodedata.normalize("NFKD", fix_text(str(s))).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Z0-9]+", " ", s.upper()).strip()


def pob2023():
    """Población 2023 por barrio (INE, Censo 2023, cuadro 15). Si falla, usa la copia guardada."""
    cache = os.path.join(DATA, "poblacion_barrios_2023.csv")
    try:
        if TEST:
            raw = open(os.path.join(TEST, "barrios2023.xlsx"), "rb").read()
        else:
            raw = get(INE_BARRIOS).content
        import openpyxl
        ws = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True).active
        out = {}
        for row in ws.iter_rows(values_only=True):
            if len(row) < 2:
                continue
            a, b = row[0], row[1]
            if isinstance(a, str) and isinstance(b, (int, float)) and norm(a) not in ("TOTAL", "SIN DATO DE BARRIO"):
                out[norm(a)] = float(b)
        if len(out) < 55:
            raise RuntimeError(f"el cuadro de barrios vino con {len(out)} filas")
        with open(cache, "w", encoding="utf-8") as f:
            f.write("barrio,poblacion_2023\n" + "".join(f"{k},{v:.0f}\n" for k, v in sorted(out.items())))
        return out
    except Exception as e:
        log("AVISO: no se pudo bajar la población 2023 por barrio:", e)
        if os.path.exists(cache):
            rows = open(cache, encoding="utf-8").read().splitlines()[1:]
            return {r.rsplit(",", 1)[0]: float(r.rsplit(",", 1)[1]) for r in rows if r}
        return None


def poblacion():
    j = wfs("imm:oam_zonas_censales", "the_geom,p_tot,barrio85")
    X, Y, W, B, Z = [], [], [], [], []
    bnames, barea = [], defaultdict(float)
    zones = []  # (barrio, geometría en metros) de cada zona con población
    S = 20.0
    for f in j["features"]:
        p = f["properties"]
        b = fix_text(p.get("barrio85")) or "?"
        if b not in bnames:
            bnames.append(b)
        bi = bnames.index(b)
        g = f["geometry"]
        if g is None:
            continue
        gm = shapely.transform(shape(g), lambda a: a * np.array([K, KY]))
        barea[b] += gm.area
        pop = p.get("p_tot") or 0
        if not pop:
            continue
        x0, y0, x1, y1 = gm.bounds
        xs = np.arange(math.ceil(x0 / S) * S, x1 + 1e-9, S)
        ys = np.arange(math.ceil(y0 / S) * S, y1 + 1e-9, S)
        if len(xs) and len(ys):
            gx, gy = np.meshgrid(xs, ys)
            gx, gy = gx.ravel(), gy.ravel()
            ins = shapely.contains_xy(gm, gx, gy)
            gx, gy = gx[ins], gy[ins]
        else:
            gx = gy = np.array([])
        if len(gx) == 0:
            c = gm.representative_point()
            gx, gy = np.array([c.x]), np.array([c.y])
        X.append(gx); Y.append(gy)
        W.append(np.full(len(gx), pop / len(gx)))
        B.append(np.full(len(gx), bi))
        Z.append(np.full(len(gx), len(zones)))
        zones.append((bi, gm))
    X, Y, W, B, Z = map(np.concatenate, (X, Y, W, B, Z))
    B = B.astype(int)
    Z = Z.astype(int)
    log(f"población 2011: {len(j['features'])} zonas, {len(X)} puntos, total {W.sum():.0f} hab.")
    # Ajuste al Censo 2023: cada barrio se escala para sumar su población 2023,
    # manteniendo cómo se reparte la gente dentro del barrio según 2011.
    src = "2011"
    p23 = pob2023()
    if p23:
        p11 = np.bincount(B, weights=W, minlength=len(bnames))
        tot23 = sum(p23.values())
        city = tot23 / p11.sum()
        fac = np.ones(len(bnames))
        sin = []
        for i, b in enumerate(bnames):
            v = p23.get(norm(b))
            if v is not None and p11[i] > 0:
                fac[i] = v / p11[i]
            else:
                fac[i] = city
                if p11[i] > 0:
                    sin.append(b)
        if sin:
            log("AVISO: barrios sin dato 2023 (se usa el ajuste promedio de la ciudad):", sin)
        W = W * fac[B]
        src = "2023"
        log(f"población ajustada a Censo 2023: total {W.sum():.0f} hab.")
    return X, Y, W, B, bnames, barea, src, Z, zones


# ---------- 4. Hogares Sustentables ----------
def hogares():
    if TEST:
        txt = open(os.path.join(TEST, "hogares.kml"), encoding="utf-8").read()
    else:
        r = get(KML)
        r.encoding = "utf-8"
        txt = r.text
    root = ET.fromstring(txt.encode("utf-8"))
    ns = {"k": "http://www.opengis.net/kml/2.2"}
    out = []
    for folder in root.iter("{http://www.opengis.net/kml/2.2}Folder"):
        fname = (folder.findtext("k:name", "", ns) or "").lower()
        if "munic" in fname:
            typ = "M"
        elif "isla" in fname:
            typ = "I"
        elif "intradomic" in fname:
            typ = "D"
        elif "intrapred" in fname:
            typ = "P"
        else:
            continue
        for pm in folder.findall("k:Placemark", ns):
            name = clean(pm.findtext("k:name", "", ns))
            data = {}
            for d in pm.iter("{http://www.opengis.net/kml/2.2}Data"):
                data[(d.get("name") or "").strip()] = clean(d.findtext("k:value", "", ns))
            if typ == "I":
                pt = pm.find(".//k:Point/k:coordinates", ns)
                if pt is None:
                    continue
                lon, lat = [float(v) for v in pt.text.strip().split(",")[:2]]
                out.append(";".join(["I", name, data.get("Días y horarios de funcionamiento", ""),
                                     f"{round(lon * 1e5)} {round(lat * 1e5)}"]))
                continue
            rings = []
            for c in pm.findall(".//k:Polygon/k:outerBoundaryIs//k:coordinates", ns):
                pts = [tuple(map(float, s.split(",")[:2])) for s in c.text.split()]
                rings.append(enc_ring(simplify_ring(pts, 50 if typ == "M" else 8)))
            if not rings:
                continue
            if typ == "M":
                out.append(";".join(["M", name, "|".join(rings)]))
            else:
                out.append(";".join([typ, name, data.get("Hogares", ""),
                                     data.get("Contenedores retirados de la vía pública", ""),
                                     data.get("Fecha de entrega", ""),
                                     data.get("Recolección de materiales reciclables", ""),
                                     data.get("Recolección de residuos mezclados", ""),
                                     "|".join(rings)]))
    if sum(1 for l in out if l[0] in "PD") < 50:
        raise RuntimeError("El mapa de Hogares Sustentables vino casi vacío")
    log(f"hogares: {len(out)} elementos")
    return "\n".join(out)


# ---------- armado ----------
def main():
    os.makedirs(DATA, exist_ok=True)
    os.makedirs(SITE, exist_ok=True)

    ref, conts, PD = levantes()
    TL, circ_lines, turno_rec = circuitos()

    # Hogares: si falla, se usa el último guardado
    try:
        H = hogares()
        open(os.path.join(DATA, "H.txt"), "w", encoding="utf-8").write(H)
    except Exception as e:
        log("AVISO: no se pudo actualizar Hogares Sustentables, uso el último guardado:", e)
        H = open(os.path.join(DATA, "H.txt"), encoding="utf-8").read() if os.path.exists(os.path.join(DATA, "H.txt")) else ""

    X, Y, W, Bz, bnames, barea, psrc, Zi, zones = poblacion()

    withc = [o for o in conts if o["lon"] is not None and o["lat"] is not None]
    nocoord = len(conts) - len(withc)
    act = np.array([[o["lon"] * K, o["lat"] * KY] for o in withc if not o["ina"]])
    tree = cKDTree(act)
    pts = np.column_stack([X, Y])
    cov = {}
    for R in (25, 50):
        dist, _ = tree.query(pts, k=1, distance_upper_bound=R)
        cov[R] = np.isfinite(dist)
        log(f"cobertura radio {R} m: {W[cov[R]].sum() / W.sum() * 100:.1f}%")

    # barrio de cada contenedor = barrio del punto de población más cercano
    ptree = cKDTree(pts)
    _, near = ptree.query(np.array([[o["lon"] * K, o["lat"] * KY] for o in withc]))
    for o, n in zip(withc, near):
        o["b"] = int(Bz[n])

    # contenedores codificados
    byc = defaultdict(list)
    for o in withc:
        byc[o["c"]].append(o)
    CC, Xs, Ys, Ds, Ms, GAP = [], [], [], [], [], []
    px = py = 0
    idx = 0
    for c in sorted(byc):
        arr = sorted(byc[c], key=lambda o: o["pos"])
        t = turno_rec.get(arr[0]["rec"], -1)
        CC.append(f"{c}:{t}:{len(arr)}")
        prev = 0
        for o in arr:
            x = round((o["lon"] + 56.5) * K / 3)
            y = round((o["lat"] + 35) * KY / 3)
            Xs.append(x - px); Ys.append(y - py)
            px, py = x, y
            Ds.append(min(o["d"], 99))
            Ms.append("1" if o["ina"] else "0")
            if o["pos"] != prev + 1:
                GAP.append(f"{idx}:{o['pos']}")
            prev = o["pos"]
            idx += 1

    # grilla de 250 m
    ci = np.floor(X / 250).astype(np.int64)
    cj = np.floor(Y / 250).astype(np.int64)
    cells = defaultdict(lambda: [0.0, 0.0, 0.0])
    for i, j, w, c50, c25 in zip(ci, cj, W, cov[50], cov[25]):
        a = cells[(i, j)]
        a[0] += w
        if c50:
            a[1] += w
        if c25:
            a[2] += w
    keys = sorted((k for k, v in cells.items() if v[0] >= 1), key=lambda k: (k[1], k[0]))
    GI, GJ, GP, GC, GC25 = [], [], [], [], []
    pi = pj = 0
    for i, j in keys:
        p, c50, c25 = cells[(i, j)]
        GJ.append(j - pj)
        if j != pj:
            pi = 0
        GI.append(i - pi)
        pi, pj = i, j
        GP.append(round(p / 10))
        GC.append(round(c50 / p * 20))
        GC25.append(round(c25 / p * 20))

    # barrios
    bp = np.bincount(Bz, weights=W, minlength=len(bnames))
    b50 = np.bincount(Bz, weights=W * cov[50], minlength=len(bnames))
    b25 = np.bincount(Bz, weights=W * cov[25], minlength=len(bnames))
    bn = defaultdict(lambda: [0, 0, 0])
    for o in withc:
        a = bn[o["b"]]
        a[0] += 1
        if o["ina"]:
            a[1] += 1
        elif o["d"] > 3:
            a[2] += 1
    order = sorted(range(len(bnames)), key=lambda i: bnames[i])
    BL = [f"{bnames[i]}:{round(bp[i])}:{round(b50[i])}:{barea[bnames[i]] / 1e6:.2f}:"
          f"{bn[i][0]}:{bn[i][1]}:{bn[i][2]}:{round(b25[i])}" for i in order]

    A = "\n".join([
        f"REF {ref:%Y-%m-%d %H:%M} NOCOORD {nocoord} POB {psrc}",
        "##TL", *TL,
        "##CIRC", *circ_lines,
        "##CC", ",".join(CC),
        "##X", ",".join(map(str, Xs)),
        "##Y", ",".join(map(str, Ys)),
        "##D", ",".join(map(str, Ds)),
        "##M", "".join(Ms),
        "##GAP", ",".join(GAP),
        "##GI", ",".join(map(str, GI)),
        "##GJ", ",".join(map(str, GJ)),
        "##GP", ",".join(map(str, GP)),
        "##GC", ",".join(map(str, GC)),
        "##GC25", ",".join(map(str, GC25)),
        "##B", *BL,
        "##PD", ",".join(PD[0]), *[f"{c}:{','.join(v)}" for c, v in sorted(PD[1].items())],
    ])
    open(os.path.join(DATA, "A.txt"), "w", encoding="utf-8").write(A)

    tpl = open(os.path.join(HERE, "template.html"), encoding="utf-8").read()
    safe = lambda s: s.replace("</", "<\\/")
    html = tpl.replace("__DATA_A__", safe(A)).replace("__DATA_H__", safe(H))
    open(os.path.join(SITE, "index.html"), "w", encoding="utf-8").write(html)

    # manzanas (zonas censales) con población 2023 estimada y población dentro de los halos
    zp = np.bincount(Zi, weights=W, minlength=len(zones))
    z25 = np.bincount(Zi, weights=W * cov[25], minlength=len(zones))
    z50 = np.bincount(Zi, weights=W * cov[50], minlength=len(zones))
    lines = ["MZ 1", "|".join(bnames)]
    for zi, (bi, gm) in enumerate(zones):
        if zp[zi] < 0.5:
            continue
        polys = list(gm.geoms) if gm.geom_type == "MultiPolygon" else [gm]
        rings = []
        for pg in polys:
            ext = pg.exterior.simplify(2.5, preserve_topology=False)
            pts = [(round(x), round(y)) for x, y in ext.coords]
            if len(pts) < 4:
                pts = [(round(x), round(y)) for x, y in pg.exterior.coords]
            if len(pts) < 4:
                continue
            pts = pts[:-1]  # sin repetir el primer punto
            out = [str(pts[0][0]), str(pts[0][1])]
            for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                out += [str(bx - ax), str(by - ay)]
            rings.append(" ".join(out))
        if rings:
            lines.append(f"{bi};{round(zp[zi])};{round(z25[zi])};{round(z50[zi])};{round(gm.area)};{'|'.join(rings)}")
    open(os.path.join(SITE, "manzanas.txt"), "w", encoding="utf-8").write("\n".join(lines))
    log(f"manzanas: {len(lines) - 2} con población, archivo de {sum(map(len, lines)) // 1024} KB")
    log(f"listo: {len(withc)} contenedores con ubicación, {nocoord} sin ubicación, página de {len(html) // 1024} KB")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("ERROR:", e)
        raise
