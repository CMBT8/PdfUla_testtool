#!/usr/bin/env python3
"""
DB-InfraGO-Infrastrukturdaten (GeoPackage-ZIP, Mobilithek/GovData, CC BY 4.0) in das Datenpaket der App umwandeln.

Aufruf: python3 -I umwandeln.py <Infrastrukturdaten.gpkg.zip | Modul 1.gpkg> <Zielordner>
Ergebnis: <Zielordner>/index.json (Datenstand, Kennung) und <Zielordner>/netz-<kennung>.json

Nur Standardbibliothek (läuft so auf GitHub Actions). Inhalt je Streckennummer:
  - Linie in km-Reihenfolge: Streckenachse (eingleisige Stücke) und Richtungsgleis (zweigleisige Stücke),
    Lücken mit dem Gegenrichtungsgleis gefüllt. Je Stück km von/bis und Koordinaten (WGS84, 1e-5°, Deltas).
  - Betriebsstellen mit km-Lage und Koordinate.
Die Daten werden dabei gefiltert und vereinfacht (Hinweis „aufbereitet“ in der App).
"""
import hashlib
import json
import math
import os
import sqlite3
import struct
import sys
import tempfile
import zipfile
from datetime import datetime, timezone

VEREINFACHEN_M = 1.5

# ---------- UTM 32N (EPSG:25832, ETRS89 ≈ WGS84) → geographisch, Krüger-Reihe ----------
_A = 6378137.0
_F = 1 / 298.257222101
_N = _F / (2 - _F)
_AA = _A / (1 + _N) * (1 + _N**2 / 4 + _N**4 / 64)
_BETA = [
    _N / 2 - 2 * _N**2 / 3 + 37 * _N**3 / 96 - _N**4 / 360,
    _N**2 / 48 + _N**3 / 15 - 437 * _N**4 / 1440,
    17 * _N**3 / 480 - 37 * _N**4 / 840,
    4397 * _N**4 / 161280,
]
_DELTA = [
    2 * _N - 2 * _N**2 / 3 - 2 * _N**3 + 116 * _N**4 / 45,
    7 * _N**2 / 3 - 8 * _N**3 / 5 - 227 * _N**4 / 45,
    56 * _N**3 / 15 - 136 * _N**4 / 35,
    4279 * _N**4 / 630,
]
_K0 = 0.9996
_LON0 = math.radians(9)


def utm_zu_wgs(e, n):
    xi = n / (_K0 * _AA)
    eta = (e - 500000) / (_K0 * _AA)
    xi2, eta2 = xi, eta
    for j, b in enumerate(_BETA, 1):
        xi2 -= b * math.sin(2 * j * xi) * math.cosh(2 * j * eta)
        eta2 -= b * math.cos(2 * j * xi) * math.sinh(2 * j * eta)
    chi = math.asin(math.sin(xi2) / math.cosh(eta2))
    lat = chi + sum(d * math.sin(2 * j * chi) for j, d in enumerate(_DELTA, 1))
    lon = _LON0 + math.atan2(math.sinh(eta2), math.cos(xi2))
    return math.degrees(lat), math.degrees(lon)


