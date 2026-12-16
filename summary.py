#!/usr/bin/env python3
"""Résumé matinal Home Assistant -> Telegram (stdlib uniquement).

Découvre toutes les entités via /api/states, puis résume selon le type :
  sensor numérique  -> min / max (avec l'heure) / valeur actuelle
  binary_sensor     -> nombre d'alertes (passages à "on") + heures
  switch / light /
  input_boolean     -> nombre de cycles (on -> off) + heures de départ
"""
import json
import math
import os
import re
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common import CFG, HERE, count, cycle_info, data_block, fmt_bytes, heartbeat, id_list, load_state, log_net, norm

HA = CFG.get("ha_url", "http://127.0.0.1:8123")
AUTH = {"Authorization": f"Bearer {CFG['ha_token']}"}
HOURS = CFG.get("hours", 24)
DOMAINS = CFG.get("domains", ["sensor", "binary_sensor", "switch", "light", "input_boolean"])
EXCLUDE = CFG.get("exclude", [])
MAX_TIMES = 5  # au-delà, on n'affiche plus la liste des heures
VOLT_RANGE = CFG.get("summary", {}).get("voltage_range", [195, 255])  # V : la tension n'est signalée que hors de cette plage
_SUM = CFG.get("summary", {})
# Résumé du matin seulement (/update all et /update <mot> montrent tout) :
HIDE_NAMES = [norm(x) for x in _SUM.get("hide", [  # capteurs masqués : texte contenu dans le nom de l'entité
    "dewpoint", "hourly rain", "rain rate", "relative pressure", "solar lux", "solar radiation", "total rain",
    "vapour pressure deficit", "weekly rain", "yearly rain", "feels like", "windchill", "wind chill"])]
# Alertes ignorées tant qu'il y en a moins que `min` sur la fenêtre (ex. « Connectivity » : une ou deux micro-coupures ne méritent pas une ligne)
MIN_ALERTS = [{"match": norm(m["match"]), "min": m.get("min", 3)}
              for m in _SUM.get("min_alerts", [{"match": "connectivity", "min": 3}])]
# Blocs de lignes qui restent groupées, dans cet ordre. Modes : « line » = la ligne habituelle (variation et heures),
# « max » = valeur maximale sur la fenêtre et son heure, « current » = valeur actuelle seulement,
# « yesterday » = valeur maximale de la veille (minuit à minuit), « yesterday_changed » = idem, seulement si elle diffère de celle d'avant-hier.
BLOCKS = [{"title": b["title"], "lines": [{"match": norm(x["match"]), "mode": x.get("mode", "max")} for x in b["lines"]]}
          for b in _SUM.get("blocks", [{"title": "Wind", "lines": [
              {"match": "wind speed", "mode": "line"}, {"match": "wind gust", "mode": "line"},
              {"match": "max daily gust", "mode": "yesterday_changed"}, {"match": "wind direction", "mode": "line"}]}])]
# Lignes masquées quand leur valeur est nulle : « current » = valeur actuelle à 0, « window » = 0 pendant toute la fenêtre.
HIDE_ZERO = [{"match": norm(h["match"]), "when": h.get("when", "current")}
             for h in _SUM.get("hide_if_zero", [{"match": "event rain", "when": "current"}])]
# Groupes de capteurs affichés à la suite les uns des autres, dans cet ordre (le groupe se place où le 1er serait par ordre alphabétique) :
ORDER = [[norm(x) for x in g] for g in _SUM.get("order", [["monthly rain", "event rain"]])]
# Annexe affichée à côté d'un capteur principal du même appareil : mode « range » = plage entre parenthèses ; mode
# « yesterday » = total de la veille (« Monthly Rain : 10.4mm (daily 1.5mm hier) », « (-) » s'il n'a pas plu).
ANNOTATE = [{"entity": norm(a["entity"]), "with": norm(a["with"]), "label": a.get("label", ""), "mode": a.get("mode", "range")}
            for a in _SUM.get("annotate", [
                {"entity": "indoor temperature", "with": "indoor dewpoint", "label": "dew point", "mode": "range"},
                {"entity": "monthly rain", "with": "daily rain", "label": "", "mode": "yesterday"}])]
# Volume échangé calculé en intégrant les débits relevés par HA (un relevé toutes les 30 s ; une caméra Wi-Fi y apparaît). Valeur MINIMALE : un appel vidéo
# Teams de 30 min (Wi-Fi + routeur) n'y apparaît pas du tout, et l'opérateur compte davantage. `"traffic_volume": false` ne garde que les pics.
TRAFFIC_VOLUME = CFG.get("summary", {}).get("traffic_volume", True)
HOLD_MAX = 120  # s : un débit relevé ne vaut pas plus longtemps (trou de données de HA)
# Avertissement « sans nouvelles » : un appareil dont tous les capteurs de mesure (hors batterie) se taisent depuis plus de STALE_HOURS.
# `stale_ignore` : textes dans le nom de l'appareil à ne jamais signaler. Mettre `stale_hours` à 0 désactive l'avertissement.
STALE_HOURS = CFG.get("summary", {}).get("stale_hours", 6)
STALE_IGNORE = [norm(x) for x in CFG.get("summary", {}).get("stale_ignore", [])]
ATTACH = CFG.get("summary", {}).get("attach", {})  # {entity_id: nom d'appareil} : rattache une entité sans appareil à un bloc
RATE_BYTES = {"B/s": 1, "KB/s": 1e3, "kB/s": 1e3, "KiB/s": 1024, "MB/s": 1e6, "MiB/s": 1024 ** 2, "GB/s": 1e9,
              "GiB/s": 1024 ** 3, "bit/s": 1 / 8, "kbit/s": 125, "Mbit/s": 125e3, "Gbit/s": 125e6}  # octets par seconde
DETECTOR_WORDS = ("motion", "mouvement", "pir", "camera", "detecteur", "presence")
UNIT_KWH = {"kWh": 1.0, "Wh": 0.001, "MWh": 1000.0}
HIDE_UNAVAILABLE = CFG.get("hide_unavailable", True)  # /list et /update all : masquer les entités indisponibles
SEND_RETRY_DELAY = 15  # s entre deux essais d'envoi Telegram (DNS / réseau 4G qui flanche)


def http(url, headers=None, data=None):
    req = urllib.request.Request(url, headers=headers or {}, data=data)
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
        if not url.startswith(HA):  # trafic internet : on compte
            count(sent=len(data or b"") + len(str(req.header_items())) + 200,
                  recv=len(raw) + len(str(r.headers)), new_connection=True)
        return json.loads(raw)


def ts(state):
    return datetime.fromisoformat(state.get("last_changed") or state["last_updated"]).astimezone()


def hm(dt):
    return f"{dt:%Hh%M}"


def states():
    """Tous les états HA, triés par entity_id."""
    return sorted(http(f"{HA}/api/states", AUTH), key=lambda s: s["entity_id"])


def is_ghost(s):
    """Entité fantôme : connue du registre mais son intégration n'est pas chargée (HA la marque `restored`)."""
    return bool(s.get("attributes", {}).get("restored"))


def snapshot():
    """États à afficher dans /list et /update all, et nombre d'entités masquées.

    Les entités désactivées dans Home Assistant (entité ou intégration) n'existent pas dans son API : elles
    sont déjà absentes. On écarte en plus les fantômes `restored` et, sauf `hide_unavailable: false`,
    les entités actuellement indisponibles."""
    keep, hidden = [], 0
    for s in states():
        if is_ghost(s) or (HIDE_UNAVAILABLE and s["state"] == "unavailable"):
            hidden += 1
        else:
            keep.append(s)
    return keep, hidden


def reported_at(s):
    """Dernière nouvelle de l'entité : `last_reported` (même sans changement de valeur) si HA le fournit."""
    return datetime.fromisoformat(s.get("last_reported") or s.get("last_updated") or s["last_changed"]).astimezone()


def fmt_age(h):
    return f"{h * 60:.0f} min" if h < 1 else f"{h:.0f} h" if h < 48 else f"{h / 24:.0f} j"


def stale_text(hours=24.0):
    """/stale : entités sans nouvelle depuis au moins `hours` h (appareils absents ou à nettoyer), toutes confondues."""
    now = datetime.now().astimezone()
    rows = []
    for s in states():
        age = (now - reported_at(s)).total_seconds() / 3600
        if age >= hours:
            a = s.get("attributes", {})
            rows.append((age, f"• {a.get('friendly_name', s['entity_id'])}  ({s['entity_id']}) : {s['state']}, "
                              f"sans nouvelle depuis {fmt_age(age)}" + (" 👻" if is_ghost(s) else "")))
    if not rows:
        return f"✅ Aucune entité sans nouvelle depuis plus de {hours:g} h."
    out = [f"🕸 {len(rows)} entité{'s' if len(rows) > 1 else ''} sans nouvelle depuis ≥ {hours:g} h"
           " (👻 = fantôme, intégration non chargée)"]
    out += [line for _, line in sorted(rows, reverse=True)]
    out.append("\nPour les retirer : Home Assistant → Settings → Devices & services → désactiver l'intégration "
               "concernée. Un appareil qui n'émet que rarement (porte, bouton) peut figurer ici sans être mort.")
    return "\n".join(out)


def silent_devices(sts, dmap, hours=None):
    """Appareils de mesure silencieux : [(âge en heures, nom, date de la dernière nouvelle)], du plus ancien au plus récent.
    Un appareil est « de mesure » s'il a au moins un capteur à relevés réguliers (state_class=measurement, batterie exclue) ;
    il est silencieux quand le plus récent de ces capteurs n'a pas donné signe de vie depuis `hours` h. Un appareil qui n'émet
    que sur événement (porte, mouvement, bouton) n'est donc jamais signalé."""
    hours = STALE_HOURS if hours is None else hours
    if not hours:
        return []
    now = datetime.now().astimezone()
    vacuums = {r["d"] for e, r in dmap.items() if e.startswith("vacuum.") and r.get("d")}  # leurs compteurs ne bougent qu'après un ménage
    last = {}
    for s in sts:
        info = dmap.get(s["entity_id"]) or {}
        a = s.get("attributes", {})
        if not info.get("d") or info["d"] in vacuums or not s["entity_id"].startswith("sensor.") or a.get("state_class") != "measurement":
            continue
        if is_battery(a.get("friendly_name", "")) or is_ghost(s):
            continue
        t = reported_at(s)
        key = info["d"]
        if key not in last or t > last[key][0]:
            last[key] = (t, info.get("n") or key)
    out = []
    for key, (t, name) in last.items():
        age = (now - t).total_seconds() / 3600
        if age >= hours and not any(x in norm(name) for x in STALE_IGNORE):
            out.append((age, name, t, key))
    return sorted(out, reverse=True)


SEEN_FILE = HERE / "monitored_seen.json"  # {entity_id: {"n": nom, "t": dernière fois vue en état de marche}} : caméras et entités armables
MONITOR_IGNORE = [norm(x) for x in _SUM.get("monitored_ignore", [])]  # entity_id (ou texte) de caméras à ne jamais signaler


def configured_armed():
    """Entités listées une par une dans la config « arm » (groupes et surnoms) : attendues même si elles ont disparu de HA."""
    try:
        import arm  # import tardif : arm importe summary
        ids = set()
        for g in arm.groups().values():
            ids.update(e for e in g.get("entities", []) if isinstance(e, str))
        for _, ents in arm.nicknames().values():
            ids.update(ents)
        return ids
    except Exception as e:
        print(f"entités armables de la config illisibles : {type(e).__name__}: {e}", file=sys.stderr)
        return set()


def monitored_missing(cur, armed, dmap=None, hours=None):
    """Ce qu'on attend et qui n'est plus utilisable : [(nom, raison, dernière fois vu)].
    • APPAREILS qui marchaient (capteur de mesure ou caméra utilisable) et dont toutes les entités sont maintenant « fantômes » : leur intégration
      (Netatmo après un redémarrage du Pi…) ne s'est pas rechargée. Le résumé les écarte sans un mot, et « Sans nouvelles » ignore les fantômes.
    • CAMÉRAS (camera.*) et entités armables : introuvables dans HA, fantômes, ou indisponibles depuis `hours` h (stale_hours ; une micro-coupure est normale).
    monitored_seen.json retient ce qui a déjà marché : les fantômes d'une ancienne installation, jamais vus en état de marche, ne sont pas signalés."""
    hours = STALE_HOURS if hours is None else hours
    if not hours:
        return []
    dmap = dmap or {}
    now = datetime.now().astimezone()
    try:
        seen = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        seen = {}
    seen = seen if isinstance(seen, dict) else {}
    stamp = now.isoformat(timespec="seconds")
    watched = lambda e: (e.split(".")[0] == "camera" or e in armed) and not any(e.startswith(p) for p in EXCLUDE)
    working, dev_ok, dev_ghost, dev_name = set(), set(), set(), {}
    for e, st in cur.items():
        a = st.get("attributes", {})
        d = (dmap.get(e) or {}).get("d")
        if d:
            dev_name.setdefault(d, dmap[e].get("n") or d)
        if is_ghost(st):
            if d:
                dev_ghost.add(d)
            continue
        if st["state"] in ("unavailable", "unknown"):
            continue
        measures = e.startswith("sensor.") and a.get("state_class") == "measurement" and not is_battery(a.get("friendly_name", ""))
        if watched(e):
            seen[e] = {"n": a.get("friendly_name", e), "t": stamp}
            working.add(e)
        if d and (watched(e) or measures):
            dev_ok.add(d)
            seen["dev:" + d] = {"n": dev_name[d], "t": stamp}
    ignored = lambda *names: any(x in norm(n) for x in MONITOR_IGNORE for n in names if n)
    when = lambda k: datetime.fromisoformat(seen[k]["t"]).astimezone() if seen.get(k, {}).get("t") else None
    rows, flagged = [], set()
    for key in sorted(k for k in seen if k.startswith("dev:")):
        d = key[4:]
        if d in dev_ghost and d not in dev_ok and not ignored(seen[key].get("n")):
            flagged.add(d)
            rows.append((seen[key].get("n") or d, "intégration non chargée dans HA", when(key)))
    for e in sorted({k for k in seen if not k.startswith("dev:")} | configured_armed() | {e for e in cur if watched(e)}):
        st = cur.get(e)
        name = (st or {}).get("attributes", {}).get("friendly_name") or seen.get(e, {}).get("n") or e
        if e in working or (dmap.get(e) or {}).get("d") in flagged or ignored(e, name):
            continue
        if st is None:
            reason = "introuvable dans HA"
        elif is_ghost(st):
            reason = "intégration non chargée dans HA"
        else:
            since = datetime.fromisoformat(st["last_changed"]).astimezone()
            age = (now - since).total_seconds() / 3600
            if age < hours:
                continue
            reason = f"indisponible depuis {since:%d/%m %Hh%M} ({fmt_age(age)})"
        rows.append((name, reason, when(e)))
    try:  # écriture atomique : le listener et le cron peuvent tourner en même temps
        tmp = SEEN_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(seen, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, SEEN_FILE)
    except OSError as e:
        print(f"monitored_seen.json non écrit : {e}", file=sys.stderr)
    return sorted(rows, key=lambda r: r[0].lower())


