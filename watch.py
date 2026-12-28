#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Veille de prix locale — aucun compte, aucun e-mail, aucune dépendance externe.

Lit l'endpoint public Shopify `.js` d'un produit Woodbrass (JSON), enregistre
l'historique dans history.jsonl, les changements dans changes.jsonl, et
régénère report.html (graphique + tableaux).

Usage :
    python3 watch.py              # relève le prix maintenant
    python3 watch.py --report     # régénère le rapport sans relever
    python3 watch.py --url URL    # autre produit (endpoint .js)

Planification (exemple, toutes les heures) :
    crontab -e
    7 * * * * /usr/bin/python3 /chemin/vers/watch.py >> /chemin/vers/watch.log 2>&1

Sans cron : lancer la commande à la main quand on veut, ou via un planificateur
(Task Scheduler, systemd timer, etc.).

Alertes sans e-mail (optionnel) :
    - ntfy.sh : mets un sujet (long et aléatoire) dans "ntfy_topic".
      Installe l'app ntfy (iOS/Android/desktop) et abonne-toi à ce sujet.
      Aucun compte requis. Le sujet est public : ne mets rien de sensible dedans.
    - desktop_notify : true -> notification bureau via notify-send (Linux).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config.json"
HISTORY_PATH = BASE / "history.jsonl"
CHANGES_PATH = BASE / "changes.jsonl"
REPORT_PATH = BASE / "report.html"

DEFAULT_CONFIG = {
    "url": "https://woodbrass.com/products/woodbrass-pack-xp2-noir-complet-10490741489939.js",
    "page_url": "https://woodbrass.com/products/woodbrass-pack-xp2-noir-complet-10490741489939",
    "label": "Pack XP2 Noir Complet",
    "daily_snapshot_hours": 24,
    "alert_below_eur": None,
    "ntfy_topic": "",
    "desktop_notify": False,
}

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


# --------------------------------------------------------------------------
# utilitaires
# --------------------------------------------------------------------------

def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        with CONFIG_PATH.open(encoding="utf-8") as fh:
            cfg.update(json.load(fh))

    # Variables d'environnement : utiles pour un runner cloud (secrets GitHub).
    topic = (os.environ.get("NTFY_TOPIC") or "").strip()
    if topic:
        cfg["ntfy_topic"] = topic
    threshold = (os.environ.get("ALERT_BELOW_EUR") or "").strip()
    if threshold:
        try:
            cfg["alert_below_eur"] = float(threshold.replace(",", "."))
        except ValueError:
            print(f"[config] ALERT_BELOW_EUR invalide : {threshold!r}", file=sys.stderr)
    return cfg


def now() -> datetime:
    return datetime.now().astimezone()


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def money(cents) -> str:
    if cents is None:
        return "—"
    return f"{cents / 100:.2f}".replace(".", ",") + " €"


def signed(cents) -> str:
    if cents is None:
        return "—"
    if cents == 0:
        return "±0,00 €"
    sign = "+" if cents > 0 else "−"
    return f"{sign}{abs(cents) / 100:.2f}".replace(".", ",") + " €"


def fmt_date(dt: datetime) -> str:
    return dt.strftime("%d/%m/%Y")


def fmt_dt(dt: datetime) -> str:
    return dt.strftime("%d/%m/%Y à %H:%M")


def read_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    if not path.exists():
        return rows
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return rows


def append_jsonl(path: Path, obj: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


def esc(text) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


# --------------------------------------------------------------------------
# récupération
# --------------------------------------------------------------------------

def fetch_product(url: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "fr-FR,fr;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise SystemExit(
                "Erreur 403 : la page est protégée par une vérification anti-bot.\n"
                "Vérifie que l'URL est bien l'endpoint .js, ou réessaie plus tard."
            ) from exc
        raise SystemExit(f"Erreur HTTP {exc.code} — réponse inattendue du site.") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"Réseau indisponible : {exc.reason}") from exc
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise SystemExit(
            "Réponse inattendue (ce n'est pas du JSON) — vérifie l'URL .js."
        ) from exc


def sample_from(product: dict) -> dict:
    return {
        "ts": iso(now()),
        "price": product.get("price"),
        "compare_at": product.get("compare_at_price"),
        "available": product.get("available"),
    }


