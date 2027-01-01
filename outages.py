"""Coupures : /coupures [heures] reconstitue les arrêts du Pi, les démarrages de Home Assistant et les prises qui ont redémarré, et dit si la coupure
était générale (prise + Pi) ou limitée à une prise.

Trois sources :
• SIGNE DE VIE du listener (uptime_beat.json, toutes les `beat_seconds`, 120 par défaut) : au démarrage, si le Pi a redémarré depuis le dernier signe, l'arrêt est noté dans
  outages_log.json avec ses heures exactes et son caractère propre (arrêt demandé) ou brutal (coupure de courant, plantage). Disponible à partir de la mise en service de ce code ;
• JOURNAL DE HA (/api/logbook) : ses « started » / « stopped », même pour le passé ;
• COMPTEUR D'ÉNERGIE des prises (kWh / Wh) : une prise qui perd le courant revient à sa dernière valeur sauvegardée (38,39 → 38,36 kWh) : le compteur RECULE.
La date du retour de la prise est celle du premier relevé qui suit ; HA ne la voit que lorsque Zigbee est reparti, donc après son propre démarrage.
• SUIVI DE HA : le listener interroge l'API locale de HA toutes les 30 s et note chaque indisponibilité (redémarrage, mise à jour, plantage) avec ses heures ; /graph et le graphique du résumé
  grisent ces arrêts et coupent les courbes, ainsi que ceux du Pi.
config.json -> "outages": {"beat_seconds": 120}"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import summary
from common import CFG, HERE

BEAT = HERE / "uptime_beat.json"  # {"t": dernier signe de vie, "boot": heure de démarrage du Pi, "clean": arrêt propre}
LOG = HERE / "outages_log.json"  # [{"down": dernier signe avant l'arrêt, "back": démarrage du Pi, "clean": arrêt demandé ?}]
EVERY = CFG.get("outages", {}).get("beat_seconds", 120)
HA_TICK = 30  # s entre deux interrogations de HA
MIN_DROP_KWH = 0.01  # une baisse plus petite est un arrondi, pas un redémarrage de prise


def _read(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(path, data):
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        print(f"{path.name} non écrit : {e}", file=sys.stderr)


PENDING = {}  # arrêt du Pi constaté au démarrage mais pas encore daté : l'horloge d'un Pi n'est pas à l'heure avant la synchronisation réseau


def boot_id():
    """Identifiant du démarrage en cours (change à chaque démarrage, stable pendant) : un Pi qui a redémarré se reconnaît sans dépendre de l'heure."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


def uptime():
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def clock_synced():
    """True / False si systemd dit que l'horloge est à l'heure (NTP), None s'il ne le dit pas."""
    try:
        r = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() == "yes" if r.returncode == 0 and r.stdout.strip() else None
    except Exception:
        return None


def beat(clean=False):
    data = {"t": time.time(), "boot_id": boot_id(), "clean": clean}
    if PENDING:
        data["pending"] = dict(PENDING)
    _write(BEAT, data)


def mark_clean():
    """Appelé quand le listener s'arrête sur SIGTERM (arrêt ou redémarrage demandé au système) : le prochain démarrage saura que l'arrêt était propre."""
    beat(clean=True)


def on_start():
    """Au démarrage du listener : si le Pi a redémarré depuis le dernier signe de vie (identifiant de démarrage différent), l'arrêt est noté « en attente » puis daté
    dès que l'horloge est à l'heure. Un Pi n'a pas d'horloge à pile : juste après le démarrage elle retarde de plusieurs minutes, et l'heure du démarrage calculée à ce moment-là est fausse."""
    prev, bid = _read(BEAT, None), boot_id()
    PENDING.clear()
    if prev:
        PENDING.update(prev.get("pending") or {})  # arrêt déjà constaté, listener relancé avant la synchronisation
        if prev.get("boot_id") and bid and prev["boot_id"] != bid:
            PENDING.update({"down": prev["t"], "clean": bool(prev.get("clean"))})
    beat()
    settle()


def settle():
    """Date l'arrêt en attente quand l'horloge est à l'heure (ou, à défaut de la savoir, après 15 min de marche)."""
    if not PENDING or "down" not in PENDING:
        PENDING.clear()
        return
    up = uptime() or 0.0
    synced = clock_synced()
    if (synced is False or (synced is None and up < 300)) and up < 900:
        return
    back = time.time() - up  # heure du démarrage, fiable maintenant
    event = {"kind": "pi", "down": PENDING["down"], "back": max(back, PENDING["down"]), "clean": bool(PENDING.get("clean"))}
    if back < PENDING["down"]:
        event["approx"] = True
    _log_event(event)
    PENDING.clear()
    beat()