def silent_lines(rows, missing=()):
    """Les « sans nouvelles » en lignes pour le bloc « Highlights » : un appareil par ligne ; plusieurs muets depuis la même minute (à 5 min près) sont regroupés,
    c'est le signe d'une même cause : un circuit ou une liaison tombé. `rows` : [(âge en h, nom, dernière nouvelle, id)] ; `missing` : [(nom, raison, dernière fois vu)]."""
    def short(n):  # « Netatmo Weather station - Garage » -> « Netatmo Garage » (le seul « Garage » se confondrait avec la prise Garage2)
        parts = n.split(" - ")
        return f"{parts[0].split()[0]} {parts[-1]}" if len(parts) > 1 else n
    clusters, cur = [], []
    for r in sorted(rows, key=lambda r: r[2]):
        if cur and r[2] - cur[-1][2] > timedelta(minutes=5):
            clusters.append(cur)
            cur = []
        cur.append(r)
    if cur:
        clusters.append(cur)
    out = []
    for c in reversed(clusters):  # les silences les plus récents d'abord : ce sont les plus actionnables
        if len(c) >= 2:
            names = ", ".join(sorted(short(r[1]) for r in c))
            out.append(f"📴 {len(c)} appareils muets depuis {c[0][2]:%d/%m %Hh%M} ({fmt_age(max(r[0] for r in c))}) : {names}. Même heure : un circuit ou une liaison tombé ?")
        else:
            age, name, t, _ = c[0]
            out.append(f"📴 {short(name)} : muet depuis {t:%d/%m %Hh%M} ({fmt_age(age)})")
    out += [f"📴 {name} : {reason}" + (f", vue le {t:%d/%m %Hh%M}" if t else "") for name, reason, t in missing]
    return out


def silent_text(rows, missing=()):
    if not rows and not missing:
        return ""
    def line(age, name, t):
        if age >= 24:  # silence long : juste le nom (sans le préfixe « Netatmo Weather station - ») et la durée
            return f"• {name.rsplit(' - ', 1)[-1]} - {fmt_age(age)}"
        return f"• {name} : aucune donnée depuis {t:%d/%m %Hh%M} ({fmt_age(age)})"
    lines = [line(age, name, t) for age, name, t, _ in rows]
    lines += [f"• {name} : {reason}" + (f", vue le {t:%d/%m %Hh%M}" if t else "") for name, reason, t in missing]
    return "\n\n⚠️ Sans nouvelles\n" + "\n".join(lines)


def hidden_note(hidden):
    plural = "s" if hidden > 1 else ""
    return (f"\nℹ️ {hidden} entité{plural} masquée{plural} (indisponible{plural} ou fantôme{plural} ; "
            "réglage « hide_unavailable »)") if hidden else ""


def discover(sts=None):
    """Entités à résumer : {entity_id: (nom, unité)}."""
    out = {}
    for s in (states() if sts is None else sts):
        eid = s["entity_id"]
        if is_ghost(s):
            continue
        dom = eid.split(".")[0]
        if dom not in DOMAINS or any(eid.startswith(p) for p in EXCLUDE):
            continue
        attrs = s.get("attributes", {})
        if dom == "sensor" and "unit_of_measurement" not in attrs:
            continue  # on ne garde que les capteurs numériques
        out[eid] = (attrs.get("friendly_name", eid), attrs.get("unit_of_measurement", ""))
    return out


# L'API REST de HA ne connaît pas les appareils (seulement les entités). Le moteur de templates, lui, fait le lien
# entité -> appareil : une seule requête locale renvoie, pour chaque entité, son appareil, fabricant, modèle et pièce.
DEVICE_TEMPLATE = """{% set ns = namespace(rows=[]) %}
{% for s in states %}
{% set d = device_id(s.entity_id) %}
{% set ns.rows = ns.rows + [{'e': s.entity_id, 'd': d, 'n': ((device_attr(d, 'name_by_user') or device_attr(d, 'name')) if d else none), 'm': (device_attr(d, 'manufacturer') if d else none), 'o': (device_attr(d, 'model') if d else none), 'a': area_name(s.entity_id)}] %}
{% endfor %}
{{ ns.rows | tojson }}"""


def devices_map():
    """{entity_id: {"d": id appareil ou None, "n": nom, "m": fabricant, "o": modèle, "a": pièce}}."""
    rows = http(f"{HA}/api/template", {**AUTH, "Content-Type": "application/json"},
                json.dumps({"template": DEVICE_TEMPLATE}).encode())
    return {r["e"]: r for r in rows}


HIDDEN_ATTRS = ("access_token", "entity_picture", "token", "password", "supported_features", "icon")  # secrets et bruit


def state_text(query, limit=12):
    """/state <mot> : état et attributs des entités dont le nom ou l'entity_id contient les mots (équivalent de
    Developer tools → States, pour qui ne l'a pas)."""
    tokens = norm(query).split()
    found = [s for s in states() if all(t in norm(s["entity_id"] + " " + s.get("attributes", {}).get("friendly_name", ""))
                                        for t in tokens)]
    if not found:
        return f"Aucune entité ne correspond à « {query} »."
    out = [f"🔎 {len(found)} entité{'s' if len(found) > 1 else ''} pour « {query} »"
           + (f" (les {limit} premières)" if len(found) > limit else "")]
    for s in sorted(found, key=lambda s: s["entity_id"])[:limit]:
        attrs = {k: v for k, v in s.get("attributes", {}).items() if k not in HIDDEN_ATTRS and k != "friendly_name"}
        out.append(f"\n{s['entity_id']} = {s['state']}  (depuis {ts(s):%d/%m %Hh%M})")
        if s.get("attributes", {}).get("friendly_name"):
            out.append(f"   nom : {s['attributes']['friendly_name']}")
        if attrs:
            out.append("   " + ", ".join(f"{k}={str(v)[:50]}" for k, v in list(attrs.items())[:10]))
    return "\n".join(out)


def list_flat_text():
    """/list all : toutes les entités, groupées par domaine, avec leur entity_id."""
    by_dom = defaultdict(list)
    keep, hidden = snapshot()
    for s in keep:
        eid = s["entity_id"]
        name = s.get("attributes", {}).get("friendly_name", eid)
        by_dom[eid.split(".")[0]].append(f"• {name}  ({eid})")
    out = [f"📋 {sum(len(v) for v in by_dom.values())} entités"]
    for dom, lines in sorted(by_dom.items()):
        out.append(f"\n[{dom}] {len(lines)}\n" + "\n".join(lines))
    return "\n".join(out) + hidden_note(hidden)


def list_text(query=None):
    """/list : les entités regroupées par appareil. /list <mot> : le détail des appareils dont le nom, le fabricant,
    le modèle, la pièce ou une entité contient <mot>."""
    keep, hidden = snapshot()
    try:
        dmap = devices_map()
    except Exception as e:  # HA ancien, template refusé... : on retombe sur la liste à plat
        print(f"regroupement par appareil impossible : {type(e).__name__}: {e}", file=sys.stderr)
        return list_flat_text() + "\n(regroupement par appareil indisponible, voir run.log)"

    devices, loose = {}, []   # appareil -> entités ; entités sans appareil
    for s in keep:
        info = dmap.get(s["entity_id"]) or {}
        if info.get("d"):
            devices.setdefault(info["d"], {"info": info, "ents": []})["ents"].append(s)
        else:
            loose.append(s)
    label = lambda i: i.get("n") or "Appareil sans nom"
    fname = lambda s: s.get("attributes", {}).get("friendly_name", s["entity_id"])
    dom = lambda s: s["entity_id"].split(".")[0]

    if query:
        q = query.lower()
        def match(info, ents):
            hay = " ".join(str(x or "") for x in (info.get("n"), info.get("m"), info.get("o"), info.get("a")))
            return q in hay.lower() or any(q in s["entity_id"].lower() or q in fname(s).lower() for s in ents)
        out = []
        for dev in sorted(devices.values(), key=lambda d: label(d["info"]).lower()):
            if match(dev["info"], dev["ents"]):
                i = dev["info"]
                maker = " · ".join(x for x in (i.get("m"), i.get("o")) if x)
                out.append(f"\n■ {label(i)}" + (f" ({maker})" if maker else "") + (f" — {i['a']}" if i.get("a") else ""))
                out += [f"  • {fname(s)}  ({s['entity_id']})" for s in sorted(dev["ents"], key=lambda s: s["entity_id"])]
        extra = [s for s in loose if q in s["entity_id"].lower() or q in fname(s).lower()]
        if extra:
            out.append("\n■ Sans appareil")
            out += [f"  • {fname(s)}  ({s['entity_id']})" for s in sorted(extra, key=lambda s: s["entity_id"])]
        return (f"🔎 « {query} »" + "".join(f"\n{l}" for l in out) if out else f"Aucun appareil ni entité ne correspond à « {query} ».") \
            + hidden_note(hidden)

    out = [f"📋 {len(devices)} appareil{'s' if len(devices) != 1 else ''} · {len(keep)} entités"
           + (f" (dont {len(loose)} sans appareil)" if loose else "")]
    for dev in sorted(devices.values(), key=lambda d: label(d["info"]).lower()):
        i, ents = dev["info"], dev["ents"]
        counts = ", ".join(f"{n} {d}" for d, n in sorted(Counter(dom(s) for s in ents).items(), key=lambda kv: -kv[1]))
        maker = " · ".join(x for x in (i.get("m"), i.get("o")) if x)
        out.append(f"• {label(i)}" + (f" ({maker})" if maker else "") + f" — {len(ents)} entité{'s' if len(ents) > 1 else ''} : {counts}")
    if loose:
        out.append("\nSans appareil (helpers, automations, soleil…) :")
        for d, n in sorted(Counter(dom(s) for s in loose).items(), key=lambda kv: -kv[1]):
            names = [fname(s) for s in loose if dom(s) == d]
            out.append(f"• {d} ({n}) : " + ", ".join(names[:6]) + ("…" if len(names) > 6 else ""))
    out.append("\n/list <mot> : détail d'un appareil · /list all : toutes les entités")
    return "\n".join(out) + hidden_note(hidden)


# Les noms HA sont le plus souvent en anglais : quelques mots français courants cherchent aussi leur équivalent anglais.
ALIASES = {"humidite": "humidity", "pression": "pressure", "vent": "wind", "pluie": "rain", "batterie": "battery",
           "bruit": "noise", "rafale": "gust", "tension": "voltage", "puissance": "power", "energie": "energy",
           "courant": "current", "mouvement": "motion", "luminosite": "illuminance", "camera": "camera",
           "dioxyde": "carbon dioxide", "co2": "carbon dioxide", "rosee": "dew"}


def all_states_text(query=None):
    """/update all : état actuel de toutes les entités, regroupées par appareil (puis par domaine pour celles sans appareil).
    /update <mots> : seulement celles dont le nom, l'entity_id, l'appareil, le modèle ou la pièce contient tous les mots,
    indisponibles comprises (utile pour comprendre pourquoi une mesure manque)."""
    keep, hidden = snapshot()
    try:
        dmap = devices_map()
    except Exception as e:  # sans registre d'appareils : tout est « sans appareil », groupé par domaine
        print(f"regroupement par appareil impossible : {type(e).__name__}: {e}", file=sys.stderr)
        dmap = {}
    if query:
        tokens = norm(query).split()

        def matches(s):
            i = dmap.get(s["entity_id"]) or {}
            blob = norm(" ".join(str(x) for x in (s["entity_id"], s.get("attributes", {}).get("friendly_name", ""),
                                                  i.get("n"), i.get("m"), i.get("o"), i.get("a")) if x))
            return all(t in blob or ALIASES.get(t, t) in blob for t in tokens)
        keep = [s for s in states() if matches(s) and not is_ghost(s)]
        hidden = 0
        if not keep:
            return f"Aucune entité ne correspond à « {query} »."
    devices, loose = {}, []
    for s in keep:
        info = dmap.get(s["entity_id"]) or {}
        if info.get("d"):
            devices.setdefault(info["d"], {"info": info, "ents": []})["ents"].append(s)
        else:
            loose.append(s)

    def value(s):
        a = s.get("attributes", {})
        if s["entity_id"].startswith("climate.") and s["state"] not in ("unknown", "unavailable"):  # thermostat : mesure et consigne sont des attributs
            bits = [f"preset « {a['preset_mode']} »" if a.get("preset_mode") else "", f"consigne {a['temperature']}°C" if a.get("temperature") is not None else "",
                    f"mesure {a['current_temperature']}°C" if a.get("current_temperature") is not None else "",
                    f"chauffe : {a['hvac_action']}" if a.get("hvac_action") else ""]
            return ", ".join([s["state"]] + [b for b in bits if b])
        return s["state"] + ("" if s["state"] in ("unknown", "unavailable") else a.get("unit_of_measurement", ""))

    out = [f"🔄 États au {datetime.now():%d/%m %Hh%M}"
           + (f" — {len(keep)} entité{'s' if len(keep) > 1 else ''} pour « {query} »" if query else "")]
    for dev in sorted(devices.values(), key=lambda d: (d["info"].get("n") or "").lower()):
        i = dev["info"]
        name = i.get("n") or "Appareil sans nom"
        maker = " · ".join(x for x in (i.get("m"), i.get("o")) if x)
        out.append(f"\n■ {name}" + (f" ({maker})" if maker else "") + (f" — {i['a']}" if i.get("a") else ""))
        for s in sorted(dev["ents"], key=lambda s: s["entity_id"]):
            fn = s.get("attributes", {}).get("friendly_name", s["entity_id"])
            label = fn[len(name):].strip(" -:") or fn if fn.lower().startswith(name.lower()) else fn
            out.append(f"  • {label} : {value(s)}  ({ts(s):%d/%m %Hh%M})")
    by_dom = defaultdict(list)
    for s in loose:
        by_dom[s["entity_id"].split(".")[0]].append(
            f"• {s.get('attributes', {}).get('friendly_name', s['entity_id'])} : {value(s)}  ({ts(s):%d/%m %Hh%M})")
    for dom, lines in sorted(by_dom.items()):
        out.append(f"\n[{dom}]\n" + "\n".join(lines))
    return "\n".join(out) + hidden_note(hidden)


