"""Changements notables depuis la veille, hors pluie et vent : bloc ajouté à la fin du résumé du matin, et /changes.

Entièrement local : l'historique de HA (10 jours) suffit, rien ne sort du Pi. Chaque jour de 24 h (le dernier, puis les 7 précédents) est réduit à quelques chiffres ;
le dernier jour est jugé contre l'HABITUEL, la médiane des jours précédents, et pas seulement contre la veille : un dimanche froid ne fait pas une alerte, un salon à 12 °C
alors qu'il est d'habitude à 19 °C, si. Un écart n'est signalé que s'il dépasse un seuil absolu ET sort de la variation normale du capteur (3 écarts absolus médians).
  • température et humidité INTÉRIEURES (le capteur « outdoor » est ignoré), moyenne et amplitude ;
  • CO2 (lissé comme dans le résumé) : pic au-dessus de 1000 ppm ou moyenne nettement plus haute ; bruit : plus bruyant qu'à l'habitude (présence ?) ;
  • consommation des prises (kWh par jour) : doublée, tombée presque à zéro, ou apparue ;
  • TOUS LES AUTRES capteurs numériques (tension d'une prise, signal Wi-Fi ou Zigbee, CPU du Pi, débits…) : moyenne des dernières 24 h contre l'habituel, d'après les statistiques horaires de HA ;
  • appareils : nouveaux, disparus de HA, déconnectés ou reconnectés depuis la veille ; volume du routeur 4G.
  Jamais jugés : la météo extérieure (capteur « outdoor », vent, pluie, UV, soleil, pression, point de rosée) et les batteries (signalées à part).
config.json -> "changes": {"enabled": true, "baseline_days": 7, "temperature": 3.0, "humidity": 10, "co2_mean": 150, "co2_max": 1000, "noise": 6,
                           "energy_ratio": 2.0, "energy_min_kwh": 0.3, "data_ratio": 2.0, "max_lines": 8, "outdoor_words": ["outdoor"], "exclude": []}"""
import json
import os
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone

import summary
from common import CFG, HERE, fmt_bytes, norm

C = CFG.get("changes", {})
ENABLED = C.get("enabled", True)
BASE_DAYS = C.get("baseline_days", 7)
MIN_BASE = 3  # jours de comparaison minimum pour parler d'« habituel »
TEMP, HUM = C.get("temperature", 3.0), C.get("humidity", 10.0)
CO2_MEAN, CO2_MAX = C.get("co2_mean", 150.0), C.get("co2_max", 1000.0)
NOISE = C.get("noise", 6.0)
EN_RATIO, EN_MIN = C.get("energy_ratio", 2.0), C.get("energy_min_kwh", 0.3)
DATA_RATIO = C.get("data_ratio", 2.0)
MAX_LINES = C.get("max_lines", 14)
OUTDOOR = [norm(x) for x in C.get("outdoor_words", ["outdoor", "exterieur", "outside"])]
IGNORE = [norm(x) for x in C.get("exclude", [])]
GENERIC = C.get("generic", True)  # tous les autres capteurs numériques (tension, signal Wi-Fi, CPU du Pi, débit…) comparés à leur habituel
GENERIC_REL = C.get("generic_relative", 0.5)  # écart minimal : 50 % de l'habituel (en plus du seuil propre à l'unité et de la variation normale du capteur)
GENERIC_MAX = C.get("generic_max", 6)  # variations génériques affichées ; /changes les montre toutes
# Météo extérieure et grandeurs sans intérêt ici : jamais jugées (la météo d'intérieur de la station Ecowitt, « Indoor », reste jugée par les règles de température et d'humidité)
GENERIC_SKIP = ("outdoor", "exterieur", "outside", "wind", "gust", "rain", "pluie", "uv", "solar", "radiation", "lux", "illuminance", "pressure", "pression",
                "dew", "feels", "windchill", "vapour", "vapor", "lightning", "batter", "vent$")