def _log_event(event):
    log = _read(LOG, [])
    log.append(event)
    cut = time.time() - 90 * 86400
    _write(LOG, [e for e in log if e.get("back", 0) >= cut])


def ha_alive():
    """HA répond-il (API locale) ? Délai court : on ne bloque pas le listener sur un HA qui démarre."""
    import urllib.request
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{summary.HA}/api/", headers=summary.AUTH), timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


def track_ha(state, alive, now):
    """Une observation de HA ; `state` = {"ok": dernière fois vu en marche, "down": injoignable depuis}. -> événement {"kind": "ha", "down", "back"} au retour, sinon None.
    Au démarrage du listener HA est souvent encore absent (le Pi vient de démarrer) : cet arrêt-là est déjà noté comme arrêt du Pi, on ne le double pas."""
    if alive:
        event = {"kind": "ha", "down": state["ok"], "back": now} if state.get("down") and state.get("ok") is not None else None
        state["ok"], state["down"] = now, False
        return event
    if state.get("ok") is not None:
        state["down"] = True
    return None


def run():
    state, last_beat = {"ok": None, "down": False}, 0.0
    while True:
        now = time.time()
        try:
            event = track_ha(state, ha_alive(), now)
            if event:
                _log_event(event)
        except Exception as e:
            print(f"suivi de HA : {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        try:
            settle()
        except Exception as e:
            print(f"datation de l'arrêt du Pi : {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        if now - last_beat >= EVERY:
            beat()
            last_beat = now
        time.sleep(HA_TICK)


def start():
    on_start()
    if EVERY > 0:
        threading.Thread(target=run, daemon=True, name="uptime-beat").start()  # signe de vie du Pi, et suivi de HA toutes les 30 s


def pi_downs(start, end):
    """[(arrêt, retour, propre)] depuis le signe de vie du listener."""
    out = []
    for e in _read(LOG, []):
        if e.get("kind", "pi") != "pi":
            continue
        d, b = datetime.fromtimestamp(e["down"], timezone.utc), datetime.fromtimestamp(e["back"], timezone.utc)
        b = max(b, d)  # un retour daté avant l'arrêt (horloge pas encore à l'heure au démarrage) devient « retour inconnu » : b == d
        if b >= start and d <= end:
            out.append((d, b, e.get("clean", False)))
    return sorted(out)


def net_downs(start, end):
    """[(début, fin, modem redémarré ?)] : coupures d'Internet notées par la surveillance du modem (une minute ou plus)."""
    out = []
    for e in _read(LOG, []):
        if e.get("kind") == "net":
            d, b = datetime.fromtimestamp(e["down"], timezone.utc), datetime.fromtimestamp(e["back"], timezone.utc)
            if b >= start and d <= end:
                out.append((min(d, b), b, bool(e.get("rebooted"))))
    return sorted(out)


def modem_restarts(start, end):
    """Heures des redémarrages du modem 4G (automatiques ou /restart modem), d'après modem_state.json ; ceux qui ne tombent dans aucune coupure notée restent visibles."""
    try:
        times = json.loads((HERE / "modem_state.json").read_text()).get("times", [])
    except (OSError, ValueError):
        return []
    return sorted(t for t in (datetime.fromtimestamp(x, timezone.utc) for x in times if isinstance(x, (int, float))) if start <= t <= end)


def ha_downs(start, end):
    """[(arrêt, retour)] de HA seul (le Pi continuait), d'après le suivi du listener."""
    out = []
    for e in _read(LOG, []):
        if e.get("kind") == "ha":
            d, b = datetime.fromtimestamp(e["down"], timezone.utc), datetime.fromtimestamp(e["back"], timezone.utc)
            if b >= start and d <= end:
                out.append((d, b))
    return sorted(out)


def chart_marks(start, end):
    """Arrêts à marquer sur un graphique : [(début, fin, "Pi" ou "HA")] en heures locales sans fuseau, fusionnés s'ils se recouvrent.
    Un arrêt du Pi se prolonge de 2 min 30 : HA ne reprend ses relevés qu'après le démarrage du Pi."""
    spans = [(d, b + timedelta(seconds=150) if b > d else d + timedelta(minutes=6), "Pi") for d, b, _ in pi_downs(start, end)]  # retour inconnu : 6 min + [(d, b, "HA") for d, b in ha_downs(start, end)]
    merged = []
    for s, e, k in sorted(spans):
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e), "Pi" if "Pi" in (merged[-1][2], k) else "HA")
        else:
            merged.append((s, e, k))
    return [(s.astimezone().replace(tzinfo=None), e.astimezone().replace(tzinfo=None), k) for s, e, k in merged]