def history(entity_ids, start=None, end=None):
    """Historique des entités : par défaut sur la fenêtre du résumé ; `start` et `end` (datetime avec fuseau) pour une autre période."""
    start = start or datetime.now(timezone.utc) - timedelta(hours=HOURS)
    params = {"filter_entity_id": ",".join(entity_ids), "minimal_response": "", "no_attributes": ""}
    # Sans end_time, l'API de HA s'arrête à début + 1 jour : une période de 7 jours serait coupée au bout de 24 h (courbes plates ensuite).
    params["end_time"] = (end or datetime.now(timezone.utc)).isoformat()
    qs = urllib.parse.urlencode(params)
    data = http(f"{HA}/api/history/period/{start.isoformat()}?{qs}", AUTH)
    return {lst[0]["entity_id"]: lst for lst in data if lst}


# Écart max-min (dans l'unité du capteur) en dessous duquel une mesure est dite stable : « Noise : 36dB (stable) » plutôt que la plage et les heures.
EVENT_ONLY = [norm(x) for x in _SUM.get("event_only", ["event rain"])]  # « Event Rain : 1mm à 01h21 » : l'événement et son heure, sans le point de départ à 0
STABLE_TOL = {k.lower(): v for k, v in {"dB": 2, "%": 2, "hPa": 1, "ppm": 200, **_SUM.get("stable_tolerance", {})}.items()}  # la config complète ces défauts, elle ne les remplace pas
# Moyenne glissante des capteurs trop bruités (CO2 Netatmo : ±100 ppm d'un relevé à l'autre) : chaque relevé devient la moyenne des `minutes` dernières minutes,
# dans le résumé (minimum, maximum, actuel, « stable ») comme dans /graph. `/export` garde les relevés bruts. `"smooth": []` désactive.
SMOOTH = [{"match": norm(m["match"]), "minutes": m.get("minutes", 120)} for m in _SUM.get("smooth", [{"match": "carbon dioxide", "minutes": 120}])]


def smooth_minutes(name):
    """Durée (minutes) de la moyenne glissante du capteur, 0 s'il n'est pas lissé."""
    low = norm(name)
    return next((m["minutes"] for m in SMOOTH if m["match"] in low and m["minutes"] > 0), 0)


def smooth_series(series, minutes, start=None):
    """Moyenne glissante d'une série d'états HA : chaque relevé numérique devient la moyenne des relevés des `minutes` dernières minutes (lui compris).
    Un état non numérique (unavailable) reste tel quel et coupe la courbe. `start` (datetime avec fuseau) : les relevés d'avant ne servent qu'à remplir
    la première fenêtre, sauf le dernier, gardé comme valeur de départ."""
    span, window, out = timedelta(minutes=minutes), [], []
    vals = floats(series)
    whole = all(v.is_integer() for v in vals)  # des ppm entiers restent entiers
    for st in series:
        try:
            t = ts(st)
        except (ValueError, KeyError, TypeError):
            continue
        try:
            v = float(st["state"])
        except (ValueError, KeyError, TypeError):
            out.append((t, st))
            continue
        window = [(tt, vv) for tt, vv in window if tt > t - span] + [(t, v)]
        mean = sum(vv for _, vv in window) / len(window)
        out.append((t, dict(st, state=str(round(mean) if whole else round(mean, 2)))))
    if start is not None:
        before = [x for x in out if x[0] < start]
        out = before[-1:] + [x for x in out if x[0] >= start]
    return [st for _, st in out]


def smooth_hist(hist, names, start=None, end=None):
    """Remplace dans `hist` les séries des capteurs à lisser par leur moyenne glissante. `names` : {entity_id: nom}. Une durée de plus est lue avant `start`
    pour que la première moyenne soit pleine."""
    todo = {e: smooth_minutes(n) for e, n in names.items() if e in hist}
    todo = {e: m for e, m in todo.items() if m}
    if not todo:
        return hist
    start = start or datetime.now(timezone.utc) - timedelta(hours=HOURS)
    try:
        wide = history(list(todo), start - timedelta(minutes=max(todo.values())), end)
    except Exception as e:  # sans les relevés d'avant, la première moyenne est seulement moins pleine
        print(f"lissage : relevés d'avant la fenêtre illisibles : {type(e).__name__}: {e}", file=sys.stderr)
        wide = {}
    out = dict(hist)
    for eid, minutes in todo.items():
        out[eid] = smooth_series(wide.get(eid) or hist[eid], minutes, start)
    return out


def numeric_line(name, unit, states):
    pts = []
    for s in states:
        try:
            pts.append((ts(s), float(s["state"])))
        except (ValueError, KeyError, TypeError):
            pass  # unavailable / unknown / état nul (marque de suppression d'une entité dans l'historique)
    if not pts:
        return None
    if " " in unit:  # unité en plusieurs mots (« UV index ») : séparée de la valeur
        unit = " " + unit
    lo = min(pts, key=lambda p: p[1])
    hi = max(pts, key=lambda p: p[1])
    if hi[1] > 0 and any(w in norm(name) for w in EVENT_ONLY):
        return f"{name} : {hi[1]:g}{unit} à {hm(hi[0])}"
    if hi[1] - lo[1] <= STABLE_TOL.get(unit.lower(), 0):
        return f"{name} : {pts[-1][1]:g}{unit} (stable)"
    return (f"{name} : {lo[1]:g}{unit} à {hm(lo[0])} → {hi[1]:g}{unit} à {hm(hi[0])}, "
            f"actuel {pts[-1][1]:g}{unit}")


def routercount_text():
    try:
        import routercount
        return routercount.text()
    except Exception:
        return ""


def rate_role(name, unit):
    """« download » ou « upload » pour un capteur de débit du routeur, sinon None."""
    low = norm(name)
    if unit in RATE_BYTES:
        return "download" if "download" in low else "upload" if "upload" in low else None
    return None


def rate_total(states, start, end, factor):
    """Octets écoulés entre `start` et `end` (datetimes avec fuseau) : chaque débit relevé vaut jusqu'au relevé suivant (HOLD_MAX au plus)."""
    pts = []
    for st in states:
        try:
            pts.append((ts(st), float(st["state"])))
        except (ValueError, KeyError, TypeError):
            pts.append((ts(st), None))
    total = 0.0
    for i, (t, v) in enumerate(pts):
        nxt = pts[i + 1][0] if i + 1 < len(pts) else end
        t0, t1 = max(t, start), min(nxt, end, t + timedelta(seconds=HOLD_MAX))
        if v is not None and t1 > t0:
            total += v * factor * (t1 - t0).total_seconds()
    return total


def router_volume_text(hours=24):
    """Ligne « Routeur 4G » pour /data : volumes download et upload estimés sur `hours` d'après les débits de HA ('' si indisponible)."""
    try:
        now = datetime.now(timezone.utc)
        start = now - timedelta(hours=hours)
        ents = {eid: (n, u) for eid, (n, u) in discover(states()).items() if eid.startswith("sensor.") and rate_role(n, u)}
        if not ents:
            return ""
        hist = history(list(ents), start, now)
        parts = {}
        for eid, (n, u) in ents.items():
            parts[rate_role(n, u)] = parts.get(rate_role(n, u), 0) + rate_total(hist.get(eid, []), start, now, RATE_BYTES[u])
        return (f"📶 Routeur 4G, {hours} dernières heures (au moins, d'après les débits de HA : les appels vidéo n'y figurent pas) : ↓ {fmt_bytes(parts.get('download', 0))} · "
                f"↑ {fmt_bytes(parts.get('upload', 0))}")
    except Exception as e:
        print(f"volume du routeur illisible : {type(e).__name__}: {e}", file=sys.stderr)
        return ""


def traffic_line(name, unit, states, now=None):
    """Débit (KiB/s…) -> volume écoulé sur la fenêtre (intégrale du débit, approximative) et pic avec son heure."""
    now = now or datetime.now().astimezone()
    start = now - timedelta(hours=HOURS)
    pts = []
    for st in states:
        try:
            pts.append((max(ts(st), start), float(st["state"])))
        except (ValueError, KeyError, TypeError):
            pts.append((max(ts(st), start), None))  # unavailable / unknown : on ne compte rien sur cette période
    if not any(v is not None for _, v in pts):
        return None
    total = 0.0
    for i, (t, v) in enumerate(pts):
        end = pts[i + 1][0] if i + 1 < len(pts) else now
        if v is not None and end > t:
            total += v * min((end - t).total_seconds(), HOLD_MAX)  # le dernier relevé vaut jusqu'au suivant, sans dépasser HOLD_MAX
    peak_t, peak = max(((t, v) for t, v in pts if v is not None), key=lambda p: p[1])
    low = norm(name)
    sens = "download" if "download" in low else "upload" if "upload" in low else None
    title = {"download": "Downloaded data", "upload": "Uploaded data"}.get(sens, f"{name} (volume)")
    peak_word = {"download": "pic de download", "upload": "pic d'upload"}.get(sens, "pic")
    if not TRAFFIC_VOLUME or routercount_text():  # compteur du routeur dispo (ou volume peu fiable) : seulement le pic ; le volume calculé à partir de débits ponctuels est très inférieur au trafic réel : seulement le pic
        return f"{peak_word.capitalize()} : {peak:g} {unit} à {hm(peak_t)}"
    return (f"{title} : au moins {fmt_bytes(total * RATE_BYTES[unit])} sur {HOURS} h · {peak_word} {peak:g} {unit} à {hm(peak_t)}")


def to_celsius(series, unit):
    """Une série en °F est convertie en °C (HA laisse certains capteurs dans leur unité d'origine) : -> (série, unité)."""
    if unit != "°F":
        return series, unit
    out = []
    for st in series:
        try:
            out.append({**st, "state": f"{(float(st['state']) - 32) * 5 / 9:.2f}"})
        except (ValueError, KeyError, TypeError):
            out.append(st)  # unavailable / unknown : inchangé
    return out, "°C"


def peak_of(series):
    """(valeur max, heure) d'une série numérique, ou None."""
    pts = []
    for st in series:
        try:
            pts.append((float(st["state"]), ts(st)))
        except (ValueError, KeyError, TypeError):
            pass
    return max(pts, key=lambda p: p[0]) if pts else None


def day_max(eid, days_ago=1):
    """Plus haute valeur d'un compteur journalier un jour donné (de minuit à minuit ; 1 = hier), ou None sans relevé ni valeur > 0."""
    today0 = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    series = history([eid], today0 - timedelta(days=days_ago), today0 - timedelta(days=days_ago - 1)).get(eid, [])
    v = floats(series)
    return max(v) if v and max(v) > 0 else None


def yesterday_total(eid):
    return day_max(eid, 1)


COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSO", "SO", "OSO", "O", "ONO", "NO", "NNO"]


def block_line(label, unit, series, mode, current, name, eid):
    """Une ligne d'un bloc (vent…) selon son mode : « line », « max », « current » ou « yesterday »."""
    if mode == "line":
        return numeric_line(label, unit, series)
    if mode == "yesterday_changed":  # la valeur d'hier, seulement si elle diffère de celle de la veille d'hier
        y, before = day_max(eid, 1), day_max(eid, 2)
        if y == before:
            return None
        return f"{label} (hier) : {y:g}{unit}" if y else f"{label} (hier) : -"
    if mode == "yesterday":
        y = yesterday_total(eid)
        return f"{label} (hier) : {y:g}{unit}" if y else f"{label} (hier) : -"
    if mode == "current":
        v = floats([current] if current else series[-1:])
        if not v:
            return None
        deg = f" ({COMPASS[round(v[-1] / 22.5) % 16]})" if unit == "°" and "direction" in norm(name) else ""
        return f"{label} : {v[-1]:g}{unit}{deg}"
    peak = peak_of(series)
    return f"{label} : max {peak[0]:g}{unit} à {hm(peak[1])}" if peak else None


def range_text(series, unit=""):
    """« 15°C-15.8°C » : plus bas et plus haut relevés d'une série numérique."""
    v = floats(series)
    return f"{min(v):g}{unit}-{max(v):g}{unit}" if v else ""


def on_events(states):
    """Heures des passages à 'on' (le 1er état peut être un report antérieur)."""
    return [ts(s) for s in states[1:] if s["state"] == "on"]


BATTERY_MAX = CFG.get("summary", {}).get("battery_warn", 30)  # % : au-dessus, les batteries ne sont pas affichées


def battery_line(name, unit, states):
    """Batterie : rien si > seuil, sinon un avertissement avec le dernier niveau connu."""
    v = floats(states)
    if not v or v[-1] > BATTERY_MAX:
        return None
    return f"⚠️ {name} : {v[-1]:g}{unit or '%'}"


def is_battery(name):
    return "batter" in norm(name)


def armed_entities(cur):
    """Entités de la config « arm » (groupes et surnoms) : détecteurs et caméras pilotés par /arm."""
    try:
        import arm  # import tardif : arm importe summary
        states = {e: s["state"] for e, s in cur.items()}
        ids = set()
        for g in arm.groups().values():
            ids.update(arm.resolve(g, states)[2])
        for _, ents in arm.nicknames().values():
            ids.update(e for e in ents if e in cur)
        return ids
    except Exception as e:
        print(f"entités armables illisibles : {type(e).__name__}: {e}", file=sys.stderr)
        return set()