# Écart absolu minimal par unité : en dessous, une variation n'est que du bruit
FLOORS = {"°C": 3.0, "°F": 5.0, "%": 10.0, "dB": 6.0, "dBm": 8.0, "ppm": 150.0, "ppb": 50.0, "µg/m³": 15.0, "V": 8.0, "mV": 80.0, "A": 0.3, "W": 40.0, "lqi": 30.0}
SEEN = HERE / "devices_seen.json"  # {"devices": {id: {"n", "first"}}, "gone": {id: {"n", "t"}}} : nouveaux appareils et appareils retirés de HA
SKIP_WORDS = ("rain", "pluie", "wind", "gust", "vent$")


def has_word(low, words):
    """Un des `words` commence un mot du nom (« uv » dans « UV index », pas dans « nouveau »). Avec « $ » au bout, le mot entier : « vent$ » dans « vent moyen », pas dans « ventilation »."""
    return any(re.search(r"\b" + re.escape(w.rstrip("$")) + (r"\b" if w.endswith("$") else ""), low) for w in words)


def kind_of(name, unit):
    """Grandeur suivie d'un capteur, ou None (pluie et vent exclus, comme demandé)."""
    low = norm(name)
    if has_word(low, SKIP_WORDS) or any(w in low for w in IGNORE):
        return None
    if unit in ("°C", "°F") and summary.is_temperature(name, unit):
        return "temperature"
    if unit == "%" and "humidity" in low:
        return "humidity"
    if unit == "ppm" and ("carbon dioxide" in low or "co2" in low):
        return "co2"
    if unit == "dB" and "noise" in low:
        return "noise"
    if unit in summary.UNIT_KWH:
        return "energy"
    return None


def points(series):
    """[(heure, valeur ou None)] : None pour un état non numérique (unavailable), qui coupe la tenue de la valeur précédente."""
    out = []
    for st in series:
        try:
            t = summary.ts(st)
        except (ValueError, KeyError, TypeError):
            continue
        try:
            out.append((t, float(st["state"])))
        except (ValueError, KeyError, TypeError):
            out.append((t, None))
    return out


def day_stats(pts, a, b):
    """Réduit la fenêtre [a, b] : moyenne pondérée par le temps (HA n'enregistre que les changements), minimum, maximum, heure du maximum, valeurs. None si moins de 40 % couverts."""
    before = [p for p in pts if p[0] <= a]
    seq = ([(a, before[-1][1])] if before else []) + [p for p in pts if a < p[0] <= b]
    covered = weighted = 0.0
    for i, (t, v) in enumerate(seq):
        d = ((seq[i + 1][0] if i + 1 < len(seq) else b) - t).total_seconds()
        if v is not None and d > 0:
            covered += d
            weighted += v * d
    vals = [(v, t) for t, v in seq if v is not None]
    if not vals or covered / (b - a).total_seconds() < 0.4:
        return None
    top = max(vals)
    ordered = sorted(v for v, _ in vals)
    return {"mean": weighted / covered, "min": ordered[0], "max": top[0], "max_t": top[1], "p90": ordered[min(len(ordered) - 1, int(0.9 * len(ordered)))]}


def day_energy(series, unit, a, b):
    """kWh consommés dans [a, b] d'après un compteur cumulé ; None sans relevé."""
    pts = [(summary.ts(s), s) for s in series]
    rows = [s for t, s in pts if t <= a][-1:] + [s for t, s in pts if a < t <= b]
    return summary.consumed_kwh(rows, unit) if len(rows) >= 2 else None


def robust(base):
    """(médiane, écart absolu médian) d'une liste de jours."""
    med = statistics.median(base)
    return med, statistics.median(abs(x - med) for x in base)


def shifted(d, med, mad, threshold):
    """L'écart `d` dépasse le seuil absolu ET trois écarts absolus médians du capteur (sa variation normale)."""
    return abs(d) >= threshold and abs(d) >= 3 * 1.4826 * mad


