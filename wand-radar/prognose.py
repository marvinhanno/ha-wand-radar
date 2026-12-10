"""Eigene Regenvorhersage DA50 (Plan: plaene/wand-radar-prognose/PLAN.md im privaten Konfig-Repo, „Entscheidungen 0d“).

DA50 = A (dichtes Bewegungsfeld aus den letzten Radar-Analysen, konstant, Rückwärts-Verschiebung, Drehung bleibt)
+ ICON-D2-RUC eingemischt, Gewicht linear 0 → 0,5 bei +120 min, RUC vorher per Quantil-Abgleich an das Radar angeglichen.
Ergebnis: np.ndarray (24, Zeilen, Spalten) in dBZ für +5 … +120 min. Nur numpy/cv2.

Schlanke Kopie von werkzeuge/radar-prognose/kandidaten.py (Mess-Werkzeug, dort die Quelle): nur die Teile für DA50 und seit 0.21.0
unsicherheit() (Sicherheit und Spanne von „Regen ab“), die Funktionen wörtlich übernommen. Einzige Abweichung: Eingang liest nur die Analysen 0 … 20 min zurück (mehr braucht A nicht).
Erwartet von e.fall: analyse(t), ruc_lauf_fuer(t0), ruc_dbz(lauf, t).
"""
import datetime as dt

import cv2
import numpy as np

TROCKEN = -10.0          # dBZ für „kein Echo“ (wie read_h5 in der App)

SCHRITTE = 24            # 24 × 5 min = +120 min
SUB = 2                  # Teilschritte je 5 min beim Rückwärtsverfolgen (gekrümmte Bahnen)
NASS = 10.0              # dBZ ab der ein Pixel als Echo für die Bewegungsschätzung zählt
MIN5 = dt.timedelta(minutes=5)
ZURUECK = 5              # Analysen t0, t0 − 5 … t0 − 20 min (Paare in bewegung_radar)


class Eingang:
    """Alles, was ein Kandidat zur Radarzeit t0 wissen darf (nichts aus der Zukunft)."""

    def __init__(self, fall, t0):
        self.fall, self.t0 = fall, t0
        self.analysen = {k: fall.analyse(t0 - k * MIN5) for k in range(0, ZURUECK)}    # k = Schritte zurück
        self.ruc_lauf = fall.ruc_lauf_fuer(t0)
        self._cache = {}

    def jetzt(self):
        return self.analysen[0]

    def ruc(self, k):
        """RUC-dBZ zur Zeit t0 + k·5 min aus dem verfügbaren Lauf (None ohne Lauf)."""
        return None if self.ruc_lauf is None else self.fall.ruc_dbz(self.ruc_lauf, self.t0 + k * MIN5)

    def merke(self, key, fn):
        if key not in self._cache:
            self._cache[key] = fn()
        return self._cache[key]


# ---------- Bausteine ----------
def norm8(d):
    return (np.clip((d - 5) / 50, 0, 1) * 255).astype(np.uint8)      # wie norm() in der App