def is_detector(eid, name, armed):
    dom = eid.split(".")[0]
    return eid in armed or (dom in ("binary_sensor", "input_boolean", "camera")
                            and any(w in norm(name) for w in DETECTOR_WORDS))


def effective_state(s):
    """État « armé / désarmé » d'une entité armable. Une caméra Netatmo reste « idle » qu'elle surveille ou non : c'est son
    attribut `monitoring` qui dit si elle est armée. -> « on », « off » ou l'état brut (unavailable…)."""
    state = s["state"]
    attrs = s.get("attributes", {})
    if s["entity_id"].startswith("camera.") and "monitoring" in attrs and state not in ("unavailable", "unknown"):
        return "on" if attrs["monitoring"] else "off"
    return state


def armed_line(name, series, current):
    """Détecteur / caméra armable : état actuel et nombre de changements sur la fenêtre. `current` : l'état HA (dict)."""
    camera = bool(current) and current["entity_id"].startswith("camera.") and "monitoring" in current.get("attributes", {})
    state = effective_state(current) if current else (series[-1]["state"] if series else "?")
    if camera:
        series = []  # l'historique ne garde que l'état brut (idle…), pas l'attribut monitoring : pas de changements à compter
    if state in ("unavailable", "unknown"):
        return f"{name} : indisponible"
    status = "désarmé" if state == "off" else "armé"
    ev = [ts(x) for i, x in enumerate(series) if i and x["state"] != series[i - 1]["state"]]
    changes = f"{len(ev)} changement{'s' if len(ev) > 1 else ''} ({times_text(ev, 'dernier')}), " if ev else ""
    return f"{name} : {changes}{status}"


def alert_line(name, states):
    ev = on_events(states)
    if not ev:
        return None
    times = ", ".join(hm(t) for t in ev) if len(ev) <= MAX_TIMES else f"dernière {hm(ev[-1])}"
    return f"{name} : {len(ev)} alerte{'s' if len(ev) > 1 else ''} ({times})"


def switch_info(states, current=None):
    """(heures des passages à 'on', statut actuel en français). `current` : état actuel lu directement dans HA."""
    ev = on_events(states)
    state = current if current is not None else (states[-1]["state"] if states else "off")
    return ev, ("indisponible" if state == "unavailable" else "on" if state == "on" else "off")


def times_text(ev, last_word):
    return ", ".join(hm(t) for t in ev) if len(ev) <= MAX_TIMES else f"{last_word} {hm(ev[-1])}"


def switch_line(name, states):
    ev, cur = switch_info(states)
    if not ev:
        return None if cur == "off" else f"{name} : {cur} (0↻)"
    return f"{name} : {cur} ({len(ev)}↻ {times_text(ev, 'dernier')})"


def floats(states):
    out = []
    for s in states:
        try:
            out.append(float(s["state"]))
        except (ValueError, KeyError, TypeError):
            pass  # unavailable / unknown / état nul
    return out


def consumed_kwh(states, unit):
    """Énergie consommée sur la fenêtre (kWh) d'après un compteur cumulatif. Une chute à moins de la moitié = remise à zéro du compteur (on repart de la nouvelle
    valeur). Une petite baisse n'en est pas une : une prise qui perd le courant revient à sa dernière valeur sauvegardée (38,39 -> 38,36 kWh), rien n'est consommé."""
    f = UNIT_KWH.get(unit)
    v = floats(states)
    if f is None or not v:
        return None
    return sum((b - a) if b >= a else (b if b < a * 0.5 else 0.0) for a, b in zip(v, v[1:])) * f


def fmt_kwh(x):
    return "0 kWh" if x < 0.005 else f"{x:.2f}".replace(".", ",") + " kWh"


def volt_note(states):
    """Signale la tension seulement si elle sort de la plage normale (les 0 V d'une prise hors mesure sont ignorés)."""
    v = [x for x in floats(states) if x > 0]
    lo, hi = VOLT_RANGE
    if v and (min(v) < lo or max(v) > hi):
        return f"⚠️ tension {min(v):.0f}–{max(v):.0f} V (plage normale {lo:g}–{hi:g} V)"
    return None


def primary_switch(dev_name, switches, fname):
    """L'interrupteur principal d'un appareil : celui qui porte le nom de l'appareil, sinon celui dont l'entity_id
    est le plus court (les autres ajoutent un suffixe : child_lock, backlight, indicator…)."""
    if len(switches) == 1:
        return switches[0]
    dn = norm(dev_name)
    for e in switches:
        if norm(fname[e]) in (dn, dn + " switch", dn + " interrupteur"):
            return e
    return min(switches, key=lambda e: (len(e), e))


def device_lines(ents, hist, dmap, cur, skip_devs=()):
    """Une ligne par appareil à interrupteur (prises connectées, même inactives) : cycles, statut actuel, énergie totale,
    et la tension seulement si elle est anormale. Puissance, courant et tension normale sont masqués.
    -> (lignes, entités absorbées : l'interrupteur, ses autres interrupteurs et tous ses capteurs)"""
    devs = defaultdict(list)
    for eid in ents:
        d = (dmap.get(eid) or {}).get("d")
        if d:
            devs[d].append(eid)
    lines, absorbed = [], set()
    for members in devs.values():
        switches = sorted(e for e in members if e.startswith("switch."))
        if not switches:
            continue
        fname = {e: ents[e][0] for e in members}
        dev_name = dmap[switches[0]].get("n") or fname[switches[0]]
        sw = primary_switch(dev_name, switches, fname)
        sensors = [e for e in members if e.startswith("sensor.")]
        absorbed.update(switches + sensors)
        if (dmap[switches[0]] or {}).get("d") in skip_devs:
            continue  # appareil silencieux : déjà signalé en tête, sa ligne ne serait que de l'ancien
        ev, status = switch_info(hist.get(sw, []), (cur.get(sw) or {}).get("state"))
        energy = total = None
        meters = [e for e in sensors if ents[e][1] in UNIT_KWH]
        if meters:
            pick = next((e for e in meters if "total" in norm(fname[e])), meters[0])
            energy = consumed_kwh(hist.get(pick, []), ents[pick][1])
            try:  # compteur cumulé actuel, converti en kWh
                total = float((cur.get(pick) or {}).get("state")) * {"Wh": 0.001, "MWh": 1000}.get(ents[pick][1], 1)
            except (TypeError, ValueError):
                pass
        warn = next(filter(None, (volt_note(hist.get(e, [])) for e in sensors if ents[e][1] == "V")), None)
        text = f"{dev_name} : {status} (" + (f"{len(ev)}↻ {times_text(ev, 'dernier')}" if ev else "0↻") + ")"  # ↻ = cycles (passages à « on »)
        if total is not None:  # compteur d'énergie cumulé de la prise (« 0,37 kWh »), puis ce qui s'y est ajouté par jour
            text += f" · {fmt_kwh(total)}"
            if energy is not None:
                text += f" (+{fmt_kwh(energy).replace(' kWh', '')}/j)"
        elif energy is not None:
            text += f" · {fmt_kwh(energy).replace(' kWh', '')} kWh/j"
        if warn:
            text += f" · {warn}"
        lines.append(text)
    return sorted(lines, key=str.lower), absorbed


def put(bucket, text, key=None):
    """Ajoute une ligne à un paquet ; l'ordre d'affichage suit `key` (par défaut le texte, sans casse)."""
    bucket.append((key or text.lower(), text))


def order_key(name):
    """Clé de tri d'un capteur d'un groupe `ORDER` (None sinon) : le groupe reste contigu, dans l'ordre configuré."""
    low = norm(name)
    for g in ORDER:
        for i, pattern in enumerate(g):
            if pattern in low:
                return f"{g[0]}\x00{i:03d}"
    return None


def group_block(dname, lines):
    """Lignes d'un appareil sous son en-tête « ■ nom » ; si l'appareil n'a qu'une ligne qui répète son nom, une seule puce suffit."""
    if len(lines) == 1 and lines[0].startswith(f"  • {dname} :"):
        return [lines[0][2:]]
    return [f"■ {dname}"] + lines


def lines_of(bucket):
    return [t for _, t in sorted(bucket)]


UNDERVOLT = re.compile(r"under-?voltage detected", re.I)


def undervoltage_events(hours=24):
    """Heures (epoch) des « Under-voltage detected » du noyau sur la fenêtre, ou None si le journal n'est pas lisible.
    Le journal de ce Pi est volatil : il ne remonte pas avant le dernier démarrage."""
    r = subprocess.run(["journalctl", "-k", "-o", "short-unix", "--no-pager", "-q", "--since", f"{hours} hours ago"],
                       capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        return None
    out = []
    for line in r.stdout.splitlines():
        if UNDERVOLT.search(line):
            try:
                out.append(float(line.split()[0]))
            except (ValueError, IndexError):
                pass
    return out


def pi_data_lines():
    """Calcul de la data du Pi (script et total depuis le début du cycle), présenté comme un appareil de la section Data :
    « ■ Calcul data Pi » puis ses lignes en sous-puces. Liste vide si illisible."""
    try:
        raw = data_block().splitlines()
    except Exception as e:  # le compteur de data ne doit jamais empêcher le résumé
        print(f"calcul data Pi impossible : {type(e).__name__}: {e}", file=sys.stderr)
        return []
    items = [raw[0].lstrip("📡 ").strip()] + [l.lstrip("• ").strip() for l in raw[1:]] if raw else []
    items = [i for i in items if not i.startswith("dont ")]  # « dont HA, système… » : retiré du résumé (reste dans /data)
    return ["■ Calcul data Pi"] + [f"  • {i}" for i in items]


def data_section_lines():
    """Section « 📡 Data depuis le jj/mm (hier) » : trois lignes « cumul du cycle (+volume d'hier) » : routeur 4G (compteur du routeur), script, reste du Pi.
    Retourne (titre, lignes)."""
    lines, since = [], datetime.now()
    yday = datetime.now().date() - timedelta(days=1)
    plus = lambda v: f" (+{fmt_bytes(v)})" if v is not None else ""
    try:
        i = cycle_info()
        since = i["start"]
    except Exception as e:  # le compteur de data ne doit jamais empêcher le résumé
        print(f"calcul data Pi impossible : {type(e).__name__}: {e}", file=sys.stderr)
        i = None
    try:
        import routercount
        from common import pi_day_volume, router_base, script_day_volume
        vol, partial = routercount.cycle_volume(since, router_base())
        r_y, s_y, p_y = routercount.day_volume(yday), script_day_volume(yday), pi_day_volume(yday)
    except Exception as e:
        print(f"compteur du routeur illisible : {type(e).__name__}: {e}", file=sys.stderr)
        vol, partial, r_y, s_y, p_y = None, None, None, None, None
    if vol is None:
        lines.append("• Routeur 4G : pas encore de relevé du compteur (voir /data)")
    else:
        lines.append(f"• Routeur 4G : {fmt_bytes(vol)}{plus(r_y)}" + (f" — compteur lu depuis le {partial:%d/%m}" if partial else ""))
    if i:
        lines.append(f"• Script HouseMonitor : {fmt_bytes(i['script'])}{plus(s_y)}")
        if i["pi"] is not None:
            rest_y = None if p_y is None else max(0.0, p_y - (s_y or 0.0))
            lines.append(f"• Reste du Pi (HA, système…) : {fmt_bytes(max(0, i['pi'] - i['script']))}{plus(rest_y)}")
    return f"📡 Data depuis le {since:%d/%m} (hier)", lines


def data_details_text():
    """Détail de la data pour /update all : compteur du routeur (aujourd'hui, hier, 24 h), pics de débit download / upload, puis le bloc complet de /data
    (script, Pi au total, reste du Pi, cycle et remise à zéro)."""
    out = []
    counter = routercount_text()
    if counter:
        out.append(counter)
    try:
        ents = {eid: (n, u) for eid, (n, u) in discover(states()).items() if eid.startswith("sensor.") and rate_role(n, u)}
        if ents:
            hist = history(list(ents))
            for eid, (n, u) in sorted(ents.items(), key=lambda kv: kv[1][0]):
                line = traffic_line(n, u, hist.get(eid, []))
                if line:
                    out.append(line)
    except Exception as e:  # le détail ne doit jamais empêcher /update all
        print(f"pics de débit illisibles : {type(e).__name__}: {e}", file=sys.stderr)
    try:
        out.append(data_block())
    except Exception as e:
        print(f"bloc data illisible : {type(e).__name__}: {e}", file=sys.stderr)
    return "\n".join(out)


def power_text(reboot=True, alert=True):
    """Lignes d'alimentation du Pi en bas du résumé : « Pi redémarré » (`reboot`) et alertes de sous-tension (`alert`). Quand le bloc « Highlights » les porte en tête,
    on les retire d'ici pour ne pas les répéter."""
    r, a = power_parts()
    return "".join(f"\n\n{x}" for x, on in ((r, reboot), (a, alert)) if x and on)


def power_parts():
    """-> (ligne « Pi redémarré » ou "", ligne « alimentation du Pi » ou ""), sans retour à la ligne en tête. Vides si rien n'est lisible
    (autre machine que le Pi, journal inaccessible)."""
    try:
        events = undervoltage_events(HOURS)
    except Exception as e:
        print(f"journal du noyau illisible : {type(e).__name__}: {e}", file=sys.stderr)
        return "", ""
    if events is None:
        return "", ""
    now_flag = ""
    try:  # état instantané : bit 0 = sous-tension en ce moment, bit 2 = CPU bridé
        v = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=10).stdout
        flags = int(v.split("=")[1], 16)
        now_flag = (" · ⚠️ sous-tension en ce moment" if flags & 0x1 else "") + (" · CPU bridé" if flags & 0x4 else "")
    except Exception:
        pass
    try:  # fenêtre réellement couverte : le journal est volatil, il repart à zéro à chaque démarrage
        uptime_h = float(open("/proc/uptime").read().split()[0]) / 3600
    except (OSError, ValueError):
        uptime_h = HOURS
    since = (f" (depuis le démarrage, il y a {uptime_h:.0f} h)" if uptime_h < HOURS else f" sur {HOURS} h")
    reboot = ""
    if uptime_h < HOURS:  # le Pi a redémarré dans la fenêtre du résumé (coupure de courant, reboot, mise à jour) : jamais passé sous silence
        booted = datetime.now() - timedelta(hours=uptime_h)
        reboot = f"⏻ Pi redémarré à {booted:%Hh%M}{'' if booted.date() == datetime.now().date() else ' hier'} (il y a {uptime_h:.0f} h)"
    if not events:  # pas d'alerte : pas de ligne « alimentation » (sauf sous-tension ou bridage en ce moment)
        return reboot, (f"⚡ Alimentation du Pi{now_flag}" if now_flag else "")
    last = datetime.fromtimestamp(events[-1])
    return reboot, (f"⚡ Alimentation du Pi : {len(events)} alerte{'s' if len(events) > 1 else ''} de sous-tension{since}, "
                    f"dernière à {last:%Hh%M}{now_flag}\n   → alimentation ou câble à vérifier")