def should_record(history: list[dict], cur: dict, daily_hours: float) -> bool:
    if not history:
        return True
    last = history[-1]
    if (
        last.get("price"),
        last.get("compare_at"),
        last.get("available"),
    ) != (
        cur.get("price"),
        cur.get("compare_at"),
        cur.get("available"),
    ):
        return True
    try:
        last_dt = datetime.fromisoformat(last["ts"])
    except (KeyError, ValueError):
        return True
    return now() - last_dt >= timedelta(hours=daily_hours)


# --------------------------------------------------------------------------
# changement + notification
# --------------------------------------------------------------------------

def build_change(prev: dict, cur: dict) -> dict | None:
    messages: list[str] = []
    if prev.get("price") != cur.get("price"):
        messages.append(
            f"Prix : {money(prev.get('price'))} → {money(cur.get('price'))} "
            f"({signed((cur.get('price') or 0) - (prev.get('price') or 0))})"
        )
    if prev.get("compare_at") != cur.get("compare_at"):
        messages.append(
            "Prix de référence : "
            f"{money(prev.get('compare_at'))} → {money(cur.get('compare_at'))}"
        )
    if prev.get("available") != cur.get("available"):
        messages.append(
            "Disponibilité : "
            + ("en stock" if cur.get("available") else "indisponible")
        )
    if not messages:
        return None
    return {
        "ts": cur["ts"],
        "price_from": prev.get("price"),
        "price_to": cur.get("price"),
        "compare_from": prev.get("compare_at"),
        "compare_to": cur.get("compare_at"),
        "messages": messages,
    }


