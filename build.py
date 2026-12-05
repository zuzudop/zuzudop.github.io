#!/usr/bin/env python3
"""
Walking Munich – Build-Skript

Liest alle *.gpx-Dateien aus einem Ordner (Standard: ../Walking relativ zu
diesem Skript), fasst die Track-Segmente pro Tag zu Spaziergängen zusammen,
vereinfacht die Linien und schreibt eine kompakte data.json für index.html.

Nur Python-Standardbibliothek (ab Python 3.9).

Aufruf:
    python build.py                      # liest ../Walking, schreibt ./data.json
    python build.py PFAD/ZU/GPX -o data.json --tol 3
"""
import argparse
import hashlib
import json
import math
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Berlin")
except Exception:  # zoneinfo/tzdata fehlt (z. B. Windows ohne tzdata)
    TZ = None

R = 6371008.8


def local(dt):
    if TZ is not None:
        return dt.astimezone(TZ)
    # Fallback: grobe MEZ/MESZ-Regel
    y = dt.year
    def last_sun(m):
        d = datetime(y, m, 31, 1, tzinfo=timezone.utc)
        return d.replace(day=31 - (d.weekday() + 1) % 7)
    off = 2 if last_sun(3) <= dt < last_sun(10) else 1
    from datetime import timedelta
    return (dt + timedelta(hours=off)).replace(tzinfo=None)


def tag(el):
    return el.tag.rsplit("}", 1)[-1]