def ha_events(start, end):
    """Journal de HA : -> ({"started": [datetime], "stopped": [datetime]}, erreur ou None)."""
    out = {"started": [], "stopped": []}
    try:
        data = summary.http(f"{summary.HA}/api/logbook/{start.isoformat()}?end_time={urllib.parse.quote(end.isoformat(), safe='')}", summary.AUTH)
        for e in data:
            msg = str(e.get("message") or "").lower()
            if e.get("domain") == "homeassistant" and ("started" in msg or "stopped" in msg):
                out["started" if "started" in msg else "stopped"].append(datetime.fromisoformat(e["when"]).astimezone(timezone.utc))
        return out, None
    except Exception as e:
        return out, f"{type(e).__name__}: {e}"


def plug_cuts(start, end):
    """Prises dont le compteur d'énergie a reculé : [{"name", "before", "back", "from", "to"}]. `before` : dernier relevé du compteur avant, `back` : premier après."""
    cur = {s["entity_id"]: s for s in summary.states()}
    try:
        dmap = summary.devices_map()
    except Exception:
        dmap = {}
    plugs = {(dmap.get(e) or {}).get("d") for e in cur if e.startswith("switch.")} - {None}
    counters = {e: s for e, s in cur.items() if e.startswith("sensor.") and s.get("attributes", {}).get("unit_of_measurement") in summary.UNIT_KWH
                and (dmap.get(e) or {}).get("d") in plugs and not summary.is_ghost(s)}
    if not counters:
        return []
    hist = summary.history(list(counters), start, end)
    cuts = []
    for e, s in counters.items():
        f = summary.UNIT_KWH[s["attributes"]["unit_of_measurement"]]
        rows = []
        for st in hist.get(e, []):
            try:
                rows.append((summary.ts(st).astimezone(timezone.utc), float(st["state"])))
            except (ValueError, KeyError, TypeError):
                pass
        name = (dmap.get(e) or {}).get("n") or s["attributes"].get("friendly_name", e)
        for (t0, a), (t1, b) in zip(rows, rows[1:]):
            if (a - b) * f >= MIN_DROP_KWH:
                # « reset » : le compteur repart de zéro (la pompe Wi-Fi le fait à chaque démarrage de HA) ; une prise Zigbee qui perd le courant revient, elle, à sa dernière valeur sauvegardée
                cuts.append({"name": name, "before": t0, "back": t1, "from": a, "to": b, "unit": s["attributes"]["unit_of_measurement"], "reset": b * f <= 0.002})
    return sorted(cuts, key=lambda c: c["back"])


def analyse(cut, ha, ha_error, downs, others):
    """Texte de conclusion pour une prise qui a redémarré : coupure générale (HA / Pi arrêté en même temps) ou prise seule."""
    back = cut["back"]
    near = lambda t: back - timedelta(minutes=10) <= t <= back + timedelta(minutes=2)
    for d, b, clean in downs:  # signe de vie du listener : exact
        if back - timedelta(minutes=15) <= b <= back + timedelta(minutes=2):
            if clean:
                return f"Pi arrêté proprement {_span(d, b)} et la prise a perdu le courant en même temps : coupure volontaire (/shutdown) ou du secteur"
            return f"Pi arrêté {_span(d, b)} sans arrêt propre : coupure générale, courant du Pi et de la prise"
    starts = [t for t in ha["started"] if near(t)]
    if starts:
        return f"HA a démarré à {_h(starts[0])}, au même moment : coupure générale (courant du Pi et de la prise), ou redémarrage du Pi"
    if ha_error:
        return "Home Assistant a-t-il redémarré en même temps ? Impossible à dire : journal de HA illisible (/coupures debug)"
    twin = [o for o in others if o is not cut and abs((o["back"] - back).total_seconds()) <= 600]
    if twin:
        return f"{len(twin) + 1} prises en même temps ({', '.join(sorted({o['name'] for o in twin}))}), HA n'a pas redémarré : coupure d'un circuit sans le Pi"
    return "HA n'a pas redémarré : la prise seule a perdu le courant (circuit, prise défaillante ou micro-coupure locale)"