def judge(kind, label, days, unit):
    """Messages [(priorité, texte)] pour un capteur ; days[0] = dernier jour, days[1:] = les jours de comparaison (None si trop peu de données)."""
    d0, base = days[0], [d for d in days[1:] if d is not None]
    if d0 is None or len(base) < MIN_BASE:
        return None  # historique insuffisant
    out = []
    if kind == "energy":
        med = statistics.median(base)
        yest = f", hier {days[1]:.2f}" if days[1] is not None else ""
        if d0 >= EN_RATIO * med and d0 - med >= EN_MIN and med >= 0.05:
            out.append((4, f"{label} : {d0:.2f} kWh, {d0 / med:.1f}× l'habituel ({med:.2f}{yest})"))
        elif med < 0.05 and d0 >= 0.2:
            out.append((4, f"{label} : {d0:.2f} kWh alors qu'il ne consommait pas d'habitude"))
        elif med >= EN_MIN and d0 <= 0.25 * med and med - d0 >= EN_MIN:
            out.append((4, f"{label} : {d0:.2f} kWh seulement, habituellement {med:.2f}{yest}" + (" (arrêté ?)" if d0 < 0.02 else "")))
        return out
    means = [d["mean"] for d in base]
    med, mad = robust(means)
    delta = d0["mean"] - med
    yest = days[1]["mean"] if days[1] else None
    ctx = f"habituel {med:.1f}" + (f", hier {yest:.1f}" if yest is not None else "")
    if kind == "temperature":
        r0, rmed = d0["max"] - d0["min"], statistics.median(d["max"] - d["min"] for d in base)
        if shifted(delta, med, mad, TEMP):
            out.append((3, f"{label} : {d0['mean']:.1f} °C en moyenne, {delta:+.1f} °C ({ctx})"))
        elif r0 >= max(2 * rmed, rmed + 5):
            out.append((3, f"{label} : amplitude de {r0:.1f} °C ({d0['min']:.1f} à {d0['max']:.1f}), habituellement {rmed:.1f}"))
    elif kind == "humidity":
        if shifted(delta, med, mad, HUM):
            out.append((3, f"{label} : {d0['mean']:.0f} % en moyenne, {delta:+.0f} points (habituel {med:.0f}" + (f", hier {yest:.0f})" if yest is not None else ")")))
    elif kind == "co2":
        if d0["max"] >= CO2_MAX:
            out.append((1, f"{label} : pic à {d0['max']:.0f} ppm à {d0['max_t']:%Hh%M}, moyenne {d0['mean']:.0f} (habituel {med:.0f})"))
        elif shifted(delta, med, mad, CO2_MEAN):
            out.append((2, f"{label} : {d0['mean']:.0f} ppm en moyenne, {delta:+.0f} ppm (habituel {med:.0f}, hier {yest:.0f})" if yest is not None
                        else f"{label} : {d0['mean']:.0f} ppm en moyenne, {delta:+.0f} ppm (habituel {med:.0f})"))
    elif kind == "noise":
        p90med = statistics.median(d["p90"] for d in base)
        if shifted(delta, med, mad, NOISE) or d0["p90"] - p90med >= NOISE + 3:
            out.append((2, f"{label} : plus bruyant, {d0['mean']:.0f} dB en moyenne ({delta:+.0f} dB), pics à {d0['max']:.0f} dB (habituel {med:.0f}, pics {p90med:.0f}) : présence ?"))
    return out


def label_of(eid, name, dmap, kind):
    """Nom lisible : l'appareil (sans « Netatmo Weather Station - ») et la grandeur."""
    dev = (dmap.get(eid) or {}).get("n") or name
    dev = dev.rsplit(" - ", 1)[-1]
    word = {"temperature": "température", "humidity": "humidité", "co2": "CO2", "noise": "bruit", "energy": "énergie"}[kind]
    return dev if kind == "energy" else f"{dev} ({word})"