def notify(cfg: dict, title: str, message: str) -> None:
    topic = (cfg.get("ntfy_topic") or "").strip()
    if topic:
        url = "https://ntfy.sh/" + urllib.parse.quote(topic, safe="")
        req = urllib.request.Request(
            url,
            data=message.encode("utf-8"),
            method="POST",
            headers={
                "Title": title,  # en-têtes HTTP : rester en ASCII
                "Priority": "default",
                "Tags": "moneybag",
                "Click": cfg.get("page_url", ""),
                "User-Agent": "price-watch/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15):
                pass
        except Exception as exc:  # ne pas casser la veille pour une alerte
            print(f"[alerte] envoi ntfy impossible : {exc}", file=sys.stderr)

    if cfg.get("desktop_notify") and shutil.which("notify-send"):
        try:
            subprocess.run(
                ["notify-send", title, message], check=False, timeout=10
            )
        except Exception as exc:
            print(f"[alerte] notify-send impossible : {exc}", file=sys.stderr)


# --------------------------------------------------------------------------
# rapport HTML
# --------------------------------------------------------------------------

def nice_ticks(lo: float, hi: float, target: int = 4) -> list[float]:
    if hi <= lo:
        return [lo]
    raw = (hi - lo) / target
    mag = 10 ** math.floor(math.log10(raw))
    step = mag
    for mult in (1, 2, 2.5, 5, 10):
        step = mult * mag
        if step >= raw:
            break
    start = math.ceil(lo / step) * step
    ticks = []
    value = start
    while value <= hi + step * 1e-9:
        ticks.append(round(value, 6))
        value += step
    return ticks


def build_chart(samples: list[dict]) -> tuple[str, str]:
    W, H = 860, 300
    ML, MR, MT, MB = 64, 26, 20, 44
    PW, PH = W - ML - MR, H - MT - MB

    pts = []
    for row in samples:
        if row.get("price") is None:
            continue
        try:
            dt = datetime.fromisoformat(row["ts"])
        except (KeyError, ValueError):
            continue
        pts.append((dt, int(row["price"]), row.get("compare_at")))

    if not pts:
        return (
            f'<svg id="chart" viewBox="0 0 {W} {H}" role="img" '
            f'aria-label="Aucune donnée de prix"></svg>',
            "[]",
        )

    times = [p[0].timestamp() for p in pts]
    t_lo, t_hi = min(times), max(times)
    if t_hi - t_lo < 3600:  # un seul point (ou quasi) : fenêtre de ±12 h
        t_mid = (t_lo + t_hi) / 2
        t_lo, t_hi = t_mid - 12 * 3600, t_mid + 12 * 3600
    else:
        pad = (t_hi - t_lo) * 0.03
        t_lo, t_hi = t_lo - pad, t_hi + pad

    prices = [p[1] for p in pts]
    lo_c, hi_c = min(prices), max(prices)
    if hi_c - lo_c < 200:
        pad_c = max(1000, round(hi_c * 0.03))
        lo_c -= pad_c
        hi_c += pad_c
    else:
        pad_c = (hi_c - lo_c) * 0.10
        lo_c -= pad_c
        hi_c += pad_c

    def x_of(ts: float) -> float:
        return ML + (ts - t_lo) / (t_hi - t_lo) * PW

    def y_of(cents: float) -> float:
        return MT + (1 - (cents - lo_c) / (hi_c - lo_c)) * PH

    ticks = nice_ticks(lo_c / 100, hi_c / 100, 5)
    grid = []
    for value in ticks:
        y = y_of(value * 100)
        grid.append(
            f'<line class="gridline" x1="{ML}" y1="{y:.1f}" '
            f'x2="{ML + PW}" y2="{y:.1f}"/>'
        )
        label = f"{value:.0f}" if abs(value - round(value)) < 1e-9 else f"{value:g}"
        label = label.replace(".", ",") + " €"
        grid.append(
            f'<text class="axis-text" x="{ML - 10}" y="{y + 4:.1f}" '
            f'text-anchor="end">{label}</text>'
        )

    # graduations X (4 à 5)
    n_x = 5
    x_marks = []
    span_days = (t_hi - t_lo) / 86400
    for i in range(n_x):
        ts = t_lo + (t_hi - t_lo) * i / (n_x - 1)
        x = x_of(ts)
        dt = datetime.fromtimestamp(ts).astimezone()
        label = dt.strftime("%d/%m") if span_days >= 2 else dt.strftime("%d/%m %H:%M")
        anchor = "start" if i == 0 else "end" if i == n_x - 1 else "middle"
        x_marks.append(
            f'<text class="axis-text" x="{x:.1f}" y="{H - MB + 22}" '
            f'text-anchor="{anchor}">{label}</text>'
        )

    path = "M " + " L ".join(
        f"{x_of(t.timestamp()):.1f} {y_of(c):.1f}" for t, c, _ in pts
    )
    last_x, last_y = x_of(pts[-1][0].timestamp()), y_of(pts[-1][1])

    points_json = json.dumps(
        [
            {
                "x": round(x_of(t.timestamp()), 1),
                "y": round(y_of(c), 1),
                "t": t.isoformat(),
                "p": c,
                "c": ref,
            }
            for (t, c, ref) in pts
        ],
        ensure_ascii=False,
    ).replace("</", "<\\/")

    svg = f"""<svg id="chart" viewBox="0 0 {W} {H}" role="img"
     aria-label="Évolution du prix dans le temps">
  <g>{''.join(grid)}</g>
  <line class="baseline" x1="{ML}" y1="{MT + PH}" x2="{ML + PW}" y2="{MT + PH}"/>
  <path d="{path}" fill="none" stroke="var(--series)" stroke-width="2"
        stroke-linejoin="round" stroke-linecap="round"/>
  <circle cx="{last_x:.1f}" cy="{last_y:.1f}" r="4" fill="var(--series)"
          stroke="var(--surface)" stroke-width="2"/>
  <g id="hover" style="display:none">
    <line id="cross" x1="0" y1="{MT}" x2="0" y2="{MT + PH}"
          stroke="var(--axis)" stroke-width="1"/>
    <circle id="hdot" cx="0" cy="0" r="4" fill="var(--series)"
            stroke="var(--surface)" stroke-width="2"/>
  </g>
  <rect id="hit" x="{ML}" y="{MT}" width="{PW}" height="{PH}" fill="transparent"/>
  <g>{''.join(x_marks)}</g>
</svg>"""
    return svg, points_json


REPORT_TEMPLATE = """<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__ — historique de prix</title>
<style>
  :root {
    color-scheme: light;
    --page: #f9f9f9;
    --surface: #ffffff;
    --text: #191919;
    --text-2: #666666;
    --grid: #e7e7e7;
    --axis: #c2c2c2;
    --series: #257de0;
    --good: #006c10;
    --bad: #dc3c3d;
    --border: rgba(11, 11, 11, 0.10);
  }
  @media (prefers-color-scheme: dark) {
    :root {
      color-scheme: dark;
      --page: #0b0b0b;
      --surface: #191919;
      --text: #efefef;
      --text-2: #9c9c9c;
      --grid: #303030;
      --axis: #474747;
      --series: #338ced;
      --good: #53c556;
      --bad: #eb6263;
      --border: rgba(255, 255, 255, 0.10);
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--page); color: var(--text);
    font: 15px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif;
    -webkit-font-smoothing: antialiased;
  }
  main { max-width: 920px; margin: 0 auto; padding: 36px 20px 64px; }
  h1 { font-size: 22px; font-weight: 650; letter-spacing: -0.01em; margin: 0 0 6px; }
  .sub { margin: 0 0 26px; color: var(--text-2); font-size: 14px; }
  .cards { display: grid; grid-template-columns: 1.45fr 1fr 1fr 1fr; gap: 12px; margin-bottom: 20px; }
  .card { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }
  .card .lab { font-size: 12.5px; color: var(--text-2); margin-bottom: 4px; }
  .card .val { font-size: 22px; font-weight: 600; letter-spacing: -0.01em; }
  .card.hero .val { font-size: 32px; }
  .card .met { font-size: 12.5px; color: var(--text-2); margin-top: 2px; }
  .chart-card { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 16px 16px 6px; }
  .chart-head { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; }
  .chart-title { font-size: 14px; font-weight: 600; }
  .chart-note { font-size: 12.5px; color: var(--text-2); }
  .chart-wrap { position: relative; outline: none; }
  .chart-wrap:focus-visible { box-shadow: 0 0 0 2px var(--series); border-radius: 8px; }
  svg { display: block; width: 100%; height: auto; }
  .axis-text { fill: var(--text-2); font-size: 11.5px; font-variant-numeric: tabular-nums; }
  .gridline { stroke: var(--grid); stroke-width: 1; }
  .baseline { stroke: var(--axis); stroke-width: 1; }
  .tt {
    position: absolute; top: 0; left: 0; transform: translate(-50%, 0);
    background: var(--surface); border: 1px solid var(--border);
    box-shadow: 0 6px 20px rgba(0, 0, 0, 0.14); border-radius: 8px;
    padding: 7px 10px; pointer-events: none; opacity: 0;
    transition: opacity 0.08s; white-space: nowrap;
  }
  .tt.on { opacity: 1; }
  .tt-date { font-size: 11.5px; color: var(--text-2); }
  .tt-val { font-size: 15px; font-weight: 600; font-variant-numeric: tabular-nums; }
  .tt-ref { font-size: 11.5px; color: var(--text-2); font-variant-numeric: tabular-nums; }
  section { margin-top: 26px; }
  h2 { font-size: 15px; font-weight: 600; margin: 0 0 10px; }
  table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
  th {
    text-align: left; font-weight: 500; color: var(--text-2); font-size: 12px;
    padding: 6px 10px 6px 0; border-bottom: 1px solid var(--grid);
  }
  td { padding: 7px 10px 7px 0; border-bottom: 1px solid var(--grid); font-variant-numeric: tabular-nums; }
  tr:last-child td { border-bottom: none; }
  .scroll { max-height: 340px; overflow: auto; }
  .up { color: var(--bad); }
  .down { color: var(--good); }
  .empty { color: var(--text-2); font-size: 13.5px; }
  details summary { cursor: pointer; color: var(--text-2); font-size: 13.5px; }
  footer { margin-top: 34px; color: var(--text-2); font-size: 12.5px; }
  footer a { color: inherit; }
  @media (max-width: 720px) {
    .cards { grid-template-columns: 1fr 1fr; }
    .card.hero { grid-column: 1 / -1; }
  }
</style>
</head>
<body>
<main>
  <h1>__TITLE__</h1>
  <p class="sub">__SUBTITLE__</p>

  <div class="cards">__CARDS__</div>

  <div class="chart-card">
    <div class="chart-head">
      <span class="chart-title">Prix relevé (TTC)</span>
      <span class="chart-note">__CHART_NOTE__</span>
    </div>
    <div class="chart-wrap" id="chart-wrap" tabindex="0"
         aria-label="Graphique : évolution du prix. Utilise les flèches gauche et droite pour parcourir les relevés.">
      __CHART_SVG__
      <div class="tt" id="tt" aria-live="polite">
        <div class="tt-date" id="tt-date"></div>
        <div class="tt-val" id="tt-val"></div>
        <div class="tt-ref" id="tt-ref"></div>
      </div>
    </div>
  </div>

  <section>
    <h2>Changements enregistrés</h2>
    __CHANGES__
  </section>

  <section>
    <h2>Relevés</h2>
    __HISTORY__
  </section>

  <footer>
    Source : <a href="__PAGE_URL__">__PAGE_URL__</a><br>
    Données publiques de la page produit (endpoint <code>.js</code> Shopify).
    Dernier relevé : __GENERATED__.
  </footer>
</main>
<script id="chart-data" type="application/json">__CHART_DATA__</script>
<script>
(function () {
  var W = 860, H = 300, ML = 64, MT = 20, PW = 770, PH = 236;
  var dataEl = document.getElementById('chart-data');
  var P = JSON.parse(dataEl.textContent || '[]');
  if (!P.length) return;
  var svg = document.getElementById('chart');
  var hit = document.getElementById('hit');
  var wrap = document.getElementById('chart-wrap');
  var hover = document.getElementById('hover');
  var cross = document.getElementById('cross');
  var dot = document.getElementById('hdot');
  var tt = document.getElementById('tt');
  var ttDate = document.getElementById('tt-date');
  var ttVal = document.getElementById('tt-val');
  var ttRef = document.getElementById('tt-ref');
  var idx = P.length - 1;

  function money(c) { return (c / 100).toFixed(2).replace('.', ',') + ' €'; }
  function dateFmt(s) {
    var d = new Date(s);
    return d.toLocaleDateString('fr-FR') + ' à ' +
      d.toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });
  }
  function nearest(x) {
    var best = 0, bestD = Infinity;
    for (var i = 0; i < P.length; i++) {
      var d = Math.abs(P[i].x - x);
      if (d < bestD) { bestD = d; best = i; }
    }
    return best;
  }
  function show(i) {
    idx = Math.max(0, Math.min(P.length - 1, i));
    var p = P[idx];
    cross.setAttribute('x1', p.x);
    cross.setAttribute('x2', p.x);
    dot.setAttribute('cx', p.x);
    dot.setAttribute('cy', p.y);
    hover.style.display = '';
    ttDate.textContent = dateFmt(p.t);
    ttVal.textContent = money(p.p);
    ttRef.textContent = p.c ? 'Référence ' + money(p.c) : 'Pas de prix de référence';
    var sp = svg.createSVGPoint();
    sp.x = p.x; sp.y = p.y;
    var s = sp.matrixTransform(svg.getScreenCTM());
    var wr = wrap.getBoundingClientRect();
    var left = Math.min(Math.max(s.x - wr.left, 72), wr.width - 72);
    tt.style.left = left + 'px';
    tt.style.top = Math.max(s.y - wr.top - 64, 4) + 'px';
    tt.classList.add('on');
  }
  function hide() {
    hover.style.display = 'none';
    tt.classList.remove('on');
  }
  hit.addEventListener('pointermove', function (e) {
    var pt = svg.createSVGPoint();
    pt.x = e.clientX; pt.y = e.clientY;
    var p = pt.matrixTransform(svg.getScreenCTM().inverse());
    show(nearest(p.x));
  });
  hit.addEventListener('pointerleave', hide);
  wrap.addEventListener('keydown', function (e) {
    if (e.key === 'ArrowLeft') { show(idx - 1); e.preventDefault(); }
    else if (e.key === 'ArrowRight') { show(idx + 1); e.preventDefault(); }
    else if (e.key === 'Escape') { hide(); }
  });
  wrap.addEventListener('focus', function () { show(idx); });
  wrap.addEventListener('blur', hide);
})();
</script>
</body>
</html>
"""


def build_report(cfg: dict, history: list[dict], changes: list[dict]) -> None:
    samples = [row for row in history if row.get("price") is not None]

    current = samples[-1] if samples else {}
    first = samples[0] if samples else {}

    delta = None
    if first and current and len(samples) > 1:
        delta = current["price"] - first["price"]

    prices = [row["price"] for row in samples]
    if prices:
        p_min, p_max = min(prices), max(prices)
    else:
        p_min = p_max = None

    def delta_html(value) -> str:
        if value is None:
            return ""
        cls = "up" if value > 0 else "down" if value < 0 else ""
        arrow = "▲" if value > 0 else "▼" if value < 0 else "■"
        label = "en hausse" if value > 0 else "en baisse" if value < 0 else "stable"
        return f'<span class="{cls}">{arrow} {signed(value)} · {label}</span>'

    cards = f"""
    <div class="card hero">
      <div class="lab">Prix actuel</div>
      <div class="val">{money(current.get('price'))}</div>
      <div class="met">{delta_html(delta) if delta is not None else 'Premier relevé'}</div>
    </div>
    <div class="card">
      <div class="lab">Prix de référence</div>
      <div class="val">{money(current.get('compare_at'))}</div>
      <div class="met">{'remise affichée' if current.get('compare_at') else 'non renseigné'}</div>
    </div>
    <div class="card">
      <div class="lab">Minimum / maximum</div>
      <div class="val">{money(p_min)} / {money(p_max)}</div>
      <div class="met">sur {len(samples)} relevé{'s' if len(samples) > 1 else ''}</div>
    </div>
    <div class="card">
      <div class="lab">Changements</div>
      <div class="val">{len(changes)}</div>
      <div class="met">{'depuis le ' + fmt_date(datetime.fromisoformat(first['ts'])) if first else 'aucun relevé'}</div>
    </div>
    """

    chart_svg, chart_data = build_chart(samples)
    chart_note = (
        "historique en construction — un relevé par jour, et à chaque changement"
        if len(samples) <= 1
        else f"{len(samples)} relevés depuis le {fmt_date(datetime.fromisoformat(first['ts']))}"
    )

    if changes:
        rows = []
        for event in reversed(changes):
            dt = datetime.fromisoformat(event["ts"])
            price_from, price_to = event.get("price_from"), event.get("price_to")
            if price_from == price_to:
                price_cell = "—"
                var_cell = ""
            else:
                price_cell = f"{money(price_from)} → {money(price_to)}"
                var_cell = delta_html((price_to or 0) - (price_from or 0))
            ref_from, ref_to = event.get("compare_from"), event.get("compare_to")
            ref_cell = "" if ref_from == ref_to else f"{money(ref_from)} → {money(ref_to)}"
            rows.append(
                f"<tr><td>{fmt_dt(dt)}</td><td>{price_cell}</td>"
                f"<td>{var_cell}</td><td>{ref_cell}</td></tr>"
            )
        changes_html = (
            "<table><thead><tr><th>Date</th><th>Prix</th><th>Variation</th>"
            "<th>Prix de référence</th></tr></thead><tbody>"
            + "".join(rows)
            + "</tbody></table>"
        )
    else:
        changes_html = (
            '<p class="empty">Aucun changement enregistré pour l’instant. '
            "Le premier relevé sert de point de départ.</p>"
        )

    rows = []
    for row in reversed(samples):
        dt = datetime.fromisoformat(row["ts"])
        status = "En stock" if row.get("available") else "Indisponible"
        rows.append(
            f"<tr><td>{fmt_dt(dt)}</td><td>{money(row.get('price'))}</td>"
            f"<td>{money(row.get('compare_at'))}</td><td>{status}</td></tr>"
        )
    history_html = (
        f"<details><summary>Voir les {len(samples)} relevés</summary>"
        '<div class="scroll"><table><thead><tr><th>Date</th><th>Prix</th>'
        "<th>Référence</th><th>Disponibilité</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table></div></details>"
        if samples
        else '<p class="empty">Aucun relevé.</p>'
    )

    subtitle = (
        f"Suivi local — aucun compte, aucun e-mail. "
        f"Premier relevé le {fmt_dt(datetime.fromisoformat(first['ts']))}."
        if first
        else "Suivi local — aucun compte, aucun e-mail."
    )

    html = (
        REPORT_TEMPLATE.replace("__TITLE__", esc(cfg.get("label", "Produit")))
        .replace("__SUBTITLE__", esc(subtitle))
        .replace("__CARDS__", cards)
        .replace("__CHART_SVG__", chart_svg)
        .replace("__CHART_NOTE__", esc(chart_note))
        .replace("__CHART_DATA__", chart_data)
        .replace("__CHANGES__", changes_html)
        .replace("__HISTORY__", history_html)
        .replace("__PAGE_URL__", esc(cfg.get("page_url", "")))
        .replace(
            "__GENERATED__",
            esc(
                f"le {fmt_dt(datetime.fromisoformat(samples[-1]['ts']))}"
                if samples
                else "aucun relevé"
            ),
        )
    )
    REPORT_PATH.write_text(html, encoding="utf-8")


# --------------------------------------------------------------------------
# principal
# --------------------------------------------------------------------------

def run_check(cfg: dict, notify_on_change: bool = True) -> int:
    product = fetch_product(cfg["url"])
    cur = sample_from(product)
    history = read_jsonl(HISTORY_PATH)

    # Le code de sortie ne doit pas servir à signaler un changement de prix :
    # GitHub Actions (comme la plupart des planificateurs) considère un code
    # non nul comme un échec, saute la publication de l'historique, et le même
    # changement est alors renotifié à chaque exécution. On sort donc en 0
    # tant que le relevé a pu être effectué.
    recorded = False
    if should_record(history, cur, float(cfg.get("daily_snapshot_hours", 24))):
        prev = history[-1] if history else None
        append_jsonl(HISTORY_PATH, cur)
        history.append(cur)
        recorded = True
        print(
            f"[{fmt_dt(now())}] {cfg.get('label')} : "
            f"{money(cur['price'])} (réf. {money(cur.get('compare_at'))})"
        )
        if prev is not None:
            event = build_change(prev, cur)
            if event:
                append_jsonl(CHANGES_PATH, event)
                for message in event["messages"]:
                    print("  changement — " + message)
                if notify_on_change:
                    notify(
                        cfg,
                        cfg.get("label", "Produit") + " : prix",  # en-têtes ASCII
                        " ; ".join(event["messages"]),
                    )
        else:
            print("  premier relevé enregistré")
    else:
        last = history[-1]
        since = datetime.fromisoformat(last["ts"])
        print(
            f"[{fmt_dt(now())}] {cfg.get('label')} : {money(cur['price'])} — inchangé "
            f"(dernier relevé {fmt_dt(since)})"
        )

    # Seuil : on n'alerte qu'au moment où un relevé est enregistré (premier
    # relevé inclus), pour éviter une alerte à chaque exécution.
    threshold = cfg.get("alert_below_eur")
    if recorded and threshold is not None and cur.get("price") is not None:
        prev_price = history[-2]["price"] if len(history) > 1 else None
        if cur["price"] / 100 <= float(threshold) and (
            prev_price is None or prev_price / 100 > float(threshold)
        ):
            message = (
                f"{cfg.get('label', 'Produit')} à {money(cur['price'])} "
                f"— sous le seuil de {float(threshold):.0f} €"
            )
            print("  " + message)
            if notify_on_change:
                notify(cfg, "Seuil de prix atteint", message)

    build_report(cfg, history, read_jsonl(CHANGES_PATH))
    print(f"  rapport : {REPORT_PATH}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Veille de prix locale, sans compte ni e-mail."
    )
    parser.add_argument("--url", help="endpoint .js du produit Shopify")
    parser.add_argument("--report", action="store_true", help="régénérer le rapport")
    parser.add_argument("--no-notify", action="store_true", help="ne pas alerter")
    parser.add_argument("--daily-hours", type=float, help="intervalle des relevés de routine")
    args = parser.parse_args()

    cfg = load_config()
    if args.url:
        cfg["url"] = args.url
    if args.daily_hours:
        cfg["daily_snapshot_hours"] = args.daily_hours

    if args.report:
        build_report(cfg, read_jsonl(HISTORY_PATH), read_jsonl(CHANGES_PATH))
        print(f"Rapport régénéré : {REPORT_PATH}")
        return 0

    return run_check(cfg, notify_on_change=not args.no_notify)


if __name__ == "__main__":
    sys.exit(main())