NOT_TEMPERATURE = ("dew", "feels", "windchill", "wind chill", "heat index", "apparent", "rosee")
CHART = _SUM.get("temperature_chart", True)
CHART_METRICS = _SUM.get("chart_metrics", ["temperature", "pressure", "humidity", "wind"])  # grandeurs dessinées (et retirées du texte)
CHART_BAND = _SUM.get("chart_band_metrics", ["temperature"])  # grandeurs dessinées en zone min-max du jour sur les longues périodes
STATS_MIN_DAYS = 9  # au-delà, l'historique détaillé de HA (10 jours) ne suffit plus : statistiques à long terme
CHART_REF = {"pressure": 1013}  # repère tracé sur le graphique de pression (hPa)
# Style des courbes dont le libellé contient le texte : gras et/ou pointillés
CHART_STYLES = [{"match": norm(x["match"]), "bold": x.get("bold", False), "dashed": x.get("dashed", False)}
                for x in _SUM.get("chart_styles", [{"match": "outdoor", "bold": True}, {"match": "grenier", "dashed": True}])]
CHART_TITLES = {"temperature": ("🌡", "Températures", "°C"), "pressure": ("🧭", "Pression", "hPa"), "humidity": ("💧", "Humidité", "%"),
                "wind": ("💨", "Vent", "km/h")}
DATA_COLORS = {"download": (38, 139, 210), "upload": (245, 135, 0)}
DATA_NAMES = {"download": "🔵 Download", "upload": "🟠 Upload"}
WIND_UNITS = ("km/h", "m/s", "mph", "kn", "kt")
WIND_COLORS = {"speed": (38, 139, 210), "gust": (245, 135, 0), "maxgust": (45, 45, 45), "direction": (140, 70, 190)}
WIND_NAMES = {"speed": ("🔵", "Vent moyen"), "gust": ("🟠", "Rafales — points"), "maxgust": ("⚫", "Rafale max du jour — pointillés"),
              "direction": ("🟣", "Direction — axe de droite, 0° = nord")}


def wind_role(name, unit):
    """« speed », « gust », « maxgust » ou « direction » pour les capteurs de vent d'un graphique, sinon None."""
    low = norm(name)
    if "wind" not in low and "gust" not in low:
        return None
    if unit == "°" and "direction" in low:
        return "direction"
    if unit in WIND_UNITS:
        if "gust" in low:
            return "maxgust" if ("max" in low or "daily" in low) else "gust"
        if "wind" in low and "max" not in low:
            return "speed"
    return None


RAIN_CHART = _SUM.get("rain_chart", True)  # s'il a plu sur la fenêtre : graphique de pluie sous les autres et une seule ligne de texte
# compteurs cumulés qui servent à calculer la pluie tombée sur la fenêtre, du plus fiable au moins fiable (le premier qui a des relevés)
RAIN_COUNTERS = [norm(x) for x in _SUM.get("rain_counters", ["total rain", "yearly rain", "monthly rain", "weekly rain", "daily rain"])]
RAIN_UNITS = ("mm", "cm", "in", "mm/h", "cm/h", "in/h")
RAIN_COLORS = {"cum": (38, 139, 210), "rate": (245, 135, 0)}
RAIN_NAMES = {"cum": ("🔵", "Pluie cumulée"), "rate": ("🟠", "Intensité — axe de droite")}


def is_rain_sensor(name, unit):
    return unit in RAIN_UNITS and re.search(r"\brain\b", norm(name)) is not None


def rain_cumulative(series, start, end):
    """Pluie tombée depuis `start` d'après un compteur cumulé : [(heure, cumul)] de 0 à la fin de la fenêtre. Seules les hausses comptent :
    une baisse (remise à zéro du compteur à minuit ou le 1er du mois) repart de la nouvelle valeur sans rien retirer ni ajouter. Courbe en paliers."""
    pts, total, prev = [(start, 0.0)], 0.0, None
    for st in series:
        try:
            t, v = ts(st).replace(tzinfo=None), float(st["state"])
        except (ValueError, KeyError, TypeError):
            continue  # unavailable / unknown
        rose = prev is not None and v > prev
        if rose:
            total += v - prev
        prev = v
        if t >= start:
            if rose:  # HA n'enregistre que les changements : palier jusqu'à la hausse, pas de diagonale à travers les heures sèches
                pts.append((t, pts[-1][1]))
            pts.append((t, round(total, 3)))
    pts.append((end, round(total, 3)))
    return pts, round(total, 3)


def rain_report(ents, hist, dmap, skip_devs, start, end):
    """Pluie de la fenêtre, ou None s'il n'a pas plu (le résumé reste alors comme avant).
    -> {"ids": capteurs de pluie (retirés du texte), "dev": appareil, "cum": courbe, "unit", "rate": courbe, "rate_unit", "total", "peak", "month"}."""
    rain = {eid: (n, u) for eid, (n, u) in ents.items() if eid.startswith("sensor.") and is_rain_sensor(n, u)
            and (dmap.get(eid) or {}).get("d") not in skip_devs}
    if not rain:
        return None
    out = {"ids": set(rain), "cum": None, "rate": None, "peak": None, "month": None, "total": 0.0, "unit": "mm", "rate_unit": "mm/h"}
    for word in RAIN_COUNTERS:
        eid = next((e for e, (n, u) in sorted(rain.items()) if word in norm(n) and not u.endswith("/h") and floats(hist.get(e, []))), None)
        if eid:
            out["cum"], out["total"] = rain_cumulative(hist[eid], start, end)
            out["unit"], out["dev"] = rain[eid][1], (dmap.get(eid) or {}).get("n")
            break
    rate = next((e for e, (n, u) in sorted(rain.items()) if "rain rate" in norm(n) and u.endswith("/h") and floats(hist.get(e, []))), None)
    if rate:
        pts = chart_points(hist[rate], start, end)
        out["rate"], out["rate_unit"] = pts, rain[rate][1]
        known = [p for p in pts if p[1] is not None]
        top = max(known[:-1] or known, key=lambda p: p[1]) if known else (end, 0)
        out["peak"] = top if top[1] > 0 else None
        out.setdefault("dev", (dmap.get(rate) or {}).get("n"))
    month = next((e for e, (n, u) in sorted(rain.items()) if "monthly rain" in norm(n) and not u.endswith("/h") and floats(hist.get(e, []))), None)
    if month:
        out["month"] = (floats(hist[month])[-1], rain[month][1])
    if out["total"] <= 0 and not out["peak"]:
        return None  # pas une goutte sur la fenêtre
    return out


def rain_line(rain):
    """La seule ligne de pluie du résumé : cumul de la fenêtre, pic d'intensité et heure, total du mois."""
    line = f"Pluie : {round(rain['total'], 2):g}{rain['unit']} sur {HOURS} h" if rain["cum"] else f"Pluie sur {HOURS} h"
    if rain["peak"]:
        line += f" · pic {round(rain['peak'][1], 2):g}{rain['rate_unit']} à {hm(rain['peak'][0])}"
    if rain["month"]:
        line += f" · mois {round(rain['month'][0], 2):g}{rain['month'][1]}"
    return line


def is_temperature(name, unit):
    low = norm(name)
    return unit in ("°C", "°F") and "temperature" in low and not any(w in low for w in NOT_TEMPERATURE)


def chart_metric(name, unit):
    """« temperature », « pressure » ou « humidity » si le capteur va dans un graphique, sinon None."""
    low = norm(name)
    if rate_role(name, unit):
        return "data"
    if wind_role(name, unit):
        return "wind"
    if unit in ("°C", "°F") and ("dewpoint" in low or "dew point" in low):
        return "dew"  # point de rosée : pas de courbe, sa plage est dans la légende du capteur qui l'expose
    if is_temperature(name, unit):
        return "temperature"
    if unit in ("hPa", "mbar", "mb") and "pressure" in low and not any(w in low for w in ("deficit", "vapour", "vapor")):
        return "pressure"
    if unit == "%" and "humidity" in low:
        return "humidity"
    return None


def chart_label(name, metric, unit=""):
    """Nom du capteur sans le mot de la grandeur (« Weather Station Indoor Temperature » -> « Weather Station Indoor »)."""
    if metric == "wind":
        return wind_role(name, unit) or name
    if metric == "data":
        return rate_role(name, unit) or name
    word = {"temperature": ("temperature", "température"), "pressure": ("pressure",), "humidity": ("humidity",),
            "dew": ("dewpoint", "dew point")}[metric]
    base = name.strip()
    for w in word:
        if base.lower().endswith(" " + w):
            base = base[: -len(w) - 1].strip()
    return base or name