def halb(d):
    return cv2.resize(d, (d.shape[1] // 2, d.shape[0] // 2), interpolation=cv2.INTER_AREA)


_DIS = None


def fluss(a, b):
    """Optischer Fluss a → b auf 2 km (DIS aus OpenCV), in 2-km-Pixeln je Bildabstand, dazu Gewicht (Echo in beiden Bildern)."""
    global _DIS
    if _DIS is None:
        _DIS = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    a2, b2 = halb(a), halb(b)
    f = _DIS.calc(norm8(a2), norm8(b2), None)
    w = cv2.dilate(((a2 > NASS) | (b2 > NASS)).astype(np.uint8), np.ones((5, 5), np.uint8)).astype(np.float32)
    return f, w


def glaetten(f, w, sigma=12):
    """Bewegungsfeld glätten und trockene Flächen aus der Umgebung füllen (normierte Faltung, dann gröber, dann Mittelwert)."""
    out = np.empty_like(f)
    sigma2 = min(sigma * 4, 60)          # größere Kerne als das Bild liefern bei OpenCV Unsinn
    g1, g2 = cv2.GaussianBlur(w, (0, 0), sigma), cv2.GaussianBlur(w, (0, 0), sigma2)
    a1, a2 = np.clip(g1 * 8, 0, 1), np.clip(g2 * 8, 0, 1)
    for c in range(2):
        fw = f[..., c] * w
        v1 = cv2.GaussianBlur(fw, (0, 0), sigma) / np.maximum(g1, 1e-6)
        v2 = cv2.GaussianBlur(fw, (0, 0), sigma2) / np.maximum(g2, 1e-6)
        m = fw.sum() / max(w.sum(), 1e-6)
        out[..., c] = a1 * v1 + (1 - a1) * (a2 * v2 + (1 - a2) * m)
    return out


def bewegung_radar(e, paare=((4, 2), (3, 1), (2, 0))):
    """Bewegungsfeld aus den letzten Analysen: Paare im Abstand 10 min (Schritte zurück), gemittelt, je 5 min."""
    def rechnen():
        fs, ws = [], []
        for a, b in paare:
            if e.analysen[a] is None or e.analysen[b] is None:
                continue
            f, w = fluss(e.analysen[a], e.analysen[b])
            fs.append(f / (a - b) * w[..., None])
            ws.append(w)
        if not ws:
            return np.zeros(halb(e.jetzt()).shape + (2,), np.float32)
        w = np.sum(ws, axis=0)
        return glaetten(np.sum(fs, axis=0) / np.maximum(w, 1e-6)[..., None], np.minimum(w, 1))
    return e.merke("v_radar", rechnen)


def _gitter(shape):
    gx, gy = np.meshgrid(np.arange(shape[1], dtype=np.float32), np.arange(shape[0], dtype=np.float32))
    return gx, gy


def verschiebungen(v_fuer, schritte=SCHRITTE):
    """Rückwärts-Verschiebung je Vorhersageschritt k (1 … schritte) auf 2 km: D_k(x) = x − Herkunft.
    v_fuer(j) = Bewegungsfeld im Intervall (j−1, j] (2-km-Pixel je 5 min). Ein konstantes Feld wird nur einmal verfolgt."""
    v0 = v_fuer(1)
    gx, gy = _gitter(v0.shape[:2])
    konstant = all(v_fuer(j) is v0 for j in range(2, schritte + 1))
    out = []
    if konstant:
        D = np.zeros_like(v0)
        for _ in range(schritte):
            for _ in range(SUB):
                vx = cv2.remap(v0[..., 0], gx - D[..., 0], gy - D[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                vy = cv2.remap(v0[..., 1], gx - D[..., 0], gy - D[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                D = D + np.dstack([vx, vy]) / SUB
            out.append(D.copy())
        return out
    for k in range(1, schritte + 1):         # zeitabhängig: für jedes Ziel k von k bis 0 zurückgehen
        D = np.zeros_like(v0)
        for j in range(k, 0, -1):
            v = v_fuer(j)
            for _ in range(SUB):
                vx = cv2.remap(v[..., 0], gx - D[..., 0], gy - D[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                vy = cv2.remap(v[..., 1], gx - D[..., 0], gy - D[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                D = D + np.dstack([vx, vy]) / SUB
        out.append(D)
    return out


def verlagern(feld, Ds):
    """Radarfeld (1 km) mit den 2-km-Verschiebungen Ds verschieben."""
    gx, gy = _gitter(feld.shape)
    out = []
    for D in Ds:
        D1 = cv2.resize(D, (feld.shape[1], feld.shape[0]), interpolation=cv2.INTER_LINEAR) * 2
        out.append(cv2.remap(feld, gx - D1[..., 0], gy - D1[..., 1], cv2.INTER_LINEAR, borderValue=TROCKEN))
    return np.array(out)


# ---------- RUC zwischen den 15-min-Schritten (seit App 0.21.2, 10.12.2026) ----------
RUC_ZWISCHEN = "bewegung"   # "linear" = bis 0.21.1: dBZ überblendet – ziehende Schauer verblassen am alten Ort und tauchen am neuen auf (Pulsieren im 15-min-Takt)
RUC_FLUSS_KM = 8            # Glättung des RUC-Bewegungsfelds (km)


def ruc_zwischen(a, b, s, km=1, cache=None, key=None):
    """RUC-dBZ zwischen zwei 15-min-Schritten a und b (gleiches Gitter, km je Pixel) beim Anteil s ∈ [0, 1]: beide entlang der Bewegung
    a → b verschoben und überblendet, wie die Zwischenbilder des Videos. Das Bewegungsfeld je Paar (a, b) einmal rechnen: cache (dict) + key."""
    if s <= 0 or b is None:
        return a
    if s >= 1:
        return b
    if RUC_ZWISCHEN == "linear":
        return a + (b - a) * s
    fl = cache.get(key) if cache is not None and key is not None else None
    if fl is None:
        global _DIS
        if _DIS is None:
            _DIS = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
        fl = cv2.GaussianBlur(_DIS.calc(norm8(a), norm8(b), None), (0, 0), RUC_FLUSS_KM / km)
        if cache is not None and key is not None:
            cache[key] = fl
    gx, gy = _gitter(a.shape)
    A_ = cv2.remap(a, gx - s * fl[..., 0], gy - s * fl[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    B_ = cv2.remap(b, gx + (1 - s) * fl[..., 0], gy + (1 - s) * fl[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    return (1 - s) * A_ + s * B_


# ---------- DA50 ----------
def A(e):
    """Konstantes, aber ortsabhängiges Bewegungsfeld aus dem Radar – gekrümmte Bahnen, Drehung bleibt."""
    def rechnen():
        v = bewegung_radar(e)
        return verlagern(e.jetzt(), verschiebungen(lambda j: v))
    return e.merke("A", rechnen)


# --- DA50: RUC zunehmend eingemischt ---
BODEN = 5.0      # dBZ-Untergrenze beim Mischen (darunter gilt als trocken)


def quantil_abgleich(ruc0, radar0):
    """Abbildung RUC-dBZ → Radar-dBZ über die Werteverteilung zur Zeit t0 (im ganzen Rechengebiet)."""
    q = np.linspace(0, 100, 201)
    a, b = np.percentile(ruc0, q), np.percentile(radar0, q)
    a = np.maximum.accumulate(a + np.arange(len(a)) * 1e-6)
    return lambda x: np.interp(x, a, b).astype(np.float32)


def mit_ruc(basis_fn, ende=0.5, name=None):
    """Mischen oberhalb von BODEN (ein Echo gegen „trocken“ ergibt kein Loch), danach Werteverteilung = Mischung der Verteilungen
    von Basis und angeglichenem RUC (so wächst/schrumpft die Regenfläche, wie RUC es vorhersagt, ohne dass sie ausfranst)."""
    def kandidat(e):
        basis = basis_fn(e)
        r0 = e.ruc(0)
        if r0 is None:
            return basis
        abb = quantil_abgleich(r0, e.jetzt())
        out = []
        for k in range(SCHRITTE):
            r = e.ruc(k + 1)
            if r is None:
                out.append(basis[k])
                continue
            w = ende * (k + 1) / SCHRITTE
            b, m = np.maximum(basis[k], BODEN), np.maximum(abb(r), BODEN)
            f = (1 - w) * b + w * m
            ziel = (1 - w) * np.sort(b.ravel()) + w * np.sort(m.ravel())
            f = ziel[np.argsort(np.argsort(f.ravel()))].reshape(f.shape)
            out.append(np.where(f <= BODEN, TROCKEN, f).astype(np.float32))
        return np.array(out)
    kandidat.__name__ = name or f"D_{basis_fn.__name__}_{int(ende * 100)}"
    kandidat.__doc__ = f"{basis_fn.__name__} mit RUC (Quantil-Abgleich), Gewicht linear bis {ende} bei +120 min"
    return kandidat


DA50 = mit_ruc(A, 0.5, "DA50")


# ---------- Phase 4: Unsicherheit von „Regen ab“ (seit 0.21.0; Plan „Phase 4“, Messung messung.md „Phase 4“ im privaten Konfig-Repo) ----------
# Kalibriert am Archiv 25.10.–16.11.2026 (2616 trockene Läufe, 347 mit Regenbeginn in 2 h, 43 echte Regenbeginne). Kostet nichts: nur der
# Vorlauf des Laufs und die Regenbeginne der drei Läufe davor (die App behält sie im Speicher). Verworfen, weil ohne Aussage über den Fehler:
# Streuung über Nachbarpunkte (±5 … 20 km), A gegen DA50, RUC allein (messung.md).
SICHER_HOCH = 15           # min Vorlauf: bis hierhin „hoch“ …
SICHER_HOCH_EINIG = 30     # … bis hierhin, wenn die drei Läufe davor denselben Beginn sahen (±5 min)
SICHER_NIEDRIG = 60        # min Vorlauf: darüber „niedrig“ …
SICHER_NIEDRIG_NEU = 30    # … schon darüber, wenn keiner der drei Läufe davor Regen sah (neu aufgetaucht, auch nach einem Neustart)
EINIG_MIN = 5
SPANNE_FRUEH = 0.5         # ab_frueh = ab − 0,5 × Vorlauf (Regen kommt bei langem Vorlauf eher früher als vorhergesagt)
SPANNE_SPAET = 0.25        # ab_spaet = ab + 0,25 × Vorlauf; beide auf 5 min gerundet, früh nie vor +5 min


def unsicherheit(ab_min, vorher):
    """ab_min: vorhergesagter Regenbeginn in min ab t0 (5 … 120); vorher: Regenbeginne der Läufe t0 − 5/10/15 min, umgerechnet in min ab t0
    (None = Lauf fehlt oder sah in 2 h keinen Regen). Gibt (frueh_min, spaet_min, sicherheit) mit sicherheit hoch/mittel/niedrig."""
    da = [v for v in vorher if v is not None]
    einig = len(da) == 3 and all(abs(v - ab_min) <= EINIG_MIN for v in da)
    if ab_min <= SICHER_HOCH or (einig and ab_min <= SICHER_HOCH_EINIG):
        s = "hoch"
    elif ab_min > SICHER_NIEDRIG or (not da and ab_min > SICHER_NIEDRIG_NEU):
        s = "niedrig"
    else:
        s = "mittel"
    frueh = max(5, ab_min - 5 * round(SPANNE_FRUEH * ab_min / 5))
    spaet = ab_min + 5 * round(SPANNE_SPAET * ab_min / 5)
    return frueh, spaet, s