def sensor_changes(sts, dmap, now):
    """-> (messages, nombre de capteurs jugés, nombre sans historique suffisant)."""
    ents = summary.discover(sts)
    wanted = {}
    for eid, (name, unit) in ents.items():
        k = kind_of(name, unit) if eid.startswith("sensor.") else None
        if k and not (k in ("temperature", "humidity") and any(w in norm(name) for w in OUTDOOR)):
            wanted[eid] = (name, unit, k)
    if not wanted:
        return [], 0, 0
    hist = summary.history(list(wanted), now - timedelta(days=BASE_DAYS + 1), now)
    msgs, judged, short = [], 0, 0
    edges = [now - timedelta(days=k) for k in range(BASE_DAYS + 2)]  # edges[k] : fin du jour k
    for eid, (name, unit, k) in wanted.items():
        series = hist.get(eid, [])
        if not series:
            continue
        label = label_of(eid, name, dmap, k)
        if k == "energy":
            days = [day_energy(series, unit, edges[i + 1], edges[i]) for i in range(BASE_DAYS + 1)]
        else:
            if k == "temperature":
                series, unit = summary.to_celsius(series, unit)
            m = summary.smooth_minutes(name)
            if m:
                series = summary.smooth_series(series, m)
            pts = points(series)
            days = [day_stats(pts, edges[i + 1], edges[i]) for i in range(BASE_DAYS + 1)]
        res = judge(k, label, days, unit)
        if res is None:
            short += 1
            continue
        judged += 1
        msgs += res
    return msgs, judged, short


def judge_generic(label, unit, days):
    """Variation d'un capteur quelconque : -> [] (rien), None (historique insuffisant) ou [(priorité, texte)]. Il faut un écart d'au moins le seuil absolu de l'unité (ou, sans seuil connu,
    50 % de l'habituel) ET quatre écarts absolus médians du capteur ; plus le dépassement est grand, plus la ligne monte."""
    d0, base = days[0], [d for d in days[1:] if d is not None]
    if d0 is None or len(base) < MIN_BASE:
        return None
    med, mad = robust(base)
    delta = d0 - med
    if unit not in FLOORS and max(abs(d0), abs(med)) < 1.0:
        return []  # grandeur minuscule dont on ne connaît pas l'échelle
    # unité connue : son seuil absolu (un signal de -55 à -78 dBm est une vraie dégradation, mais pas 50 % du chiffre) ; sinon un écart relatif
    thr = max(FLOORS[unit] if unit in FLOORS else GENERIC_REL * abs(med), 4 * 1.4826 * mad)
    if thr <= 0 or abs(delta) < thr:
        return []
    pct = f" ({delta / abs(med) * 100:+.0f} %)" if med else ""
    sep = "" if unit in ("%", "°C", "°F") else " "
    return [(6 - min(abs(delta) / thr, 50) / 100, f"{label} : {d0:.3g}{sep}{unit} en moyenne, {delta:+.3g}{pct} vs habituel {med:.3g}")]