# ---------- GeoPackage-Geometrie ----------
def linien_aus_gpkg(blob):
    """Liste von Linien [(x, y), …] aus einem GeoPackage-Geometrie-Blob (LineString/Multi*/Compound)."""
    if not blob or blob[:2] != b"GP":
        return []
    flags = blob[3]
    env = (flags >> 1) & 7
    off = 8 + {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}.get(env, 0)
    linien = []

    def lies(o):
        bo = "<" if blob[o] == 1 else ">"
        typ = struct.unpack_from(bo + "I", blob, o + 1)[0]
        o += 5
        dim = 2
        basis = typ % 1000
        if typ >= 1000:
            dim = {1: 3, 2: 3, 3: 4}[typ // 1000]
        elif typ & 0x80000000 or typ & 0x40000000:
            dim = 2 + bool(typ & 0x80000000) + bool(typ & 0x40000000)
            basis = typ & 0xFFFF
        if basis == 2:  # LineString
            n = struct.unpack_from(bo + "I", blob, o)[0]
            o += 4
            pkt = []
            for _ in range(n):
                x, y = struct.unpack_from(bo + "dd", blob, o)
                pkt.append((x, y))
                o += 8 * dim
            linien.append(pkt)
            return o
        if basis in (5, 9, 11):  # MultiLineString, CompoundCurve, MultiCurve
            n = struct.unpack_from(bo + "I", blob, o)[0]
            o += 4
            for _ in range(n):
                o = lies(o)
            return o
        raise ValueError(f"Geometrietyp {typ} nicht unterstützt")

    lies(off)
    return linien


def vereinfache(pkt, tol):
    """Douglas-Peucker (planar, Meter)."""
    if len(pkt) < 3:
        return pkt
    behalten = [False] * len(pkt)
    behalten[0] = behalten[-1] = True
    stapel = [(0, len(pkt) - 1)]
    while stapel:
        a, b = stapel.pop()
        (x1, y1), (x2, y2) = pkt[a], pkt[b]
        dx, dy = x2 - x1, y2 - y1
        l2 = dx * dx + dy * dy
        best, idx = 0.0, -1
        for i in range(a + 1, b):
            x, y = pkt[i]
            if l2 == 0:
                d = math.hypot(x - x1, y - y1)
            else:
                t = max(0, min(1, ((x - x1) * dx + (y - y1) * dy) / l2))
                d = math.hypot(x - x1 - t * dx, y - y1 - t * dy)
            if d > best:
                best, idx = d, i
        if best > tol and idx > 0:
            behalten[idx] = True
            stapel += [(a, idx), (idx, b)]
    return [p for p, k in zip(pkt, behalten) if k]


def verbinde(linien):
    """Teillinien eines Stücks zu einer Linie verketten (Enden aneinander, notfalls umdrehen)."""
    linien = [l for l in linien if len(l) >= 2]
    if not linien:
        return []
    erg = list(linien.pop(0))
    while linien:
        def d(p, q):
            return math.hypot(p[0] - q[0], p[1] - q[1])
        best = None
        for i, l in enumerate(linien):
            for umdrehen in (False, True):
                ll = l[::-1] if umdrehen else l
                for vorne in (False, True):
                    abst = d(erg[0], ll[-1]) if vorne else d(erg[-1], ll[0])
                    if best is None or abst < best[0]:
                        best = (abst, i, ll, vorne)
        _, i, ll, vorne = best
        linien.pop(i)
        erg = list(ll) + erg if vorne else erg + list(ll)
    return erg


def richte_aus(teile, bst):
    """
    Stücke so umdrehen, dass jedes vom km „von“ zum km „bis“ läuft (die Richtung der Geometrie ist in den
    Daten nicht festgelegt): am Nachbarstück ausrichten, ein einzelnes Stück an den Betriebsstellen.
    """
    def d(p, q):
        return math.hypot(p[0] - q[0], p[1] - q[1])

    for i, (s, linie) in enumerate(teile):
        if i + 1 < len(teile):
            nl = teile[i + 1][1]
            ende = min(d(linie[-1], nl[0]), d(linie[-1], nl[-1]))
            anfang = min(d(linie[0], nl[0]), d(linie[0], nl[-1]))
            if anfang < ende:
                linie.reverse()
        elif i > 0:
            vl = teile[i - 1][1]
            if d(linie[-1], vl[-1]) < d(linie[0], vl[-1]):
                linie.reverse()
        else:
            # einzelnes Stück: Betriebsstelle mit kleinstem und größtem km im Bereich
            lo, hi = min(s["von"], s["bis"]), max(s["von"], s["bis"])
            im = sorted(b for b in bst if lo - 0.05 <= b[0] <= hi + 0.05)
            if len(im) >= 2 and im[-1][0] - im[0][0] > 0.2:
                a, b = (im[0][1], im[0][2]), (im[-1][1], im[-1][2])
                vorwaerts = d(linie[0], a) + d(linie[-1], b)
                rueckwaerts = d(linie[0], b) + d(linie[-1], a)
                if (rueckwaerts < vorwaerts) == (s["von"] <= s["bis"]):
                    linie.reverse()


def km_wert(km, m):
    return round((km or 0) + (m or 0) / 1000, 4)


def kodiere(pkt_wgs):
    """[lat, lon]-Liste → flache Ganzzahl-Deltas (1e-5°)."""
    aus, plat, plon = [], 0, 0
    for lat, lon in pkt_wgs:
        a, b = round(lat * 1e5), round(lon * 1e5)
        aus += [a - plat, b - plon]
        plat, plon = a, b
    return aus


def oeffne(pfad):
    if pfad.lower().endswith(".zip"):
        z = zipfile.ZipFile(pfad)
        namen = [n for n in z.namelist() if n.lower().endswith(".gpkg")]
        if not namen:
            sys.exit("Keine .gpkg-Datei im ZIP gefunden.")
        tmp = tempfile.mkdtemp()
        ziel = os.path.join(tmp, "daten.gpkg")
        with z.open(namen[0]) as q, open(ziel, "wb") as f:
            while True:
                b = q.read(1 << 20)
                if not b:
                    break
                f.write(b)
        return ziel
    return pfad


def tabelle(c, teil):
    for (n,) in c.execute("select table_name from gpkg_contents"):
        if teil.lower() in n.lower():
            return n
    sys.exit(f"Ebene „{teil}“ nicht gefunden.")


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    gpkg, ziel = oeffne(sys.argv[1]), sys.argv[2]
    c = sqlite3.connect(f"file:{gpkg}?mode=ro", uri=True)
    t_netz = tabelle(c, "Streckennetz")
    t_bst = tabelle(c, "Betriebsstellen")
    stand = c.execute("select max(last_change) from gpkg_contents").fetchone()[0] or ""
    srs = c.execute("select srs_id from gpkg_contents where table_name=?", (t_netz,)).fetchone()[0]
    if srs != 25832:
        sys.exit(f"Unerwartetes Koordinatensystem {srs} (erwartet 25832).")

    # --- Streckenstücke je Nummer ---
    stuecke = {}
    namen = {}
    for nr, richtung, kvk, kvm, kbk, kbm, kvi, kbi, name, geom in c.execute(
        f'select Streckennummer, Richtung, km_von_km, km_von_m, km_bis_km, km_bis_m, km_von_i, km_bis_i, '
        f'Streckenkurzname, geom from "{t_netz}"'
    ):
        if kvi is None or kbi is None:
            continue
        nr = str(nr)
        namen.setdefault(nr, name)
        stuecke.setdefault(nr, []).append(
            {"r": richtung, "von": km_wert(kvk, kvm), "bis": km_wert(kbk, kbm), "vi": kvi, "bi": kbi, "g": geom}
        )

    # Betriebsstellen in UTM (zum Ausrichten einzelner Stücke)
    bst_utm = {}
    for nr, kk, km_, x, y in c.execute(
        f'select Streckennummer, km_lage_km, km_lage_m, "UTM Rechtswert (EPSG 25832)", "UTM Hochwert (EPSG 25832)" from "{t_bst}"'
    ):
        if kk is not None and x is not None:
            bst_utm.setdefault(str(nr), []).append((km_wert(kk, km_), x, y))

    strecken = {}
    for nr, liste in stuecke.items():
        # Vorrang: Streckenachse, dann Richtungsgleis; Gegenrichtungsgleis nur für Lücken
        rang = {"Streckenachse": 0, "Richtungsgleis": 1, "Gegenrichtungsgleis": 2}
        liste.sort(key=lambda s: (s["vi"], rang.get(s["r"], 3)))
        gewaehlt = []
        abgedeckt = []  # (vi, bi)

        def frei(s):
            lo, hi = min(s["vi"], s["bi"]), max(s["vi"], s["bi"])
            return all(hi <= a or lo >= b for a, b in abgedeckt)

        for stufe in (0, 1, 2):
            for s in liste:
                if rang.get(s["r"], 3) == stufe and frei(s):
                    gewaehlt.append(s)
                    abgedeckt.append((min(s["vi"], s["bi"]), max(s["vi"], s["bi"])))
        gewaehlt.sort(key=lambda s: s["vi"])
        teile = []
        for s in gewaehlt:
            linie = verbinde(linien_aus_gpkg(s["g"]))
            if len(linie) >= 2:
                teile.append((s, linie))
        richte_aus(teile, bst_utm.get(nr, []))
        seg = []
        for s, linie in teile:
            linie = vereinfache(linie, VEREINFACHEN_M)
            wgs = [utm_zu_wgs(x, y) for x, y in linie]
            seg.append([s["von"], s["bis"], kodiere(wgs)])
        if seg:
            strecken[nr] = {"name": namen.get(nr) or "", "seg": seg, "bst": []}

    # --- Betriebsstellen ---
    for nr, bez, kz, art, kk, km_, lon, lat in c.execute(
        f'select Streckennummer, Bezeichnung, "Kürzel", Art, km_lage_km, km_lage_m, '
        f'"Geographische Länge (EPSG 4326)", "Geographische Breite (EPSG 4326)" from "{t_bst}"'
    ):
        nr = str(nr)
        if nr not in strecken or kk is None or lat is None or not bez:
            continue
        strecken[nr]["bst"].append([bez, kz or "", art or "", km_wert(kk, km_), round(lat, 6), round(lon, 6)])
    for s in strecken.values():
        s["bst"].sort(key=lambda b: b[3])

    netz = {
        "quelle": "Infrastrukturdaten der DB InfraGO AG (Mobilithek/GovData), Lizenz CC BY 4.0; aufbereitet (gefiltert, vereinfacht, umgerechnet)",
        "stand": stand,
        "strecken": strecken,
    }
    text = json.dumps(netz, ensure_ascii=False, separators=(",", ":"))
    kennung = hashlib.sha256(text.encode()).hexdigest()[:12]
    os.makedirs(ziel, exist_ok=True)
    for f in os.listdir(ziel):
        if f.startswith("netz-") and f.endswith(".json"):
            os.remove(os.path.join(ziel, f))
    datei = f"netz-{kennung}.json"
    with open(os.path.join(ziel, datei), "w", encoding="utf-8") as f:
        f.write(text)
    index = {
        "stand": stand,
        "kennung": kennung,
        "datei": datei,
        "bytes": len(text.encode()),
        "strecken": len(strecken),
        "erzeugt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with open(os.path.join(ziel, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=1)
    print(json.dumps(index, ensure_ascii=False))


if __name__ == "__main__":
    main()
