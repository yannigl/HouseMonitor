"""/diag [mot] : diagnostic à distance d'une intégration ou d'un appareil de Home Assistant (par défaut « netatmo »), pour comprendre pourquoi un appareil « a disparu ».
Quatre sources, de la plus générale à la plus précise :
  1. l'INTÉGRATION : chargée, en nouvelle tentative (service injoignable), en erreur (jeton expiré) ;
  2. le REGISTRE des appareils de HA : l'appareil existe-t-il encore, est-il DÉSACTIVÉ (par l'intégration ou par vous), masqué ?
  3. les ÉTATS en direct : ses entités répondent-elles, ou sont-elles « fantômes » (dans le registre mais plus fournies par l'intégration) ?
  4. le JOURNAL de HA : dernières erreurs qui mentionnent le mot (jeton, limite d'API « 429 », délai dépassé).
Sans rien modifier : lecture seule."""
import sys
import urllib.error
import urllib.request

import hacontrol
import hastats
import summary
from common import CFG, norm


def _log_lines(word, limit=8):
    """Dernières lignes du journal de HA qui mentionnent `word` (erreurs et avertissements d'abord), ou un message si le journal n'est pas lisible."""
    try:
        req = urllib.request.Request(f"{summary.HA}/api/error_log", headers=summary.AUTH)
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read(20_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return [f"journal de HA non lisible par l'API (HTTP {e.code}) : sur le Pi, docker logs --since 2h homeassistant 2>&1 | grep -i {word}"]
    except Exception as e:
        return [f"journal de HA non lisible ({type(e).__name__})"]
    hits = [l for l in raw.splitlines() if word in l.lower()]
    bad = [l for l in hits if any(k in l for k in ("ERROR", "WARNING", "429", "Timeout", "timeout"))]
    shown = (bad or hits)[-limit:]
    return [l[:230] for l in shown] or [f"aucune ligne du journal ne mentionne « {word} »"]


def report(query="netatmo"):
    """Le premier mot désigne l'intégration (et sert à chercher dans le journal) ; les mots suivants affinent l'appareil : « netatmo thermostat »."""
    words = norm(query).split() or ["netatmo"]
    word, shown_query = words[0], " ".join(words)
    out = [f"🩺 Diagnostic « {shown_query} »"]
    hints = []
    # 1. intégration
    loaded = None
    try:
        found = hacontrol.entries(word)
        if not found:
            out.append(f"🔌 Intégration « {word} » : aucune entrée de configuration (ce n'est pas le nom d'une intégration, ou elle a été supprimée)")
        for en in found:
            state = en.get("state")
            loaded = state == "loaded" if loaded is None else loaded and state == "loaded"
            out.append(f"🔌 {en.get('title') or word} : {hacontrol.STATES.get(state, state)}" + (f"\n   raison : {en['reason']}" if en.get("reason") else ""))
            if "cloud" in norm(en.get("title")):
                hints.append("cette connexion passe par le lien Home Assistant Cloud (Nabu Casa) : son quota d'API Netatmo est partagé avec d'autres installations et la documentation de HA recommande plutôt "
                             "un compte développeur Netatmo personnel (identifiants d'application dans HA). Sans accès HTTPS sur le port 443, le webhook ne s'enregistre pas et Netatmo n'est interrogé que périodiquement")
            if state in ("setup_retry", "setup_error", "not_loaded"):
                hints.append("l'intégration n'est pas chargée : /restart netatmo la recharge ; une erreur d'authentification demande de la reconnecter dans Home Assistant (Paramètres, Appareils et services)")
    except Exception as e:
        out.append(f"🔌 Intégrations illisibles : {type(e).__name__} : {e}")
    # 2. registres
    try:
        devices = hastats.command(summary.HA, CFG["ha_token"], {"type": "config/device_registry/list"})
        registry = hastats.command(summary.HA, CFG["ha_token"], {"type": "config/entity_registry/list"})
    except Exception as e:
        out.append(f"📋 Registres de HA illisibles : {type(e).__name__} : {e}")
        return "\n".join(out + ["", *_tail(word)])
    by_dev = {}
    for e in registry:
        by_dev.setdefault(e.get("device_id"), []).append(e)
    mine = []
    for d in devices:
        ents = by_dev.get(d["id"], [])
        blob = norm(" ".join([str(d.get(k) or "") for k in ("name", "name_by_user", "manufacturer", "model")]
                             + [e["entity_id"] + " " + str(e.get("name") or e.get("original_name") or "") + " " + str(e.get("platform") or "") for e in ents]))
        if all(w in blob for w in words):
            mine.append((d, ents))
    live = {s["entity_id"]: s for s in summary.states()}
    up = lambda ents: [e for e in ents if e["entity_id"] in live and not live[e["entity_id"]].get("attributes", {}).get("restored") and live[e["entity_id"]]["state"] != "unavailable"]
    family = [(d, by_dev.get(d["id"], [])) for d in devices if word in norm(" ".join(str(d.get(k) or "") for k in ("name", "name_by_user", "manufacturer", "model")))
              or any(word in norm(e["entity_id"] + " " + str(e.get("platform") or "")) for e in by_dev.get(d["id"], []))]
    family = [(d, e) for d, e in family if not d.get("disabled_by") and e]
    family_up = sum(1 for _, e in family if up(e))
    is_ghost = lambda e: e["entity_id"] in live and live[e["entity_id"]].get("attributes", {}).get("restored")
    is_wait = lambda e: e["entity_id"] in live and not live[e["entity_id"]].get("attributes", {}).get("restored") and live[e["entity_id"]]["state"] == "unavailable"
    family_wait = sum(1 for _, e in family if not up(e) and any(is_wait(x) for x in e))
    family_ghost = sum(1 for _, e in family if not up(e) and not any(is_wait(x) for x in e) and any(is_ghost(x) for x in e))
    by_id = {d["id"]: d for d in devices}

    def root(d):
        seen = set()
        while d.get("via_device_id") in by_id and d["id"] not in seen:
            seen.add(d["id"])
            d = by_id[d["via_device_id"]]
        return d
    homes = {}
    for d in devices:
        if word in norm(" ".join(str(d.get(k) or "") for k in ("name", "name_by_user", "manufacturer", "model"))) or any(word in norm(e["entity_id"]) for e in by_dev.get(d["id"], [])):
            r = root(d)
            homes.setdefault(r["id"], (r, []))[1].append(d)
    out.append(f"📊 Ensemble « {word} » : {family_up} appareil(s) sur {len(family)} en marche"
               + (f", {family_wait} en attente de données (fournis par l'intégration mais indisponibles)" if family_wait else "")
               + (f", {family_ghost} fantôme(s) (plus fournis du tout)" if family_ghost else ""))
    if family_wait and not family_up:
        hints.append(f"aucun appareil « {word} » n'a encore de données mais {family_wait} sont bien fournis par l'intégration : juste après un rechargement, Netatmo est interrogé peu à peu ; refaire /diag dans 10 minutes avant de conclure")
    if any(len(v[1]) > 1 for v in homes.values()):  # les appareils groupés par maison, d'après les liens entre appareils de HA
        out.append("🏠 Maisons vues par HA :")
        for r, members in sorted(homes.values(), key=lambda v: (v[0].get("name_by_user") or v[0].get("name") or "").lower()):
            rn = r.get("name_by_user") or r.get("name") or r["id"][:8]
            kids = [m.get("name_by_user") or m.get("name") or m["id"][:8] for m in members if m["id"] != r["id"]]
            out.append(f"   {rn}{' ⛔' if r.get('disabled_by') else ''} : " + (", ".join(sorted(kids)) if kids else "(aucun autre appareil)"))
    out.append(f"📋 Registre : {len(mine)} appareil(s) correspondant à « {shown_query} »")
    for d, ents in sorted(mine, key=lambda m: (m[0].get("name_by_user") or m[0].get("name") or "").lower())[:16]:
        name = d.get("name_by_user") or d.get("name") or d["id"][:8]
        status = "⛔ désactivé par " + ("vous" if d["disabled_by"] == "user" else "l'intégration" if d["disabled_by"] == "integration" else str(d["disabled_by"])) if d.get("disabled_by") else "actif"
        off = [e for e in ents if e.get("disabled_by")]
        hid = [e for e in ents if e.get("hidden_by")]
        alive = [e for e in ents if e["entity_id"] in live and not live[e["entity_id"]].get("attributes", {}).get("restored") and live[e["entity_id"]]["state"] != "unavailable"]
        ghost = [e for e in ents if e["entity_id"] in live and live[e["entity_id"]].get("attributes", {}).get("restored")]
        gone = [e for e in ents if not e.get("disabled_by") and e["entity_id"] not in live]
        wait = [e for e in ents if is_wait(e)]
        line = f"• {name}" + (f" ({d['model']})" if d.get("model") else "") + f" : {status}, {len(ents)} entité(s) : {len(alive)} en marche"
        for n, label in ((len(wait), "indisponible(s)"), (len(ghost), "fantôme(s)"), (len(off), "désactivée(s)"), (len(hid), "masquée(s)"), (len(gone), "absente(s) de l'état")):
            line += f", {n} {label}" if n else ""
        out.append(line)
        for e in ents:
            if e["entity_id"].startswith("climate."):
                s = live.get(e["entity_id"])
                out.append(f"   {e['entity_id']} : " + ("désactivée (" + str(e["disabled_by"]) + ")" if e.get("disabled_by") else f"{s['state']}" + (" 👻 fantôme" if s.get("attributes", {}).get("restored") else "") if s else "aucun état"))
        if d.get("disabled_by"):
            hints.append(f"« {name} » est désactivé ({d['disabled_by']}) : le réactiver dans Home Assistant, Paramètres, Appareils et services, Netatmo, appareils désactivés")
        elif ents and not alive and loaded and d.get("model") == "Home":
            hints.append(f"la MAISON « {name} » n'est plus fournie du tout par Netatmo à cette autorisation (ses relais et thermostats en dépendent) : ce n'est donc pas un thermostat isolé, mais la maison entière")
        elif ents and not alive and loaded:
            hints.append(f"« {name} » est connu de HA mais l'intégration, pourtant chargée, ne le fournit plus : Netatmo ne le renvoie plus à ce compte (maison retirée ou droits modifiés) ou sa clé d'accès a expiré ; à comparer avec l'application Netatmo")
            if family_up == 0 and family and not family_wait:
                hints.append(f"aucun appareil « {word} » ne répond, pas seulement celui-ci : c'est la connexion ou le jeton qui est en cause, pas l'appareil")
            elif family_up:
                hints.append(f"le reste de « {word} » marche ({family_up} appareil(s)) : le problème est propre à ce type d'appareil, typiquement une autorisation manquante (thermostats), pas la connexion")
    if len(mine) > 16:
        out.append(f"• … et {len(mine) - 16} autre(s) : précisez avec un mot de plus")
    if not mine:
        hints.append(f"aucun appareil « {shown_query} » dans le registre de HA : il a été supprimé de HA (à la main, ou par un rechargement qui ne le retrouve plus). Le recréer demande de recharger l'intégration (/restart {word}) ; "
                     "s'il ne revient pas, le service ne le renvoie pas à ce compte : à comparer avec son application")
    out += ["", *_tail(word)]
    if hints:
        out += ["", "💡 " + "\n💡 ".join(dict.fromkeys(hints))]
    return "\n".join(out)


def _tail(word):
    return ["📜 Journal de HA :"] + [f"   {l}" for l in _log_lines(word)]


if __name__ == "__main__":  # python3 diag.py [mot]
    print(report(sys.argv[1] if sys.argv[1:] else "netatmo"))