def generic_changes(sts, dmap, now, detail=False):
    """Les capteurs que les règles ci-dessus ne couvrent pas (tension d'une prise, signal Wi-Fi ou Zigbee, CPU du Pi, débit…), hors météo extérieure : moyenne des dernières 24 h comparée
    à celle des jours précédents, d'après les statistiques horaires de HA (une seule requête, tous les capteurs ; seuls ceux qui ont une state_class en ont)."""
    typed_energy = {(dmap.get(s["entity_id"]) or {}).get("d") for s in sts if s["entity_id"].startswith("sensor.")
                    and kind_of(s.get("attributes", {}).get("friendly_name", ""), s.get("attributes", {}).get("unit_of_measurement")) == "energy"} - {None}
    cands = {}
    for s in sts:
        eid, a = s["entity_id"], s.get("attributes", {})
        unit, name = a.get("unit_of_measurement"), a.get("friendly_name", s["entity_id"])
        if (not eid.startswith("sensor.") or not unit or a.get("state_class") != "measurement" or summary.is_ghost(s)
                or kind_of(name, unit) or has_word(norm(name), GENERIC_SKIP) or any(w in norm(name) for w in IGNORE)):
            continue
        if unit in ("W", "A") and (dmap.get(eid) or {}).get("d") in typed_energy:
            continue  # la consommation (kWh) de cette prise le dit déjà
        cands[eid] = (name, unit)
    if not cands:
        return [], 0, 0
    import hastats
    end = now.replace(minute=0, second=0, microsecond=0)
    rows = hastats.statistics(summary.HA, CFG["ha_token"], list(cands), end - timedelta(days=BASE_DAYS + 1), end, "hour")
    edges = [end.astimezone().replace(tzinfo=None) - timedelta(days=k) for k in range(BASE_DAYS + 2)]
    msgs, judged, short = [], 0, 0
    for eid, (name, unit) in cands.items():
        series = [(t, m) for t, m, _, _ in rows.get(eid, []) if m is not None]
        days = []
        for i in range(BASE_DAYS + 1):
            vals = [m for t, m in series if edges[i + 1] <= t < edges[i]]
            days.append(sum(vals) / len(vals) if len(vals) >= 12 else None)
        res = judge_generic(name.split(" - ", 1)[-1], unit, days)
        if res is None:
            short += 1
        else:
            judged += 1
            msgs += res
    msgs.sort(key=lambda m: m[0])
    if not detail and len(msgs) > GENERIC_MAX:
        msgs = msgs[:GENERIC_MAX] + [(6.9, f"… et {len(msgs) - GENERIC_MAX} autre(s) variation(s) de capteurs : /changes")]
    return msgs, judged, short