def chart_points(series, start, end, max_points=None):
    """[(heure locale, valeur)] entre `start` et `end` (datetimes locaux sans fuseau), tous les relevés, prolongés jusqu'à `end` (la dernière valeur
    reste vraie). `max_points` : moyennes par paquets au-delà (périodes longues)."""
    pts = []
    for st in series:
        try:
            t = ts(st).replace(tzinfo=None)
        except (ValueError, KeyError, TypeError):
            continue
        try:
            v = float(st["state"])
        except (ValueError, KeyError, TypeError):
            v = None  # unavailable / unknown : le capteur était déconnecté, la courbe s'interrompt au lieu de relier les deux côtés
        if t < start:  # avant la période : seul le dernier relevé compte (valeur au début), sinon les courbes démarrent par un trait vertical
            pts = []
        if v is None and not pts:
            continue  # pas de trou en tête de courbe
        pts.append((max(t, start), v))
    if max_points and len(pts) > max_points:
        n = len(pts) // max_points + 1

        def mean(group):
            vals = [v for _, v in group if v is not None]
            return sum(vals) / len(vals) if vals else None
        pts = [(pts[i + len(pts[i:i + n]) // 2][0], mean(pts[i:i + n])) for i in range(0, len(pts), n)]
    if pts:
        pts.append((end, pts[-1][1]))
    return pts


def temperature_points(series):
    now = datetime.now()
    return chart_points(series, now - timedelta(hours=HOURS), now)


def sensor_key(label, dev, labels):
    """Capteur physique d'une courbe, pour que sa couleur soit la même sur les trois graphiques. `label` : nom du capteur sans la grandeur,
    `dev` : son appareil, `labels` : tous les libellés. Ex. chez Ecowitt : « Weather Station » (humidité sans qualificatif) = « Weather Station Outdoor » ;
    « Weather Station Absolute » / « … Relative » (pression, baromètre de la console) = « Weather Station Indoor »."""
    if label.split()[-1:] and label.split()[-1].lower() in ("absolute", "relative", "atmospheric"):
        return f"{dev} Indoor" if f"{dev} Indoor" in labels else dev
    if label == dev and f"{dev} Outdoor" in labels:
        return f"{dev} Outdoor"
    return label


CHART_CLIMATE = _SUM.get("chart_thermostats", True)  # thermostats (climate.*) : mesure et consigne dans le graphique des températures


def climate_series(sts, start, end, max_points=None):
    """Thermostats : [(entity_id, nom, points de la température mesurée, points de la consigne)] entre `start` et `end` (datetimes locaux sans fuseau).
    La mesure et la consigne sont des attributs de l'entité climate : historique complet de HA (avec attributs), 10 jours au plus."""
    names = {s["entity_id"]: (s.get("attributes") or {}).get("friendly_name", s["entity_id"]) for s in sts if s["entity_id"].startswith("climate.")}
    if not names:
        return []
    full = http(f"{HA}/api/history/period/{start.astimezone().isoformat()}?" + urllib.parse.urlencode(
        {"filter_entity_id": ",".join(names), "end_time": end.astimezone().isoformat(), "significant_changes_only": "0"}), AUTH)
    rows = {lst[0]["entity_id"]: lst for lst in full if lst}
    out = []
    for eid, name in names.items():
        pts = {}
        for attr in ("current_temperature", "temperature"):
            fake = [{"state": str(r["attributes"][attr]), "last_changed": r.get("last_updated") or r["last_changed"]}
                    for r in rows.get(eid, []) if isinstance(r.get("attributes"), dict) and isinstance(r["attributes"].get(attr), (int, float))]
            pts[attr] = chart_points(fake, start, end, max_points)
        if pts["current_temperature"] or pts["temperature"]:
            out.append((eid, name, pts["current_temperature"], pts["temperature"]))
    return out


def outage_marks(start, end):
    """Arrêts du Pi et de HA connus entre `start` et `end` (datetimes locaux sans fuseau) : [(début, fin, "Pi" ou "HA")]. Sans suivi (listener récent), liste vide."""
    try:
        import outages  # import tardif : outages importe summary
        return outages.chart_marks(start.astimezone(timezone.utc), end.astimezone(timezone.utc))
    except Exception as e:
        print(f"arrêts du Pi / de HA illisibles : {type(e).__name__}: {e}", file=sys.stderr)
        return []


def marks_legend(marks):
    """Une ligne de légende par arrêt (les trois derniers) : ce que montre la bande grisée."""
    out = []
    for s, e, kind in marks[-3:]:
        span = f"{s:%Hh%M}-{e:%Hh%M}" if s.date() == e.date() else f"{s:%Hh%M} à {e:%d/%m %Hh%M}"
        out.append(f"▒ {'Pi' if kind == 'Pi' else 'Home Assistant'} arrêté le {s:%d/%m} {span} : pas de relevés")
    return out


def attach_chart(text, chart_data, start=None, end=None):
    """Dessine les graphiques (un par grandeur, les uns sous les autres) et prépare la légende : une pastille = un capteur, de la même couleur
    sur les trois graphiques. En cas d'échec du dessin, les valeurs passent dans le texte. -> (texte, png ou None, légende)."""
    import chart  # import tardif : le dessin n'est utile qu'ici
    now = end or datetime.now()
    start = start or now - timedelta(hours=HOURS)
    labels = {d[0] for m, data in chart_data.items() if m not in ("dew", "wind", "data", "setpoint", "rain") for d in data}
    keyed = {m: [(sensor_key(d[0], d[3], labels), d[0], d[1], d[2], d[4] if len(d) > 4 else None) for d in data]
             for m, data in chart_data.items() if m not in ("dew", "wind", "data", "setpoint", "rain")}
    notes = {}  # capteur -> plage du point de rosée qu'il expose
    for entry in chart_data.get("dew", []):
        label, pts, _, dev = entry[:4]
        band = entry[4] if len(entry) > 4 else None
        vals = [v for _, v in pts if v is not None] + ([lo for _, lo, _ in band if lo is not None] + [hi for _, _, hi in band if hi is not None] if band else [])
        if vals:
            notes[sensor_key(label, dev, labels)] = f"{round(min(vals), 1):g}°C-{round(max(vals), 1):g}°C"
    sources = sorted({k[0] for data in keyed.values() for k in data}, key=str.lower)
    color = {src: chart.PALETTE[i] for i, src in enumerate(sources[:len(chart.PALETTE)])}  # au-delà de 8 capteurs : pas de courbe
    panels, fallback, styles = [], [], {}
    for metric in ("temperature", "pressure", "humidity"):
        data = sorted(keyed.get(metric, []), key=lambda d: d[0].lower())
        if not data:
            continue
        unit = CHART_TITLES[metric][2]
        series = []
        for src, label, pts, note, band in data:
            vals = [v for _, v in pts if v is not None]
            fallback.append(f"• {label} : {min(vals):g} → {max(vals):g} {unit}, actuel {vals[-1]:g}")
            if src not in color:
                continue
            style = next((st for st in CHART_STYLES if st["match"] in norm(src)), {})
            styles[src] = style
            series.append((color[src][1], pts, style.get("bold", False), style.get("dashed", False), band if metric in CHART_BAND else None))
            if metric == "temperature" and label in chart_data.get("setpoint", {}):  # consigne du thermostat : même couleur, pointillés
                series.append((color[src][1], chart_data["setpoint"][label], False, True, None))
        panels.append({"unit": unit, "series": series, "ref": CHART_REF.get(metric), "clamp": (0, 100) if metric == "humidity" else None})
    wind = {}
    for role, pts, wunit, *_ in chart_data.get("wind", []):
        if role in WIND_COLORS and role not in wind and any(v is not None for _, v in pts):
            wind[role] = (pts, wunit)
    wind_legend = []
    if wind:
        speed_unit = next((u for r in ("speed", "gust", "maxgust") if r in wind for u in [wind[r][1]] if u), "km/h")
        series = [(WIND_COLORS[r], wind[r][0], False, r == "maxgust", None, r == "gust") for r in ("speed", "gust", "maxgust") if r in wind]
        panel = {"unit": speed_unit, "series": series, "ref": None, "clamp": None, "floor": 0}
        if "direction" in wind:
            panel["right"] = {"unit": "°", "color": WIND_COLORS["direction"], "range": (0, 360), "points": wind["direction"][0]}
        panels.append(panel)
        wind_legend = [f"{WIND_NAMES[r][0]} {WIND_NAMES[r][1]}" for r in ("speed", "gust", "maxgust", "direction") if r in wind]
        for r in wind:
            vals = [v for _, v in wind[r][0] if v is not None]
            fallback.append(f"• vent ({r}) : {min(vals):g} → {max(vals):g}, actuel {vals[-1]:g}")
    def hint(src):
        st = styles.get(src, {})
        return (" — trait épais" if st.get("bold") else " — pointillés" if st.get("dashed") else "") + (" (consigne en pointillés)" if src in chart_data.get("setpoint", {}) else "")
    legend = [f"{color[src][0]} {src}{hint(src)}" + (f" (rosée {notes[src]})" if src in notes else "") for src in sources if src in color]
    legend += [f"• {src}" for src in sources if src not in color]  # sans couleur : plus de 8 capteurs
    data_legend = []
    flows = {}
    for role, pts, dunit, total in chart_data.get("data", []):
        if role in ("download", "upload") and role not in flows and any(v is not None for _, v in pts):
            flows[role] = (pts, dunit, total)
    if flows:
        panels.append({"unit": next(iter(flows.values()))[1], "ref": None, "clamp": None, "floor": 0,
                       "series": [(DATA_COLORS[r], flows[r][0], False, False) for r in ("download", "upload") if r in flows]})
        for r in ("download", "upload"):
            if r in flows:
                vals = [v for _, v in flows[r][0] if v is not None]
                data_legend.append(f"{DATA_NAMES[r]} — total au moins {fmt_bytes(flows[r][2])}, pic {max(vals):g} {flows[r][1]}")
                fallback.append(f"• {r} : {min(vals):g} → {max(vals):g} {flows[r][1]}, total au moins {fmt_bytes(flows[r][2])}")
    rain_legend = []
    rain = chart_data.get("rain")
    if rain and (rain["cum"] or rain["rate"]):
        rate = rain["rate"]
        if rain["cum"]:
            panel = {"unit": rain["unit"], "ref": None, "clamp": None, "floor": 0, "series": [(RAIN_COLORS["cum"], rain["cum"], True, False)]}
            rain_legend.append(f"{RAIN_NAMES['cum'][0]} {RAIN_NAMES['cum'][1]} — {round(rain['total'], 2):g} {rain['unit']}")
            if rate:  # intensité sur l'axe de droite, de 0 à un pas rond au-dessus du pic
                top = max(v for _, v in rate if v is not None)
                step = chart.nice_step(max(top, 2.0), 4)
                panel["right"] = {"unit": rain["rate_unit"], "color": RAIN_COLORS["rate"], "range": (0, math.ceil(top / step - 1e-9) * step),
                                  "step": step, "points": rate, "line": True}
        else:  # pas de compteur cumulé : l'intensité seule, sur l'axe de gauche
            panel = {"unit": rain["rate_unit"], "ref": None, "clamp": None, "floor": 0, "series": [(RAIN_COLORS["rate"], rate, False, False)]}
        if rate:
            peak = f", pic {round(rain['peak'][1], 2):g} {rain['rate_unit']} à {hm(rain['peak'][0])}" if rain["peak"] else ""
            rain_legend.append(f"{RAIN_NAMES['rate'][0]} {RAIN_NAMES['rate'][1]}{peak}")
        panels.append(panel)
        fallback.append(f"• pluie : {round(rain['total'], 2):g} {rain['unit']} sur la fenêtre")
    marks = outage_marks(start, now)
    caption = "\n".join(legend + wind_legend + data_legend + rain_legend + marks_legend(marks))[:1000]
    try:
        return text, chart.render(panels, start, now, marks), caption
    except Exception as e:
        print(f"graphique impossible : {type(e).__name__}: {e}", file=sys.stderr)
        return text + "\n\n📈 Mesures (graphique indisponible)\n" + "\n".join(fallback), None, ""


PERIODS = {  # mot -> (libellé, début) ; « to date » : depuis le début de la semaine (lundi), du mois, de l'année
    "d": ("24 heures", lambda n: n - timedelta(hours=24)), "w": ("7 jours", lambda n: n - timedelta(days=7)),
    "m": ("30 jours", lambda n: n - timedelta(days=30)), "y": ("12 mois", lambda n: n - timedelta(days=365)),
    "wtd": ("depuis lundi", lambda n: (n - timedelta(days=n.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)),
    "mtd": ("depuis le début du mois", lambda n: n.replace(day=1, hour=0, minute=0, second=0, microsecond=0)),
    "ytd": ("depuis le 1er janvier", lambda n: n.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)),
}
PERIOD_WORDS = {"jour": "d", "day": "d", "semaine": "w", "week": "w", "mois": "m", "month": "m", "an": "y", "annee": "y", "year": "y",
                "wtd": "wtd", "mtd": "mtd", "ytd": "ytd", "1d": "d", "7d": "w", "30d": "m", "365d": "y"}
METRIC_WORDS = {"temperature": "temperature", "temp": "temperature", "pression": "pressure", "pressure": "pressure",
                "humidity": "humidity", "humidite": "humidity", "vent": "wind", "wind": "wind",
                "data": "data", "debit": "data", "reseau": "data", "modem": "data"}
GRAPH_USAGE = ("📈 /graph <période> [grandeur]\n• période : d (24 h, comme dans le résumé), w (7 j), m (30 j), y (12 mois), wtd / mtd / ytd (depuis lundi / le début du mois / de "
               "l'année)\n• mot libre : tension, dioxyde, bruit, salon… (toutes les séries dont le nom contient le mot, un graphique par unité)\n• grandeur : temperature, pression, humidity, vent ou data (débit du modem, avec les totaux ; une seule ; sans mot, les quatre premières)\nEx. /graph d · /graph w · /graph mtd pression · /graph d temperature · /graph w vent · /graph d data · /graph d tension · /graph w dioxyde")


def stats_points(rows, max_gap=timedelta(days=1.6)):
    """Lignes de statistiques [(début du jour, moyenne, min, max)] -> (courbe des moyennes, zone min-max), points placés à midi.
    Un trou de plus de `max_gap` (capteur muet quelques jours) coupe la courbe : un point (heure, None) sert de séparateur."""
    mean, band = [], []
    for start, avg, lo, hi in rows:
        if avg is None or lo is None or hi is None:
            continue
        t = start + timedelta(hours=12)
        if mean and mean[-1][1] is not None and t - mean[-1][0] > max_gap:
            mean.append((mean[-1][0] + (t - mean[-1][0]) / 2, None))
            band.append((mean[-1][0], None, None))
        mean.append((t, avg))
        band.append((t, lo, hi))
    return mean, band


def generic_graph(tokens, label, start, now, debug=False):
    """/graph <période> <mot> : toutes les séries numériques (capteurs avec unité) dont le nom, l'entity_id, l'appareil ou l'unité contient tous les mots,
    un graphique par unité (au plus 4), une couleur par série (8 au plus). -> (png, légende) ou message."""
    import chart
    sts = states()
    try:
        dmap = devices_map()
    except Exception:
        dmap = {}
    found = []
    for eid, (name, unit) in discover(sts).items():
        if not eid.startswith("sensor."):
            continue
        blob = norm(" ".join(x for x in (eid, name, (dmap.get(eid) or {}).get("n"), (dmap.get(eid) or {}).get("o")) if x))
        if all(t in blob or ALIASES.get(t, t) in blob or t == norm(unit) for t in tokens):
            found.append((eid, name, unit))
    climates = []  # thermostats : mesure et consigne sont des ATTRIBUTS de l'entité climate, pas des capteurs
    for st in sts:
        eid = st["entity_id"]
        if not eid.startswith("climate."):
            continue
        name = (st.get("attributes") or {}).get("friendly_name", eid)
        blob = norm(" ".join(x for x in (eid, name, (dmap.get(eid) or {}).get("n")) if x))
        if all(t in blob or ALIASES.get(t, t) in blob or t in ("temperature", "thermostat", "chauffage") for t in tokens):
            climates.append((eid, name))
    if not found and not climates:
        return f"Aucune série numérique ne correspond à « {' '.join(tokens)} ».\n\n{GRAPH_USAGE}"
    found.sort(key=lambda f: (f[2], f[1].lower()))
    units = []
    for _, _, u in found:
        if u not in units:
            units.append(u)
    keep_units = units[:4]
    room = max(0, len(chart.PALETTE) - len(climates))
    shown = [f for f in found if f[2] in keep_units][:room]
    skipped = len(found) - len(shown)
    if debug:
        return (f"🔧 /graph {' '.join(tokens)} : {len(found)} série(s), {len(climates)} thermostat(s)\n"
                + "\n".join(f"• {e} [{u}] {n}" for e, n, u in found) + "".join(f"\n• {e} [°C : mesure et consigne] {n}" for e, n in climates))
    use_stats = (now - start) > timedelta(days=STATS_MIN_DAYS)
    long_span = (now - start) > timedelta(days=1.5)
    stats = {}
    if use_stats:
        try:
            import hastats
            stats = hastats.statistics(HA, CFG["ha_token"], [e for e, _, _ in shown], start.astimezone(), now.astimezone(), "day")
        except Exception as e:
            print(f"statistiques de HA illisibles : {type(e).__name__}: {e}", file=sys.stderr)
    hist = {} if (not shown or (stats and all(stats.get(e) for e, _, _ in shown))) else history([e for e, _, _ in shown], start.astimezone(), None)
    if hist:
        hist = smooth_hist(hist, {e: n for e, n, _ in shown}, start.astimezone())
    panels = {u: {"unit": u, "series": [], "ref": None, "clamp": None} for u in keep_units}
    if climates and "°C" not in panels:
        panels["°C"] = {"unit": "°C", "series": [], "ref": None, "clamp": None}
    legend = []
    for i, (eid, name, unit) in enumerate(shown):
        emoji, rgb = chart.PALETTE[i]
        if stats.get(eid):
            pts = stats_points(stats[eid])[0]
        else:
            series, _ = to_celsius(hist.get(eid, []), unit)
            pts = chart_points(series, start, now, 700 if long_span else None)
        vals = [v for _, v in pts if v is not None]
        if not vals:
            continue
        panels[unit]["series"].append((rgb, pts, False, False))
        sm = 0 if stats.get(eid) else smooth_minutes(name)  # les statistiques de HA sont déjà des moyennes par jour
        legend.append(f"{emoji} {name} : {min(vals):g} → {max(vals):g} {unit}, actuel {vals[-1]:g}" + (f" (moyenne glissante {sm} min)" if sm else ""))
    if climates:  # l'historique complet (avec attributs) : seulement pour les thermostats ; 10 jours au plus (pas de statistiques à long terme pour des attributs)
        full = http(f"{HA}/api/history/period/{start.astimezone().isoformat()}?" + urllib.parse.urlencode(
            {"filter_entity_id": ",".join(e for e, _ in climates), "end_time": datetime.now(timezone.utc).isoformat(), "significant_changes_only": "0"}), AUTH)
        rows = {lst[0]["entity_id"]: lst for lst in full if lst}
        for j, (eid, name) in enumerate(climates):
            emoji, rgb = chart.PALETTE[len(shown) + j]
            parts = []
            for attr, word, dashed in (("current_temperature", "mesure", False), ("temperature", "consigne", True)):
                fake = [{"state": str(r["attributes"][attr]), "last_changed": r.get("last_updated") or r["last_changed"]}
                        for r in rows.get(eid, []) if isinstance(r.get("attributes"), dict) and isinstance(r["attributes"].get(attr), (int, float))]
                pts = chart_points(fake, start, now, 700 if long_span else None)
                vals = [v for _, v in pts if v is not None]
                if vals:
                    panels["°C"]["series"].append((rgb, pts, False, dashed))
                    parts.append(f"{word} {min(vals):g} → {max(vals):g}, actuel {vals[-1]:g}")
            if parts:
                legend.append(f"{emoji} {name} (consigne en pointillés) : " + " · ".join(parts) + " °C")
    panels = [p for p in panels.values() if p["series"]]
    if not panels:
        return f"Aucune mesure pour « {' '.join(tokens)} » dans l'historique de HA sur cette période."
    marks = outage_marks(start, now)
    try:
        png = chart.render(panels, start, now, marks)
    except Exception as e:
        print(f"graphique impossible : {type(e).__name__}: {e}", file=sys.stderr)
        return "Graphique impossible (voir le journal du listener)."
    legend += marks_legend(marks)
    head = f"📈 {label} — « {' '.join(tokens)} » : {len(legend)} série(s)" + (" (thermostat : 10 jours au plus)" if climates and use_stats else "")
    if skipped:
        head += f"\n⚠️ {skipped} autre(s) série(s) non tracée(s) (8 couleurs, 4 unités) : précisez le mot"
    return png, (head + "\n" + "\n".join(legend))[:1000]


def graph_report(args, debug=False):
    """/graph : -> (png, légende) ou un message d'erreur (str). Jusqu'à 9 jours : tous les relevés de HA. Au-delà (m, y, mtd, ytd tard dans le mois) :
    les statistiques à long terme de HA (moyenne, minimum et maximum par jour, via WebSocket), avec une zone min-max translucide pour les températures ;
    si elles sont indisponibles, l'historique détaillé (10 jours au plus)."""
    period, metrics, free = "d", [], []
    for a in args:
        w = norm(a)
        if w == "debug":
            debug = True
        elif w in PERIODS or w in PERIOD_WORDS:
            period = PERIOD_WORDS.get(w, w)
        elif w in METRIC_WORDS:
            metrics.append(METRIC_WORDS[w])
        else:
            free.append(w)
    if free:  # mot libre (tension, dioxyde, salon…) : toutes les séries dont le nom contient ce mot, un graphique par unité
        label, begin = PERIODS[period]
        now = datetime.now()
        return generic_graph(free + [norm(a) for a in args if norm(a) in METRIC_WORDS], label, min(begin(now), now - timedelta(hours=2)), now, debug)
    metrics = metrics or ["temperature", "pressure", "humidity", "wind"]
    label, begin = PERIODS[period]
    now = datetime.now()
    start = min(begin(now), now - timedelta(hours=2))  # une période « to date » à peine commencée reste lisible
    sts = states()
    try:
        dmap = devices_map()
    except Exception:
        dmap = {}
    data = {m: [] for m in [*metrics, "dew"]}
    use_stats = (now - start) > timedelta(days=STATS_MIN_DAYS)
    long_span = (now - start) > timedelta(days=1.5)
    wanted = {}  # entity_id -> (nom, unité, grandeur)
    for eid, (name, unit) in discover(sts).items():
        metric = chart_metric(name, unit) if eid.startswith("sensor.") else None
        if metric in data and not (metric == "dew" and "temperature" not in metrics):
            wanted[eid] = (name, unit, metric)
    stats, stats_error = {}, None
    if use_stats and wanted:
        try:
            import hastats
            stats = hastats.statistics(HA, CFG["ha_token"], list(wanted), start.astimezone(), now.astimezone(), "day",
                                       {"temperature": "°C", "pressure": "hPa"})
        except Exception as e:
            stats_error = f"{type(e).__name__}: {e}"
            print(f"statistiques de HA illisibles : {stats_error}", file=sys.stderr)
    report = [f"🔧 /graph debug : {label}, du {start:%d/%m %Hh%M} au {now:%d/%m %Hh%M}" + (f" — statistiques : {stats_error or 'oui'}" if use_stats else "")]
    earliest, from_stats = None, 0
    for eid, (name, unit, metric) in wanted.items():
        dev = (dmap.get(eid) or {}).get("n") or chart_label(name, metric)
        if stats.get(eid):
            mean, band = stats_points(stats[eid])  # HA convertit déjà en °C et hPa (paramètre units)
            if mean:
                from_stats += 1
                if debug:
                    real = [b for b in band if b[1] is not None]
                    report.append(f"• {eid} [{metric}] appareil={(dmap.get(eid) or {}).get('n')} : {len(real)} jours de statistiques, de {real[0][0]:%d/%m} à "
                                  f"{real[-1][0]:%d/%m}, min {min(lo for _, lo, _ in real):g}, max {max(hi for _, _, hi in real):g}" + (", avec des trous" if len(real) < len(band) else ""))
                if metric == "data":  # débit moyen par jour ; total ≈ moyenne × 86400 s
                    total = sum(avg * 86400 * RATE_BYTES[unit] for _, avg, _, _ in stats[eid] if avg is not None)
                    data[metric].append((rate_role(name, unit), mean, unit, total))
                elif metric == "wind":  # rafales : maximum du jour ; vitesse et direction : moyenne
                    role = wind_role(name, unit)
                    pts = [(t, hi) for t, _, hi in band] if role in ("gust", "maxgust") else mean
                    data[metric].append((role, pts, unit, dev))
                else:
                    data[metric].append((chart_label(name, metric), mean, "", dev, band))
                continue
        series = history([eid], start.astimezone(), None).get(eid, [])
        if series:
            first = ts(series[0]).replace(tzinfo=None)
            earliest = first if earliest is None else min(earliest, first)
        s2, _ = to_celsius(series, unit)
        pts = chart_points(s2, start, now, 700 if long_span else None)
        if debug:
            raw = floats(s2)
            report.append(f"• {eid} [{metric}] appareil={(dmap.get(eid) or {}).get('n')} : {len(series)} relevés"
                          + (f", de {ts(series[0]):%d/%m %Hh%M} à {ts(series[-1]):%d/%m %Hh%M}, min {min(raw):g}, max {max(raw):g}" if raw else ", aucun relevé numérique"))
        if pts:
            if metric == "data":
                data[metric].append((rate_role(name, unit), pts, unit, rate_total(series, start.astimezone(), now.astimezone(), RATE_BYTES[unit])))
            else:
                data[metric].append((chart_label(name, metric, unit), pts, unit if metric == "wind" else "", dev))
    if debug:
        return "\n".join(report)
    if "temperature" in metrics and CHART_CLIMATE:
        try:
            for _, name, mes, cons in climate_series(sts, start, now, 700 if long_span else None):
                if mes:
                    data["temperature"].append((name, mes, "", name))
                if cons:
                    data.setdefault("setpoint", {})[name] = cons
        except Exception as e:
            print(f"thermostat hors graphique : {type(e).__name__}: {e}", file=sys.stderr)
    if not any(data[m] for m in metrics):
        return f"Aucune mesure ({', '.join(metrics)}) dans l'historique de HA sur cette période."
    _, png, caption = attach_chart("", data, start, now)
    head = f"📈 {label}"
    if "data" in metrics and routercount_text():
        head += "\n" + routercount_text()
    if from_stats:
        head += " — statistiques de HA : moyenne par jour" + (" et zone min-max" if any(m in CHART_BAND for m in metrics) else "")
    if use_stats and from_stats == 0:
        head += "\n⚠️ statistiques à long terme de HA indisponibles" + (f" ({stats_error})" if stats_error else "") + " : historique détaillé seulement"
    if long_span and earliest and earliest > start + (now - start) * 0.08 and from_stats == 0:
        head += f"\n⚠️ HA ne remonte que jusqu'au {earliest:%d/%m} (durée de conservation de l'historique, 10 jours par défaut)"
    return (png, f"{head}\n{caption}") if png else "Graphique impossible (voir le journal du listener)."


def build(with_chart=False):
    return build_report(with_chart)[0]


LAST_HEAD = ""  # le bloc « Highlights » du dernier résumé construit, pour /changes


def build_report(with_chart=True, detail=False):
    """-> (texte, png ou None, légende du graphique). Avec `with_chart`, les températures ne sont plus en lignes de texte : un
    graphique les montre toutes (une courbe par capteur), et sa légende donne le minimum, le maximum et la valeur actuelle."""
    sts = states()
    cur = {s["entity_id"]: s for s in sts}
    ents = discover(sts)
    armed = armed_entities(cur)
    for eid in armed:  # caméras et autres entités armables : résumées même si leur domaine n'est pas dans « domains »
        if eid in cur and eid not in ents and not is_ghost(cur[eid]):
            ents[eid] = (cur[eid].get("attributes", {}).get("friendly_name", eid), "")
    hist = history(list(ents))
    hist = smooth_hist(hist, {e: n for e, (n, _) in ents.items() if e.startswith("sensor.")})  # CO2 : moyenne glissante
    with_chart = with_chart and CHART
    sections = defaultdict(list)
    skipped = []
    alert_hl = []  # alertes de détecteurs / capteurs binaires du jour : [(nombre, texte)], reprises dans les « Highlights » en tête
    warn_lines = []  # avertissements du jour (batterie faible, tension anormale) : repris dans les « Highlights » en tête
    dev_lines, absorbed, dmap = [], set(), {}
    silent_rows = []
    try:  # regroupement par appareil : s'il échoue, on retombe sur une ligne par entité
        dmap = devices_map()
        try:  # appareils de mesure silencieux : signalés en tête, et leurs lignes (valeurs anciennes) ne sont pas répétées plus bas
            silent_rows = silent_devices(sts, dmap)
        except Exception as e:
            print(f"avertissement « sans nouvelles » impossible : {type(e).__name__}: {e}", file=sys.stderr)
        dev_lines, absorbed = device_lines(ents, hist, dmap, cur, skip_devs={r[3] for r in silent_rows})
    except Exception as e:
        print(f"regroupement par appareil impossible : {type(e).__name__}: {e}", file=sys.stderr)
    for l in dev_lines:  # une prise dont la tension sort de la plage normale
        warn = next((p for p in l.split(" · ") if "⚠️ tension" in p), None)
        if warn:
            warn_lines.append(f"⚡ {l.split(' : ', 1)[0]} : " + warn.replace("⚠️ ", "", 1))
    try:  # appareils dont l'intégration ne charge plus, caméras disparues ou indisponibles : signalés en tête
        missing_rows = monitored_missing(cur, armed, dmap)
    except Exception as e:
        print(f"appareils manquants illisibles : {type(e).__name__}: {e}", file=sys.stderr)
        missing_rows = []
    # appareils ayant au moins un détecteur / une caméra ; appareils ayant un aspirateur (Roomba…)
    det_devs = {dmap[e]["d"] for e, (n, _) in ents.items() if (dmap.get(e) or {}).get("d") and is_detector(e, n, armed)}
    vac_devs = {r["d"] for e, r in dmap.items() if e.startswith("vacuum.") and r.get("d")}
    silent_ids = {r[3] for r in silent_rows}
    rain = None  # s'il a plu sur la fenêtre : un graphique de pluie sous les autres, une seule ligne dans le texte ; sinon rien ne change
    if with_chart and RAIN_CHART:
        try:
            now_local = datetime.now()
            rain = rain_report(ents, hist, dmap, silent_ids, now_local - timedelta(hours=HOURS), now_local)
        except Exception as e:  # la pluie est un plus : jamais d'échec du résumé
            print(f"pluie hors graphique : {type(e).__name__}: {e}", file=sys.stderr)
    chart_data = {m: [] for m in [*CHART_METRICS, "dew"]} if with_chart else None  # grandeur -> [(libellé, [(heure, valeur)], note)]
    groups = defaultdict(list)  # appareil -> ses lignes
    det_groups = defaultdict(list)  # appareil de détection -> ses lignes
    data_groups = defaultdict(list)  # appareil (routeur 4G…) -> ses lignes de volume de données
    DET = "🛡 Détecteurs / caméras"
    # capteur annexe affiché à côté d'un capteur principal du même appareil (plage, ou total de la veille)
    annotations, annexes = {}, set()
    for rule in ANNOTATE:
        for eid, (name, unit) in ents.items():
            if rule["entity"] in norm(name):
                dev = (dmap.get(eid) or {}).get("d")
                for eid2, (name2, unit2) in ents.items():
                    if rule["with"] in norm(name2) and (dmap.get(eid2) or {}).get("d") == dev:
                        try:
                            if rule["mode"] == "yesterday":
                                y = yesterday_total(eid2)
                                text = f"{rule['label']} {y:g}{unit2} hier".strip() if y else "-"
                            else:
                                series2, unit2 = to_celsius(hist.get(eid2, []), unit2)
                                text = range_text(series2, unit2)
                        except Exception as e:  # l'annexe ne doit jamais faire échouer le résumé
                            print(f"annexe ignorée {eid2} : {type(e).__name__}: {e}", file=sys.stderr)
                            text = ""
                        annotations[eid] = (rule["mode"], rule["label"], text)
                        annexes.add(eid2)
                        break
    blocks = defaultdict(dict)  # (appareil, nom, titre) -> {rang: (libellé, unité, série, mode, état actuel, nom, entity_id)}
    for eid, (name, unit) in sorted(ents.items(), key=lambda kv: kv[1][0]):
        if eid in absorbed:
            continue
        if rain and eid in rain["ids"]:
            continue  # dessiné dans le graphique de pluie, résumé par une seule ligne
        if (dmap.get(eid) or {}).get("d") in silent_ids:
            continue
        if chart_data is not None and eid.startswith("sensor."):  # température, pression, humidité : dans les graphiques, pas dans le texte
            metric = chart_metric(name, unit)
            if metric == "wind" and wind_role(name, unit) == "maxgust":
                metric = None  # rafale max du jour : reste en ligne de texte dans le résumé (dessinée seulement par /graph)
            if metric in chart_data:
                s2, u2 = to_celsius(hist.get(eid, []), unit)
                pts = temperature_points(s2)
                if pts:
                    note = annotations.get(eid)
                    label = chart_label(name, metric, unit)
                    extra = unit if metric == "wind" else note[2] if note and note[2] else ""
                    chart_data[metric].append((label, pts, extra, (dmap.get(eid) or {}).get("n") or label))
                continue
        if eid in annexes:
            continue
        if any(h in norm(name) for h in HIDE_NAMES):
            continue
        if (dmap.get(eid) or {}).get("d") in vac_devs and eid.startswith("binary_sensor.") and "charging" in norm(name):
            continue  # « Charging » du Roomba : pas une alerte utile
        series = hist.get(eid, [])
        dom = eid.split(".")[0]
        info = dmap.get(eid) or {}
        dev = info.get("d")
        dname = info.get("n") if dev else ATTACH.get(eid)
        label = name  # sous un appareil, son nom est retiré du libellé de l'entité
        if dname and name.lower().startswith(dname.lower()):
            label = name[len(dname):].strip(" -:") or name
        sm = smooth_minutes(name) if eid.startswith("sensor.") else 0
        if sm:
            label = f"{label} (moy. {sm} min)"
        detector = is_detector(eid, name, armed) or dev in det_devs
        if dom == "sensor":
            series, unit = to_celsius(series, unit)
            slot = next(((b["title"], i, ln) for b in BLOCKS for i, ln in enumerate(b["lines"])
                         if ln["match"] in norm(name)), None)
            if slot and not is_battery(name):  # vent… : lignes regroupées, valeurs maximales de la fenêtre
                title, rank, ln = slot
                blocks[(dev or dname, dname, title)][rank] = (label, unit, series, ln["mode"], cur.get(eid), name, eid)
                continue
        try:  # une entité aux données inattendues ne doit pas faire échouer tout le résumé
            if dom == "sensor":
                if is_battery(name):
                    line = battery_line(label, unit, series)  # rien au-dessus du seuil, ⚠️ en dessous
                    if line:
                        warn_lines.append("🔋 " + (f"{dname} : " if dname else "") + line.replace("⚠️ ", "", 1))
                elif unit in RATE_BYTES:
                    line = traffic_line(label, unit, series)  # volume (intégrale du débit) et pic, plutôt que la vitesse
                    if line:  # rangé dans la section « Data », pas dans l'appareil
                        put(data_groups[dname or ""], ("  • " if dname else "• ") + line)
                        continue
                else:
                    note = annotations.get(eid)
                    if note and note[0] == "yesterday":  # « Monthly Rain : 10.4mm (daily 1.5mm hier) » / « (-) »
                        v = floats(series)
                        line = f"{label} : {v[-1]:g}{unit} ({note[2]})" if v else None
                    else:
                        line = numeric_line(f"{label} ({note[1]})" if note and note[1] else label, unit, series)
                        if line and note and note[2]:
                            line += f" ({note[2]})"
                    zero = next((h for h in HIDE_ZERO if h["match"] in norm(name)), None)
                    if line and zero:  # ex. « Event Rain » : pas de ligne quand il ne pleut pas
                        now_v = floats([cur[eid]]) if eid in cur else floats(series[-1:])
                        values = now_v if zero["when"] == "current" else floats(series)
                        if values and all(v == 0 for v in values):
                            line = None
                    if dev in vac_devs:
                        # aspirateur : seulement les compteurs de missions, avec leur variation entre parenthèses ; ceux qui n'ont pas
                        # varié sont masqués, sauf le total qui est toujours là ; le reste (durées…) n'est pas dans le résumé
                        v, low = floats(series), norm(name)
                        if "missions" in low and v:
                            delta = v[-1] - v[0]
                            if delta:
                                line = f"{label} : {v[-1]:g} ({delta:+g})"
                            else:
                                line = f"{label} : {v[-1]:g} (-)" if "total missions" in low else None
                        else:
                            line = None
                key = "📈 Capteurs"
            elif dom == "binary_sensor":
                line = alert_line(label, series)
                rule = next((m for m in MIN_ALERTS if m["match"] in norm(name)), None)
                if line and rule and len(on_events(series)) < rule["min"]:
                    line = None
                if line:
                    alert_hl.append((len(on_events(series)), (f"{dname} : " if dname else "") + line))
                key = "🚨 Alertes"
            elif eid in armed or dom == "camera":
                line = armed_line(label, series, cur.get(eid))
                key = DET
            else:
                line = switch_line(label, series)
                key = "🔌 Switches / lumières"
            if detector and dom in ("binary_sensor", "input_boolean", "camera"):
                key = DET
            if dom == "input_boolean" and detector:
                line = armed_line(label, series, cur.get(eid))
        except Exception as e:
            print(f"entité ignorée {eid} : {type(e).__name__}: {e}", file=sys.stderr)
            skipped.append(eid)
            continue
        if line:
            if dname and (dev in det_devs or (not dev and detector)):
                put(det_groups[dname], "  • " + line, order_key(name))
            elif dname:
                put(groups[dname], "  • " + line, order_key(name))
            else:
                put(sections[key], "• " + line, order_key(name))
    for (dev, dname, title), members in blocks.items():  # lignes d'un bloc : à la suite, dans l'ordre configuré
        for rank in sorted(members):
            label, unit, series, mode, current, name, eid = members[rank]
            try:
                line = block_line(label, unit, series, mode, current, name, eid)
            except Exception as e:
                print(f"ligne ignorée {name} : {type(e).__name__}: {e}", file=sys.stderr)
                continue
            if not line:
                continue
            order = f"{title.lower()}\x00{rank:03d}"
            if dname and dev in det_devs:
                put(det_groups[dname], "  • " + line, order)
            elif dname:
                put(groups[dname], "  • " + line, order)
            else:
                put(sections["📈 Capteurs"], "• " + line, order)
    if rain:
        if rain.get("dev"):
            put(groups[rain["dev"]], "  • " + rain_line(rain), order_key("monthly rain"))
        else:
            put(sections["📈 Capteurs"], "• " + rain_line(rain), order_key("monthly rain"))
    for l in dev_lines:
        put(sections["🔌 Switches / lumières"], "• " + l)
    text = f"☀️ Résumé du {datetime.now():%d/%m} (dernières {HOURS} h)"
    global LAST_HEAD
    head_block = ""
    try:  # « Highlights du jour », tout en haut : arrêts du Pi et de HA, appareils muets, alimentation, batteries et tensions, puis les changements vs l'habituel (hors pluie et vent)
        import changes  # import tardif : changes importe summary
        if changes.ENABLED:
            extra = [(-0.8, l) for l in silent_lines(silent_rows, missing_rows)] + [(0.5, w) for w in warn_lines]
            top = sorted(alert_hl, key=lambda a: -a[0])
            extra += [(-0.9, f"🚨 {t}") for _, t in top[:4]]  # les plus chargées d'abord ; le détail est dans la section « Alertes »
            if len(top) > 4:
                extra.append((-0.9, f"🚨 … et {len(top) - 4} autre(s) capteur(s) en alerte"))
            alert = power_parts()[1]
            if alert:
                extra.append((-0.7, alert.replace("\n   → ", " : ")))
            head_block = changes.text({r[1] for r in silent_rows} | {r[0] for r in missing_rows}, detail=detail, extra=extra)
            text += f"\n\n{head_block}"
    except Exception as e:
        print(f"highlights impossibles : {type(e).__name__}: {e}", file=sys.stderr)
        head_block = ""
    LAST_HEAD = head_block
    if not head_block:  # sans le bloc du haut (désactivé ou en échec) : les appareils muets restent en tête, comme avant
        try:
            text += silent_text(silent_rows, missing_rows)
        except Exception as e:
            print(f"avertissement « sans nouvelles » impossible : {type(e).__name__}: {e}", file=sys.stderr)
    for key in ("📈 Capteurs", "🚨 Alertes", "🔌 Switches / lumières", DET):  # ordre fixe
        body = lines_of(sections.get(key, []))
        if key == DET:
            for dname in sorted(det_groups, key=str.lower):
                body += group_block(dname, lines_of(det_groups[dname]))
        if body:
            text += f"\n\n{key}\n" + "\n".join(body)
    if groups:
        text += "\n\n🏠 Appareils"
        for dname in sorted(groups, key=str.lower):
            text += "\n" + "\n".join(group_block(dname, lines_of(groups[dname])))
    data_title, data_lines = data_section_lines()
    if data_lines:  # trois lignes : total du routeur, calcul du script, reste du Pi
        text += f"\n\n{data_title}\n" + "\n".join(data_lines)
    if skipped:
        shown = ", ".join(skipped[:5]) + ("…" if len(skipped) > 5 else "")
        text += (f"\n\n⚠️ {len(skipped)} entité{'s' if len(skipped) > 1 else ''} ignorée"
                 f"{'s' if len(skipped) > 1 else ''} (données illisibles, détail dans run.log) : {shown}")
    png, caption = None, ""
    if chart_data is not None and "temperature" in chart_data and CHART_CLIMATE:
        try:
            now_local = datetime.now()
            for _, name, mes, cons in climate_series(sts, now_local - timedelta(hours=HOURS), now_local):
                if mes:
                    chart_data["temperature"].append((name, mes, "", name))
                if cons:
                    chart_data.setdefault("setpoint", {})[name] = cons
        except Exception as e:  # le thermostat est un plus : jamais d'échec du résumé
            print(f"thermostat hors graphique : {type(e).__name__}: {e}", file=sys.stderr)
    if rain and chart_data is not None:
        chart_data["rain"] = rain
    if chart_data and (any(chart_data[m] for m in CHART_METRICS) or chart_data.get("rain")):
        text, png, caption = attach_chart(text, chart_data)
    return text + power_text(reboot="⏻" not in head_block, alert=not head_block), png, caption


def _chats(owner_only, also):
    primary = str(CFG["telegram_chat_id"])
    chats = [primary]
    if not owner_only:
        for c in [*(also or []), *id_list(CFG.get("telegram_notify_chats"))]:
            if c is not None and str(c) not in chats:
                chats.append(str(c))
    return primary, chats


def send(text, owner_only=False, also=None):
    """Envoie au chat du propriétaire, puis aux chats `also` (celui d'où une commande a été lancée : suites d'une commande dans un
    groupe), puis à ceux de « telegram_notify_chats » (sauf `owner_only`, qui n'écrit qu'au propriétaire).
    Seul un échec vers le chat du propriétaire est une erreur : un groupe injoignable ne bloque rien."""
    primary, chats = _chats(owner_only, also)
    for chat in chats:
        try:
            _send_to(chat, text)
        except Exception as e:
            if chat == primary:
                raise
            print(f"envoi vers {chat} KO : {type(e).__name__}: {e}", file=sys.stderr)


def send_photo(png, caption, owner_only=False, also=None):
    """Envoie une image PNG (sendPhoto) aux mêmes chats que `send`. Une erreur n'est jamais fatale : l'image est un plus."""
    primary, chats = _chats(owner_only, also)
    for chat in chats:
        try:
            _send_photo_to(chat, png, caption)
        except Exception as e:
            print(f"envoi du graphique vers {chat} KO : {type(e).__name__}: {e}", file=sys.stderr)


def _send_photo_to(chat_id, png, caption):
    import uuid
    b = uuid.uuid4().hex
    field = lambda name, val: (f"--{b}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n").encode() + val.encode() + b"\r\n"
    body = (field("chat_id", str(chat_id)) + field("caption", caption[:1000])
            + (f"--{b}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"temperatures.png\"\r\n"
               "Content-Type: image/png\r\n\r\n").encode() + png + b"\r\n" + f"--{b}--\r\n".encode())
    for attempt in (1, 2, 3):
        try:
            http(f"https://api.telegram.org/bot{CFG['telegram_token']}/sendPhoto",
                 headers={"Content-Type": f"multipart/form-data; boundary={b}"}, data=body)
            return
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == 3:
                raise
        except OSError:
            if attempt == 3:
                raise
        time.sleep(SEND_RETRY_DELAY)


def _send_to(chat_id, text):
    # Telegram limite à 4096 caractères par message
    for i in range(0, len(text), 4000):
        for attempt in (1, 2, 3):
            try:
                http(
                    f"https://api.telegram.org/bot{CFG['telegram_token']}/sendMessage",
                    data=urllib.parse.urlencode({"chat_id": chat_id, "text": text[i:i + 4000]}).encode(),
                )
                break
            except urllib.error.HTTPError as e:  # 4xx = notre faute, inutile de réessayer
                if e.code < 500 or attempt == 3:
                    raise
            except OSError:  # DNS, connexion, timeout
                if attempt == 3:
                    raise
            time.sleep(SEND_RETRY_DELAY)


def main():
    try:
        git_bytes = int(os.environ.get("GIT_BYTES") or 0)  # fourni par run.sh
    except ValueError:
        git_bytes = 0
    if "--dry" in sys.argv:
        text, png, caption = build_report()
        print(text)
        if png:
            Path("temperatures.png").write_bytes(png)
            print(f"\n[graphique écrit dans temperatures.png]\n{caption}")
        return
    if not load_state()["monitor"]:
        heartbeat()  # le script a bien tourné, il est juste en pause (/stop monitor)
        log_net("summary", git_bytes)
        return
    try:
        text, png, caption = build_report()
        send(text)
        if png:
            send_photo(png, caption)
    except Exception:
        err = traceback.format_exc()
        print(err, file=sys.stderr)
        heartbeat(ok=False, body=err)  # la trace est lisible dans le Log du check
        try:
            log_net("summary", git_bytes)  # la data d'un run en échec compte aussi (pull, Telegram partiel)
        except Exception:
            traceback.print_exc()
        sys.exit(3)  # 3 = échec déjà signalé à Healthchecks (run.sh ne le redouble pas)
    heartbeat()
    try:
        log_net("summary", git_bytes)
    except Exception:  # la comptabilité ne doit pas transformer un envoi réussi en alerte
        traceback.print_exc()


if __name__ == "__main__":
    main()