def _h(t):
    return f"{t.astimezone():%d/%m %Hh%M}"


def _span(d, b):
    """« de 15/12 20h38 à 20h42 », ou « vers 15/12 20h38 » quand l'heure du retour n'est pas connue."""
    return f"de {_h(d)} à {b.astimezone():%Hh%M}" if b > d else f"vers {_h(d)} (retour non daté)"


def report(hours=48.0, debug=False):
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    ha, ha_error = ha_events(start, end)
    if debug:
        try:
            raw = summary.http(f"{summary.HA}/api/logbook/{(end - timedelta(hours=2)).isoformat()}?end_time={urllib.parse.quote(end.isoformat(), safe='')}", summary.AUTH)
        except Exception as e:
            return f"🔧 /coupures debug : journal de HA illisible ({type(e).__name__}: {e})"
        keys = sorted({k for e in raw for k in e})
        sample = [e for e in raw if e.get("domain") == "homeassistant"][:5] or raw[:3]
        return (f"🔧 /coupures debug : {len(raw)} entrées sur 2 h, champs : {', '.join(keys)}\n" + "\n".join(json.dumps(e, ensure_ascii=False)[:300] for e in sample)
                + f"\nsuivi du Pi : {BEAT.name} {'présent' if BEAT.exists() else 'absent'}, {len(_read(LOG, []))} arrêt(s) noté(s)")
    downs = pi_downs(start, end)
    cuts = plug_cuts(start, end)
    lines = [f"🔌 Coupures, {hours:g} dernières heures"]
    lines.append("\n🖥 Pi et Home Assistant")
    for d, b, clean in downs:
        mins = int((b - d).total_seconds() // 60)  # l'arrêt est daté au dernier signe de vie (toutes les 2 min) : la durée est un minimum
        lines.append(f"• Pi arrêté {_span(d, b)}" + (f" ({mins} min)" if mins >= 1 else " (moins d'une minute)" if b > d else "") + " : " + ("arrêt demandé" if clean else "brutal, coupure de courant ou plantage"))
    for t in ha["started"]:
        lines.append(f"• HA démarré à {_h(t)}" + (" (arrêt propre avant)" if any(0 <= (t - s).total_seconds() <= 900 for s in ha["stopped"]) else ""))
    if not downs and not ha["started"]:
        lines.append("• aucun arrêt relevé" + (f" (journal de HA illisible : {ha_error})" if ha_error else ""))
    nets = net_downs(start, end)
    if nets:
        lines.append("\n📶 Internet (4G)")
        for d, b, rebooted in nets:
            lines.append(f"• Internet coupé de {_h(d)} à {b.astimezone():%Hh%M} ({max(1, round((b - d).total_seconds() / 60))} min)" + (" : modem redémarré automatiquement" if rebooted else ""))
    lines.append("\n⚡ Prises (compteur d'énergie revenu en arrière = la prise a redémarré)")
    if not cuts:
        lines.append("• aucune prise n'a redémarré")
    real = [c for c in cuts if not c["reset"]]
    for c in cuts:
        if c["reset"]:
            lines.append(f"• {c['name']} : compteur remis à zéro à {_h(c['back'])} ({c['from']:g} → 0 {c['unit']})")
            lines.append("   → ce type de compteur repart de 0 au démarrage de HA : repère d'un démarrage de HA, pas la preuve d'une coupure de la prise")
            continue
        lines.append(f"• {c['name']} : revenue à {_h(c['back'])} (dernier relevé du compteur à {_h(c['before'])}), {c['from']:g} → {c['to']:g} {c['unit']}")
        lines.append(f"   → {analyse(c, ha, ha_error, downs, real)}")
    if not downs:
        lines.append("\nℹ️ Le suivi exact des arrêts du Pi (signe de vie du listener) n'enregistre que ce qui arrive depuis la mise en service de ce code.")
    return "\n".join(lines)


if __name__ == "__main__":  # python3 outages.py [heures]
    print(report(float(sys.argv[1]) if sys.argv[1:] else 48.0))