def parse_time(s):
    s = s.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        dt = datetime.fromisoformat(s[:19]).replace(tzinfo=timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# WGS84-Ellipsoid (wie GPS und OSM)
WGS_A, WGS_E2 = 6378137.0, 0.00669437999014


def m_per_deg(lat):
    """Meter je Grad Länge (x) und Breite (y) auf dem WGS84-Ellipsoid bei der geogr. Breite lat.

    In München (48,1°) ist ein Breitengrad 111,19 km lang – nicht 110,57 km wie am Äquator."""
    s = math.sin(math.radians(lat))
    w = 1 - WGS_E2 * s * s
    k = math.pi / 180 * WGS_A
    return k * math.cos(math.radians(lat)) / math.sqrt(w), k * (1 - WGS_E2) / w ** 1.5


def hav(a, b):
    """Abstand zweier Punkte in m (Ellipsoid, lokal eben – genau für die kurzen Wegstücke hier)."""
    mx, my = m_per_deg((a[0] + b[0]) / 2)
    return math.hypot((b[1] - a[1]) * mx, (b[0] - a[0]) * my)


def simplify(pts, tol):
    """Douglas-Peucker in lokaler Meter-Projektion (iterativ)."""
    return [pts[i] for i in simplify_idx(pts, tol)]


def simplify_idx(pts, tol):
    """Wie simplify, liefert aber die Indizes der behaltenen Punkte."""
    if len(pts) < 3 or tol <= 0:
        return list(range(len(pts)))
    mx, my = m_per_deg(pts[0][0])
    xy = [(p[1] * mx, p[0] * my) for p in pts]
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        i, j = stack.pop()
        ax, ay = xy[i]
        bx, by = xy[j]
        dx, dy = bx - ax, by - ay
        L2 = dx * dx + dy * dy
        best, idx = -1.0, -1
        for m in range(i + 1, j):
            px, py = xy[m]
            if L2 == 0:
                d = math.hypot(px - ax, py - ay)
            else:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
                d = math.hypot(px - ax - t * dx, py - ay - t * dy)
            if d > best:
                best, idx = d, m
        if best > tol:
            keep[idx] = True
            stack.append((i, idx))
            stack.append((idx, j))
    return [i for i, f in enumerate(keep) if f]


def decode(txt, prec=5):
    """Encoded Polyline → Liste (lat, lon)."""
    out, i, la, lo, f = [], 0, 0, 0, 10 ** prec
    while i < len(txt):
        vals = []
        for _ in range(2):
            sh = res = 0
            while True:
                b = ord(txt[i]) - 63; i += 1
                res |= (b & 0x1f) << sh; sh += 5
                if b < 0x20:
                    break
            vals.append(~(res >> 1) if res & 1 else res >> 1)
        la += vals[0]; lo += vals[1]
        out.append((la / f, lo / f))
    return out


class Stadtgrenze:
    """Punkt-in-Fläche für die Stadtgrenze (grenze.json von osm_analyse.py).

    Exakter Strahltest; damit er schnell bleibt, sind die Kanten nach 20-m-Streifen
    (Nord-Süd) vorsortiert – ein Punkt prüft nur die Kanten seines Streifens."""
    BAND = 20.0

    def __init__(self, path):
        g = json.loads(Path(path).read_text(encoding="utf-8"))
        self.name = g.get("name", "")
        self.kx, self.ky = m_per_deg(48.14)
        self.bands = defaultdict(list)
        for r in g["rings"]:
            pts = [(lo * self.kx, la * self.ky) for la, lo in decode(r)]
            for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]):
                if y1 == y2:
                    continue
                for b in range(int(min(y1, y2) // self.BAND), int(max(y1, y2) // self.BAND) + 1):
                    self.bands[b].append((x1, y1, x2, y2))

    def inside_xy(self, x, y):
        c = False
        for x1, y1, x2, y2 in self.bands.get(int(y // self.BAND), ()):
            if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
                c = not c
        return c

    def inside(self, la, lo):
        return self.inside_xy(lo * self.kx, la * self.ky)


def encode(pts, prec=5):
    """Google Encoded Polyline."""
    f = 10 ** prec
    out, plat, plon = [], 0, 0
    for lat, lon in pts:
        ilat, ilon = round(lat * f), round(lon * f)
        for v in (ilat - plat, ilon - plon):
            v = ~(v << 1) if v < 0 else (v << 1)
            while v >= 0x20:
                out.append(chr((0x20 | (v & 0x1F)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        plat, plon = ilat, ilon
    return "".join(out)


def read_segments(path):
    """Liefert (name, [(lat, lon, time|None), ...]) je trkseg/rte."""
    root = ET.parse(path).getroot()
    for trk in root.iter():
        t = tag(trk)
        if t not in ("trk", "rte"):
            continue
        name = None
        for c in trk:
            if tag(c) == "name" and c.text:
                name = c.text.strip()
        groups = [c for c in trk if tag(c) == "trkseg"] if t == "trk" else [trk]
        for seg in groups:
            pts = []
            for p in seg:
                if tag(p) not in ("trkpt", "rtept"):
                    continue
                tm = None
                for c in p:
                    if tag(c) == "time" and c.text:
                        try:
                            tm = parse_time(c.text)
                        except ValueError:
                            pass
                pts.append((float(p.get("lat")), float(p.get("lon")), tm))
            if len(pts) >= 2:
                yield name, pts


def repeats(order, day_pts, tol=3.0, step=2.0, grenze=None):
    """Wiederholte Begehungen erkennen.

    Läuft die Tage chronologisch durch und tastet jeden Weg alle `step` Meter
    ab. Ein Abtastpunkt, der höchstens `tol` Meter neben einem schon gegangenen
    Weg liegt, gilt als Wiederholung – auch am selben Tag, z. B. in eine
    Sackgasse hinein und wieder heraus.

    Damit die eigene Spur der letzten Meter nicht als Wiederholung zählt (die
    Abtastpunkte liegen nur `step` m auseinander), wird ein Punkt desselben
    Tags nur dann als „schon gegangen“ gewertet, wenn der Weg seitdem deutlich
    länger ist als die Luftlinie dorthin (Umkehr, Runde). Beim Geradeaus- oder
    Um-die-Ecke-Gehen sind beide fast gleich. An einem Wendepunkt bleiben so
    nur etwa `tol` m unerkannt.

    Gezählt wird nur innerhalb der Stadtgrenze (`grenze`); Stücke außerhalb
    werden übersprungen.

    Jede Begehung zählt, also auch mehrere am selben Tag. Liefert pro Tag die
    neuen Kilometer, die Netzlänge ohne Wiederholungen (jedes Wegstück nur
    einmal) und Linien der mehrfach gegangenen Abschnitte, gruppiert nach
    Anzahl der Begehungen. Dazu je Stück (id der Punktliste) und Kante, wie
    viele Meter davon neu sind und wie lang sie ist – außerhalb der Stadt
    zählt als neu, damit es auf der Karte „Jahr“ erscheint.
    """
    KX, KY = m_per_deg(48.14)
    near = 2 * tol           # Umweg gegenüber Luftlinie, ab dem es eine Umkehr ist
    again = 2 * tol + step   # so weit gegangen ohne Berührung = neue Begehung
    grid = {}
    nx, ny, nday, ncum, cnt, last, lastc, nl = [], [], [], [], [], [], [], []
    gcum = 0.0         # über alle Tage durchlaufende Wegstrecke
    runs = []          # Folgen neu angelegter Knoten (für die Karte)
    new_km = {}
    vis, netz = {}, {}   # je Tag: Strecke nach „wievielte Begehung“; Netz bis dahin nach Anzahl Begehungen
    kb = defaultdict(float)   # laufend: Netzlänge (m) nach Anzahl Begehungen
    edge_new = {}             # id(Punktliste) → [(neu m, Länge m) je Kante]
    cap = lambda c: min(c, 4)  # 4 = 4× und öfter
    for di, d in enumerate(order):
        new_m, cum = 0.0, 0.0
        vday = defaultdict(float)
        for pts in day_pts[d]:
            xy = [(p[1] * KX, p[0] * KY) for p in pts]
            run = []
            en = edge_new[id(pts)] = []
            for (x1, y1), (x2, y2) in zip(xy, xy[1:]):
                L = math.hypot(x2 - x1, y2 - y1)
                n = max(1, int(L / step))
                e_new = 0.0
                for kk in range(n):
                    t = kk / n
                    x, y, l = x1 + t * (x2 - x1), y1 + t * (y2 - y1), L / n
                    cum += l
                    gcum += l
                    if grenze and not grenze.inside_xy(x, y):   # außerhalb der Stadt: nicht zählen
                        e_new += l
                        if len(run) > 1:
                            runs.append(run)
                        run = []
                        continue
                    cx, cy = int(x // tol), int(y // tol)
                    best, bd = -1, tol * tol
                    for i in (cx - 1, cx, cx + 1):
                        for j in (cy - 1, cy, cy + 1):
                            for m in grid.get((i, j), ()):
                                dd = (nx[m] - x) ** 2 + (ny[m] - y) ** 2
                                if dd > bd:
                                    continue
                                # eigene frische Spur (Weg ≈ Luftlinie) überspringen
                                if nday[m] == di and cum - ncum[m] - math.sqrt(dd) < near:
                                    continue
                                best, bd = m, dd
                    if best >= 0:
                        # neue Begehung: anderer Tag oder seit der letzten
                        # Berührung mehr als `again` m gegangen (Sackgasse
                        # hin und zurück, Runde zweimal …); Berührungen
                        # direkt hintereinander gehören zur selben Begehung
                        if last[best] != di or gcum - lastc[best] > again:
                            kb[cnt[best]] -= nl[best]
                            cnt[best] += 1
                            kb[cnt[best]] += nl[best]
                        vday[cap(cnt[best])] += l
                        last[best] = di
                        lastc[best] = gcum
                        if len(run) > 1:
                            runs.append(run)
                        run = []
                    else:
                        new_m += l
                        e_new += l
                        vday[1] += l
                        kb[1] += l
                        m = len(nx)
                        nx.append(x); ny.append(y); nday.append(di); ncum.append(cum)
                        cnt.append(1); last.append(di); lastc.append(gcum); nl.append(l)
                        grid.setdefault((cx, cy), []).append(m)
                        run.append(m)
                en.append((e_new, L))
            if len(run) > 1:
                runs.append(run)
        new_km[d] = new_m / 1000
        vis[d] = {str(c): round(v / 1000, 2) for c, v in sorted(vday.items()) if v >= 5}
        nz = defaultdict(float)
        for c, v in kb.items():
            nz[cap(c)] += v
        netz[d] = {str(c): round(v / 1000, 2) for c, v in sorted(nz.items()) if v >= 5}
    # Linien der mehrfach gegangenen Abschnitte, getrennt nach Häufigkeit
    freq = defaultdict(list)
    for run in runs:
        cur, seg = None, []
        for m in run:
            c = min(cnt[m], 5)
            if c != cur and seg:
                if cur > 1 and len(seg) > 1:
                    freq[cur].append(seg)
                seg = seg[-1:]
            cur = c
            seg.append((ny[m] / KY, nx[m] / KX))
        if cur and cur > 1 and len(seg) > 1:
            freq[cur].append(seg)
    km_by = defaultdict(float)
    for c, l in zip(cnt, nl):
        km_by[c] += l / 1000
    unique = sum(new_km.values())
    return new_km, unique, freq, dict(km_by), vis, netz, edge_new


def neue_kanten(idx, en):
    """Kanten der vereinfachten Linie (zwischen den behaltenen Punkten idx), die
    überwiegend neu sind: 1 = alle, 0 = keine, sonst die Lauflängen abwechselnd
    neu/nicht neu (beginnend mit neu, ggf. 0) als Zeichenkette – jede Zahl wie
    in Encoded Polylines ohne Vorzeichen kodiert."""
    flags = []
    for a, b in zip(idx, idx[1:]):
        nw = sum(x[0] for x in en[a:b]); tot = sum(x[1] for x in en[a:b])
        flags.append(tot <= 0 or nw >= tot / 2)
    if all(flags):
        return 1
    if not any(flags):
        return 0
    runs, cur, n = [], True, 0
    for f in flags:
        if f == cur:
            n += 1
        else:
            runs.append(n); cur, n = f, 1
    runs.append(n)
    out = []
    for v in runs:
        while v >= 0x20:
            out.append(chr((0x20 | (v & 0x1F)) + 63))
            v >>= 5
        out.append(chr(v + 63))
    return "".join(out)


def main():
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src", nargs="?", default=str(here.parent / "Walking"), help="Ordner mit GPX-Dateien")
    ap.add_argument("-o", "--out", default=str(here / "data.json"))
    ap.add_argument("--tol", type=float, default=3.0, help="Vereinfachungs-Toleranz in Metern (Standard 3)")
    ap.add_argument("--rep-tol", type=float, default=0.5,
                    help="Vereinfachung der Wie-oft-Linien in Metern (Standard 0,5) – klein halten, sonst schneiden sie Ecken ab und enden neben dem Weg")
    ap.add_argument("--rep", type=float, default=3.0, help="Abstand in Metern, ab dem ein Weg als erneut gegangen gilt (Standard 3)")
    ap.add_argument("--grenze", default=str(here / "grenze.json"),
                    help="Stadtgrenze (von osm_analyse.py); gezählt wird nur, was innerhalb liegt – außerhalb nur auf der Karte")
    a = ap.parse_args()

    src = Path(a.src)
    files = sorted(src.rglob("*.gpx")) if src.is_dir() else [src]
    if not files:
        sys.exit(f"Keine GPX-Dateien in {src} gefunden.")

    # 1) Segmente einlesen, Duplikate verwerfen
    seen, raw = set(), []
    n_in = n_dup = 0
    for f in files:
        print(f"lese {f.name} …", file=sys.stderr)
        for name, pts in read_segments(f):
            n_in += 1
            h = hashlib.md5("".join(f"{p[0]:.6f},{p[1]:.6f};" for p in pts).encode()).hexdigest()
            if h in seen:
                n_dup += 1
                continue
            seen.add(h)
            raw.append((pts, f.name))

    # 2) Segmente mit Zeitstempeln nach Tag aufteilen. Punkte ohne Zeit (in
    #    JOSM eingefügt) erben den Tag des vorherigen Punkts mit Zeit, am
    #    Anfang den des ersten. Segmente, die in JOSM aus Aufzeichnungen
    #    mehrerer Tage zusammengefügt wurden, werden so wieder getrennt.
    pieces, untimed = [], []
    for pts, src in raw:
        days = [local(p[2]).strftime("%Y-%m-%d") if p[2] else None for p in pts]
        if not any(days):
            untimed.append((pts, src))
            continue
        cur = next(d for d in days if d)
        lab = []
        for d in days:
            cur = d or cur
            lab.append(cur)
        # Läufe bilden; kurze fremde Einsprengsel (< 5 Punkte, z. B. in JOSM
        # mit einem anderen Weg verschmolzene Knoten) dem Umfeld zuschlagen
        runs = []
        for i, d in enumerate(lab):
            if runs and runs[-1][0] == d:
                runs[-1][2] = i + 1
            else:
                runs.append([d, i, i + 1])
        for k, (d, i, j) in enumerate(runs):
            if j - i < 5 and len(runs) > 1:
                nb = [runs[x][0] for x in (k - 1, k + 1) if 0 <= x < len(runs) and runs[x][2] - runs[x][1] >= 5]
                if nb and all(n == nb[0] for n in nb):
                    for x in range(i, j):
                        lab[x] = nb[0]
        run_pts, run_day = [], lab[0]
        for p, d in zip(pts, lab):
            if d != run_day:
                if len(run_pts) >= 2:
                    pieces.append({"day": run_day, "pts": run_pts, "src": src})
                run_pts = []
            run_day = d
            run_pts.append(p)
        if len(run_pts) >= 2:
            pieces.append({"day": run_day, "pts": run_pts, "src": src})
    n_split = sum(1 for _ in pieces) - (len(raw) - len(untimed))
    # Tage je Datei: Stücke ohne Zeit gehören zu einem Tag aus ihrer eigenen Datei
    # (sonst könnte z. B. ein Nachtrag aus dem Gesamtexport von 2023-01 an einen
    # späteren Spaziergang geraten, der zufällig daran vorbeiführt)
    file_days = defaultdict(set)
    for pc in pieces:
        file_days[pc["src"]].add(pc["day"])

    # 3) Segmente ganz ohne Zeit einem Tag aus derselben Datei zuordnen: Hat die
    #    Datei nur einen Tag (Export je Tag), ist es dieser. Sonst der Tag, an
    #    dessen Weg sie anschließen (Endpunkt <= MATCH m von einem Endpunkt,
    #    sonst von irgendeinem Punkt eines datierten Wegs derselben Datei).
    #    Mehrere Durchläufe, damit auch Ketten aus mehreren nachgetragenen
    #    Stücken zugeordnet werden. Dateien ganz ohne Zeit: alle Tage möglich.
    MATCH = 60.0
    CELL = 0.001  # ~ 110 m x 75 m
    def cell(p):
        return (int(p[0] / CELL), int(p[1] / CELL))
    ends_idx, pts_idx = defaultdict(list), defaultdict(list)
    def index(piece):
        P = piece["pts"]
        for p in (P[0], P[-1]):
            ends_idx[cell(p)].append((p, piece["day"], piece["src"]))
        for p in P:
            pts_idx[cell(p)].append((p, piece["day"], piece["src"]))
    def lookup(idx, q, src, maxd=MATCH):
        cx, cy = cell(q)
        best = None
        any_src = not file_days.get(src)   # Datei ohne eigene Tage: alle Tage möglich
        r = int(maxd / 70) + 1   # Zellen sind ≥ 74 m breit
        for dx in range(-r, r + 1):
            for dy in range(-r, r + 1):
                for p, day, s in idx.get((cx + dx, cy + dy), ()):
                    if s != src and not any_src:
                        continue
                    d = hav(q, p)
                    if d <= maxd and (best is None or d < best[0]):
                        best = (d, day)
        return best
    for pc in pieces:
        index(pc)
    todo, n_matched, n_file = [], 0, 0
    for pts, src in untimed:
        if len(file_days.get(src, ())) == 1:   # Export eines einzelnen Tags
            pieces.append({"day": next(iter(file_days[src])), "pts": pts, "src": src, "added": True})
            index(pieces[-1])
            n_file += 1
        else:
            todo.append((pts, src))
    while todo:
        rest = []
        for pts, src in todo:
            hits = [h for q in (pts[0], pts[-1]) for h in (lookup(ends_idx, q, src),) if h]
            if not hits:
                hits = [h for q in (pts[0], pts[-1]) for h in (lookup(pts_idx, q, src),) if h]
            if hits:
                pc = {"day": min(hits)[1], "pts": pts, "src": src, "added": True}
                pieces.append(pc)
                index(pc)
                n_matched += 1
            else:
                rest.append((pts, src))
        if len(rest) == len(todo):
            break
        todo = rest
    # 3b) Was dann noch übrig ist, gehört vermutlich zu dem Tag, an dessen Anfang
    #     oder Ende es am nächsten liegt (≤ VERMUTET m) – z. B. der Rest eines
    #     Spaziergangs, dessen Aufzeichnung zu früh endete und der später in JOSM
    #     nachgezeichnet wurde. Diese Tage gelten als vermutet.
    VERMUTET = 150.0
    n_vermutet, tage_vermutet = 0, set()
    while todo:
        rest = []
        for pts, src in todo:
            hits = [h for q in (pts[0], pts[-1]) for h in (lookup(ends_idx, q, src, VERMUTET),) if h]
            if hits:
                pc = {"day": min(hits)[1], "pts": pts, "src": src, "added": True, "vermutet": True}
                pieces.append(pc)
                index(pc)
                n_vermutet += 1
                tage_vermutet.add(pc["day"])
            else:
                rest.append((pts, src))
        if len(rest) == len(todo):
            break
        todo = rest
    for pts, src in todo:
        pieces.append({"day": "undatiert", "pts": pts, "src": src, "added": True})

    # 4) Wiederholungen auswerten
    print("werte Wiederholungen aus …", file=sys.stderr)
    day_pts = defaultdict(list)
    for pc in pieces:
        day_pts[pc["day"]].append(pc["pts"])
    order = sorted(d for d in day_pts if d != "undatiert") + (["undatiert"] if "undatiert" in day_pts else [])
    grenze = Stadtgrenze(a.grenze) if Path(a.grenze).exists() else None
    if grenze:
        print(f"gezählt wird nur innerhalb der Stadtgrenze {grenze.name}", file=sys.stderr)
    else:
        print(f"keine Stadtgrenze ({a.grenze}) – es wird alles gezählt", file=sys.stderr)
    drin = (lambda p, q: grenze.inside((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)) if grenze else (lambda p, q: True)
    new_km, unique_km, freq, km_by, vis, netz, edge_new = repeats(order, day_pts, a.rep, grenze=grenze)

    # 5) Pro Tag zusammenfassen
    # Kilometer, Gehzeit und Abschnitte nur innerhalb der Stadt; die Linien (für die Karte) vollständig
    walks = defaultdict(lambda: {"segs": [], "km": 0.0, "km_add": 0.0, "km_verm": 0.0, "sec": 0, "start": None, "n": 0, "km_all": 0.0})
    n_pts = 0
    for pc in pieces:
        P, w = pc["pts"], walks[pc["day"]]
        ll = [(p[0], p[1]) for p in P]
        km_all = sum(hav(ll[i], ll[i + 1]) for i in range(len(ll) - 1)) / 1000
        km = sum(hav(ll[i], ll[i + 1]) for i in range(len(ll) - 1) if drin(ll[i], ll[i + 1])) / 1000
        own = sorted(p[2] for p in P if p[2] and local(p[2]).strftime("%Y-%m-%d") == pc["day"])
        t0 = own[0] if own else None
        # Gehzeit = Summe der Lücken < 15 min (längere = Pause), anteilig für das Stück in der Stadt
        sec = sum(d for d in ((own[i + 1] - own[i]).total_seconds() for i in range(len(own) - 1)) if 0 < d < 900)
        w["sec"] += sec * (km / km_all if km_all else 0)
        w["n"] += km >= 0.01
        w["km_all"] += km_all
        if t0 and (w["start"] is None or t0 < w["start"]):
            w["start"] = t0
        keep = simplify_idx(ll, a.tol)
        simp = [ll[i] for i in keep]
        n_pts += len(simp)
        w["segs"].append((t0, encode(simp), neue_kanten(keep, edge_new[id(P)])))
        w["km"] += km
        if pc.get("added"):
            w["km_add"] += km
        if pc.get("vermutet"):
            w["km_verm"] += km

    out = []
    for key in sorted(walks, key=lambda k: (k == "undatiert", k)):
        w = walks[key]
        w["segs"].sort(key=lambda s: (s[0] is None, s[0] or 0))
        out.append({
            "d": None if key == "undatiert" else key,
            "t": local(w["start"]).strftime("%H:%M") if w["start"] else None,
            "km": round(w["km"], 2),
            "min": round(w["sec"] / 60) if w["sec"] else None,
            "n": w["n"],
            "add": round(w["km_add"], 2) or None,
            # davon ohne Zeitstempel und nur vermutet diesem Tag zugeordnet (Schritt 3b)
            "vermutet": round(w["km_verm"], 2) or None,
            "new": round(new_km.get(key, 0), 2),
            # Wie oft: Strecke des Tages nach wievielter Begehung (1 = neu, 4 = 4. Mal und öfter)
            # und Wegenetz bis einschließlich dieses Tages nach Anzahl Begehungen
            "vis": vis.get(key, {}),
            "netz": netz.get(key, {}),
            "p": [s[1] for s in w["segs"]],
            # je Linie in p: welche Kanten zum ersten Mal gegangen wurden (Karte „Jahr“):
            # 1 = alle, 0 = keine, sonst Lauflängen neu/nicht neu (siehe neue_kanten)
            "nl": [s[2] for s in w["segs"]],
        })

    data = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
        "files": [f.name for f in files],
        "walks": out,
        "rep": {
            "tol": a.rep,
            "unique_km": round(unique_km, 1),
            "km_by_count": {str(c): round(v, 1) for c, v in sorted(km_by.items())},
            "lines": {str(c): [encode(simplify(l, min(a.tol, a.rep_tol))) for l in ls] for c, ls in sorted(freq.items())},
        },
    }
    Path(a.out).write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    total = sum(w["km"] for w in out)
    aussen = sum(w["km_all"] for w in walks.values()) - total
    print(f"außerhalb der Stadt (nur Karte): {aussen:,.1f} km", file=sys.stderr)
    und = next((w["km"] for w in out if w["d"] is None), 0)
    print(f"ohne Wiederholungen (≤ {a.rep:g} m): {unique_km:,.1f} km; nach Anzahl Begehungen: "
          + ", ".join(f"{c}×: {v:,.1f} km" for c, v in sorted(km_by.items())), file=sys.stderr)
    print(f"{n_split} Segmente nach Tagen getrennt; von {len(untimed)} Segmenten ohne Zeit: {n_file} dem Tag "
          f"ihrer Datei, {n_matched} nach Anschluss einem Tag, {n_vermutet} einem vermuteten Tag "
          f"({', '.join(sorted(tage_vermutet)) or '–'}) zugeordnet, {len(todo)} bleiben ohne Datum ({und:.1f} km)", file=sys.stderr)
    print(f"{len(files)} Datei(en), {n_in} Segmente ({n_dup} Duplikate), "
          f"{len(out)} Spaziergänge, {total:,.0f} km, {n_pts:,} Punkte → {a.out} "
          f"({Path(a.out).stat().st_size/1024:,.0f} KB)", file=sys.stderr)


if __name__ == "__main__":
    main()