def _read(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def device_changes(cur, dmap, now):
    """Appareils nouveaux ou retirés de HA depuis un jour (mémorisés dans devices_seen.json, la première exécution ne fait que noter l'existant)."""
    present = {}
    for e, st in cur.items():
        d = (dmap.get(e) or {}).get("d")
        if d:
            present.setdefault(d, (dmap[e].get("n") or d))
    seen = _read(SEEN, None)
    first_run = not isinstance(seen, dict) or "devices" not in seen
    devices = {} if first_run else seen["devices"]
    gone = {} if first_run else seen.get("gone", {})
    stamp = now.isoformat(timespec="seconds")
    for d, n in present.items():
        if d not in devices:
            devices[d] = {"n": n, "first": stamp if not first_run else "1970-01-01T00:00:00+00:00"}
            gone.pop(d, None)
    for d in [d for d in devices if d not in present]:
        gone[d] = {"n": devices.pop(d)["n"], "t": stamp}
    recent = (now - timedelta(hours=26)).isoformat()
    msgs = [(0, f"🆕 Nouvel appareil dans HA : {v['n']}") for d, v in devices.items() if v["first"] >= recent and not first_run]
    msgs += [(0, f"🗑 Appareil retiré de HA : {v['n']}") for v in gone.values() if v["t"] >= recent]
    gone = {d: v for d, v in gone.items() if v["t"] >= (now - timedelta(days=30)).isoformat()}
    try:
        tmp = SEEN.with_suffix(".tmp")
        tmp.write_text(json.dumps({"devices": devices, "gone": gone}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, SEEN)
    except OSError as e:
        print(f"devices_seen.json non écrit : {e}", file=sys.stderr)
    return msgs


def short_name(n):
    """« Netatmo Weather station - Garage » -> « Netatmo Garage » (le seul « Garage » se confondrait avec la prise Garage2)."""
    parts = n.split(" - ")
    return f"{parts[0].split()[0]} {parts[-1]}" if len(parts) > 1 else n


def link_changes(skip=()):
    """Appareils DÉCONNECTÉS ou RECONNECTÉS depuis la veille : la disponibilité des dernières 24 h comparée à celle des 24 h d'avant. Un appareil muet depuis des jours n'est pas un changement : il reste
    dans la section « Sans nouvelles » du résumé. Trois appareils ou plus qui changent ensemble sont regroupés en une ligne (même cause probable)."""
    import availability
    a24, a48 = availability.compute(24), availability.compute(48)
    lost, back = [], []
    for name, r in a24.items():
        r48 = a48.get(name)
        if not r48 or name in skip:
            continue
        p0, p1 = r["pct"], 2 * r48["pct"] - r["pct"]  # disponibilité d'aujourd'hui et de la veille (24 à 48 h)
        if p1 >= 90 and p0 <= 60:
            lost.append((name, p0, p1))
        elif p0 >= 90 and p1 <= 50:
            back.append((name, p0, p1))
    out = []
    for group, icon, word in ((lost, "📴", "déconnecté"), (back, "📶", "reconnecté")):
        if len(group) >= 3:
            lows = sorted(p for _, p, _ in group)
            out.append((0, f"{icon} {len(group)} appareils {word}s depuis la veille : {', '.join(sorted(short_name(n) for n, _, _ in group))} "
                           f"(disponibles {lows[0]:.0f} à {lows[-1]:.0f} % des dernières 24 h, contre au moins {min(100, min(p for _, _, p in group)):.0f} % la veille) : même cause ?"))
        else:
            out += [(0, f"{icon} {short_name(n)} : {word}, disponible {p0:.0f} % des dernières 24 h contre {p1:.0f} % la veille") for n, p0, p1 in group]
    return out


def data_change(now):
    """Volume du routeur 4G d'hier comparé à l'habituel."""
    import routercount
    rows = routercount.load()
    today = now.astimezone().date()
    vols = [routercount.day_volume(today - timedelta(days=k), rows) for k in range(1, BASE_DAYS + 2)]
    base = [v for v in vols[1:] if v is not None]
    if vols[0] is None or len(base) < MIN_BASE:
        return []
    med = statistics.median(base)
    if vols[0] >= DATA_RATIO * med and vols[0] - med >= 50e6:
        return [(5, f"📡 Routeur 4G : {fmt_bytes(vols[0])} hier, {vols[0] / med:.1f}× l'habituel ({fmt_bytes(med)}) : un appareil consomme de la data ?")]
    return []


def _when(t, today):
    return f"{t:%Hh%M}" + ("" if t.date() == today else " hier")


def event_changes(now):
    """Ce qui s'est passé sur l'installation elle-même dans les dernières 24 h, le plus important de la journée : arrêts du Pi (propre ou brutal), redémarrages de HA seul,
    prises remises en marche automatiquement. Le Pi vient du suivi du listener ; à défaut (suivi récent), de son temps de marche."""
    import outages
    import switchrestore
    local = now.astimezone()
    today, start = local.date(), now - timedelta(hours=24)
    out = []
    downs = outages.pi_downs(start, now)
    for d, b, clean in downs:
        dl, bl = d.astimezone(), b.astimezone()
        how = "arrêt demandé" if clean else "arrêt brutal, coupure de courant ou plantage"
        if b > d:
            out.append((-3, f"⏻ Pi redémarré à {_when(bl, today)} : arrêté depuis {dl:%Hh%M}, {how}"))
        else:
            out.append((-3, f"⏻ Pi arrêté vers {_when(dl, today)}, retour non daté : {how}"))
    if not downs:
        up = outages.uptime()
        if up is not None and up < 24 * 3600:
            booted = local - timedelta(seconds=up)
            out.append((-3, f"⏻ Pi redémarré à {_when(booted, today)} (il y a {up / 3600:.0f} h)"))
    covered = [(d, b + timedelta(minutes=6)) for d, b, _ in downs]
    for d, b in outages.ha_downs(start, now):
        if not any(s <= b <= e for s, e in covered):  # un arrêt de HA pendant celui du Pi n'est pas répété
            out.append((-2, f"🔄 Home Assistant redémarré à {_when(b.astimezone(), today)} (injoignable {max(1, round((b - d).total_seconds() / 60))} min)"))
    nets = outages.net_downs(start, now)
    for d, b, rebooted in nets:
        mins = max(1, round((b - d).total_seconds() / 60))
        out.append((-2.5, f"📶 Internet coupé de {_when(d.astimezone(), today)} à {b.astimezone():%Hh%M} ({mins} min)" + (", modem 4G redémarré automatiquement" if rebooted else "")))
    for t in outages.modem_restarts(start, now):  # redémarrage du modem (à la demande ou automatique) qui n'est dans aucune coupure notée
        if not any(d - timedelta(minutes=2) <= t <= b + timedelta(minutes=2) for d, b, _ in nets):
            out.append((-2.4, f"📶 Modem 4G redémarré à {_when(t.astimezone(), today)}"))
    cut = (local - timedelta(hours=24)).replace(tzinfo=None).isoformat()
    for key, rec in switchrestore.load().items():
        if rec.get("ok") and rec.get("t", "") >= cut:
            name = rec.get("n") or key.split("|")[0].split(".", 1)[-1]
            out.append((-1, f"↩️ {name} : remise en marche automatiquement à {_when(datetime.fromisoformat(rec['t']), today)}, elle était allumée avant la coupure"))
    return out


def collect(skip_names=(), detail=False):
    """-> (messages triés [(priorité, texte)], nombre de capteurs jugés, nombre sans historique)."""
    now = datetime.now(timezone.utc)
    sts = summary.states()
    cur = {s["entity_id"]: s for s in sts}
    try:
        dmap = summary.devices_map()
    except Exception:
        dmap = {}
    msgs, judged, short = [], 0, 0
    for step, fn in (("arrêts", lambda: (event_changes(now), 0, 0)), ("capteurs", lambda: sensor_changes(sts, dmap, now)),
                     ("variations", lambda: generic_changes(sts, dmap, now, detail) if GENERIC else ([], 0, 0)), ("appareils", lambda: (device_changes(cur, dmap, now), 0, 0)),
                     ("liaisons", lambda: (link_changes(set(skip_names)), 0, 0)), ("data", lambda: (data_change(now), 0, 0))):
        try:  # chaque volet est indépendant : un échec n'enlève pas les autres
            m, j, s = fn()
            msgs, judged, short = msgs + m, judged + j, short + s
        except Exception as e:
            print(f"changements ({step}) impossibles : {type(e).__name__}: {e}", file=sys.stderr)
    return sorted(msgs, key=lambda m: m[0]), judged, short


def text(skip_names=(), detail=False, extra=()):
    """Le bloc « Highlights du jour » en tête du résumé : ce qui est arrivé à l'installation (arrêts du Pi et de HA, prises remises en marche), les appareils muets, l'alimentation,
    les batteries et tensions (`extra`, fournis par le résumé), puis les changements vs l'habituel. Une ligne quand il n'y a rien."""
    if not ENABLED:
        return ""
    msgs, judged, short = collect(skip_names, detail)
    msgs = sorted(msgs + list(extra), key=lambda m: m[0])
    if msgs:
        head = f"🔎 Highlights du jour (vs hier et les {BASE_DAYS} jours précédents, hors météo extérieure)"
        shown = msgs if detail else msgs[:MAX_LINES]
        out = [head] + [f"• {t}" for _, t in shown]
        if len(msgs) > len(shown):
            out.append(f"• … et {len(msgs) - len(shown)} autre(s) : /changes")
        if judged == 0:
            out.append(f"ℹ️ Comparaison avec la veille impossible : historique de HA insuffisant ({short} capteur(s) sans {MIN_BASE} jours de relevés)")
        return "\n".join(out)
    if judged == 0:
        return f"🔎 Comparaison avec la veille impossible : historique de HA insuffisant ({short} capteur(s) sans {MIN_BASE} jours de relevés)."
    return f"🔎 Highlights du jour : rien de notable vs hier et les {BASE_DAYS} jours précédents ({judged} capteurs : température, humidité, CO2, bruit, consommation, tensions, signaux, débits… ; appareils ; data 4G)"


if __name__ == "__main__":
    print(text(detail=True))
