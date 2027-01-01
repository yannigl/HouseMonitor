#!/usr/bin/env python3
"""Écoute les commandes Telegram (long polling sur une connexion persistante) et
pinge Healthchecks toutes les N heures. Lancé par systemd (housemonitor-listener.service).

Commandes (depuis le chat configuré uniquement) :
  /status                      état des services + data 4G
  /data                        data 4G utilisée depuis le dernier reset
  /data reset                  remet le compteur à 0 (puis reset auto le même jour du mois suivant)
  /list                        les appareils HA, avec le nombre et le type de leurs entités
  /list <mot>                  le détail des appareils (ou entités) dont le nom, la pièce… contient <mot>
  /list all                    toutes les entités à plat, par domaine (nom + entity_id)
  /update                      le résumé du matin, maintenant
  /update all                  état actuel de toutes les entités (dernier changement)
  /on <nom> | /off <nom>               allume / éteint l'interrupteur d'un appareil (nom approximatif accepté)
  /arm all | <groupe> | <appareil>     arme (turn_on) les groupes définis dans config.json, ou un appareil d'un groupe
  /disarm all | <groupe> | <appareil>  désarme (turn_off), mêmes cibles (alias : /unarm)
  /stale [heures]              entités sans nouvelle depuis N h (24 par défaut) : les appareils à nettoyer
  /export [heures] <mot>       relevés bruts des capteurs qui contiennent le mot, en pièce jointe CSV (administrateurs)
  Les réponses > 4000 caractères partent en pièce jointe .txt.
  /stop ping   | /start ping   heartbeat Healthchecks
  /stop monitor| /start monitor résumé du matin
  /shutdown                    éteint le Pi après confirmation (/shutdown confirm), alias : /stop pi
  /diag [mot]                  diagnostic à distance d'une intégration ou d'un appareil de HA (netatmo par défaut) : intégration, registre, états, journal
  /changes                     les « Highlights du jour » du résumé, sans limite de lignes
  /coupures [heures] | debug   reconstitue les arrêts du Pi / de HA et les prises redémarrées : coupure générale ou prise seule ?
  /restore [heures] | list     remet en marche les prises allumées avant une coupure et revenues éteintes (list : sans rien actionner)
  /restart listener            relance le bot (relit config.json et le code)
  /restart netatmo             recharge l'intégration Netatmo dans HA (sans redémarrer HA)
  /restart homeassistant       redémarre HA (sans confirmation) ; /restart pi : le Pi, après confirmation (… confirm)
  /stop listener               passe en mode éco : 1 appel toutes les `slow_poll_hours` h
  /start listener              retour au long polling (réactif)
"""
import http.client
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from datetime import datetime
from pathlib import Path

import alerts
import arm
import smsfwd
import sound
import changes
import control
import diag
import exportdata
import hacontrol
import heating
import modemwatch
import outages
import routercount
import summary
import switchrestore
import vacuum
import zigbee
from common import (CFG, HERE, SERVICES, count, data_block, data_compact, heartbeat, id_list, load_state, log_net, log_pi,
                    pi_cum, reset_cycle, save_state)

TOKEN = CFG["telegram_token"]
CHAT_ID = str(CFG["telegram_chat_id"])
TG = CFG.get("listener", {})
HC = CFG.get("healthchecks", {})
POLL_TIMEOUT = TG.get("poll_timeout", 300)          # s, durée max d'un long poll
SLOW_POLL = TG.get("slow_poll_hours", 24) * 3600    # s, mode éco (/stop listener)
PING_EVERY = HC.get("ping_interval_hours", 4) * 3600
ALERT_AFTER = HC.get("period_hours", 4) + HC.get("grace_hours", 1)
SHUTDOWN_SIGNAL = CFG.get("shutdown", {}).get("healthchecks", "fail")  # "fail" | "log" | "none"
SHUTDOWN_DRY_RUN = CFG.get("shutdown", {}).get("dry_run", False)  # True : tout sauf l'extinction
CONFIRM_WINDOW = 60   # s pour confirmer /shutdown
SHUTDOWN_DELAY = 5    # s entre l'acquittement et l'extinction
PING_RETRY = 300  # s avant de retenter un ping Healthchecks qui a échoué (réseau coupé un instant)
PENDING = {"t": None}  # demande d'extinction en attente (en mémoire : perdue au reboot, voulu)
ME = Path(__file__)


class Telegram:
    """Connexion HTTPS persistante : le handshake TLS n'est payé qu'à la (re)connexion."""

    def __init__(self):
        self.conn = None

    def call(self, method, _body=None, _ctype=None, **params):
        body = _body if _body is not None else urllib.parse.urlencode(params).encode()
        path = f"/bot{TOKEN}/{method}"
        hdrs = {"Content-Type": _ctype or "application/x-www-form-urlencoded",
                "Content-Length": str(len(body))}
        for attempt in (1, 2):
            new = self.conn is None
            try:
                if new:
                    self.conn = http.client.HTTPSConnection("api.telegram.org", timeout=POLL_TIMEOUT + 30)
                self.conn.request("POST", path, body, hdrs)
                r = self.conn.getresponse()
                raw = r.read()
                count(sent=len(path) + len(body) + 120, recv=len(raw) + len(str(r.headers)), new_connection=new)
                return json.loads(raw)
            except (http.client.HTTPException, OSError) as e:
                self.close()
                if attempt == 2:
                    raise
                print(f"telegram : reconnexion ({e})", file=sys.stderr)

    def send_document(self, data, filename, caption="", chat_id=None, mime="text/plain"):
        """Fichier en pièce jointe (octets) ; la légende est tronquée à la limite de Telegram (1024)."""
        chat_id = str(chat_id if chat_id is not None else CHAT_ID)
        b = f"----{uuid.uuid4().hex}"
        part = lambda name, val, extra="": (f"--{b}\r\nContent-Disposition: form-data; name=\"{name}\"{extra}"
                                            f"\r\n\r\n").encode() + val + b"\r\n"
        body = (part("chat_id", chat_id.encode())
                + part("caption", caption[:1000].encode())
                + part("document", data, f'; filename="{filename}"\r\nContent-Type: {mime}')
                + f"--{b}--\r\n".encode())
        return self.call("sendDocument", _body=body, _ctype=f"multipart/form-data; boundary={b}")

    def reply(self, text, filename="housemonitor.txt", chat_id=None):
        """Message court, ou pièce jointe .txt au-delà de la limite Telegram (4096). Par défaut dans le chat du propriétaire."""
        chat_id = str(chat_id if chat_id is not None else CHAT_ID)
        if len(text) <= 4000:
            return self.call("sendMessage", chat_id=chat_id, text=text)
        return self.send_document(text.encode(), filename, text.splitlines()[0], chat_id)

    def close(self):
        if self.conn:
            self.conn.close()
            self.conn = None


COMMANDS = [
    ("status", "État des services + data 4G"),
    ("data", "Data 4G : script et Pi — /data reset : remise à zéro"),
    ("list", "Appareils HA regroupés — /list <mot> : détail, /list all : toutes les entités"),
    ("update", "Le résumé du matin, maintenant — /update all : tout, /update <mot> : ce qui contient le mot"),
    ("diag", "Diagnostic d'un appareil ou d'une intégration qui a disparu : /diag [mot], ex. /diag thermostat (administrateurs)"),
    ("changes", "Highlights du jour : arrêts, appareils muets, alimentation, batteries, et changements vs hier et l'habituel (hors pluie et vent)"),
    ("coupures", "Coupures de courant : arrêts du Pi et de HA, prises redémarrées, coupure générale ou prise seule — /coupures [heures] (administrateurs)"),
    ("restore", "Rallumer les prises qui étaient allumées avant une coupure : /restore [heures] · /restore list (administrateurs)"),
    ("on", "Allumer un interrupteur : /on <nom de l'appareil>"),
    ("off", "Éteindre un interrupteur : /off <nom de l'appareil>"),
    ("launch", "Aspirateur : lancer l'aspiration standard — /launch <nom>"),
    ("send", "Aspirateur : retour à la base — /send <nom> home"),
    ("pause", "Aspirateur : pause — /pause <nom>"),
    ("state", "État et attributs d'une entité : /state <mot> (comme Developer tools → States)"),
    ("git", "Mettre à jour le code du Pi : /git pull"),
    ("restart", "Redémarrer : /restart netatmo (recharger l'intégration) · homeassistant · pi · modem (pi et modem : confirmation) · listener : le bot"),
    ("alerts", "Alertes du jour : entités surveillées, état, armement, dernière erreur (administrateurs)"),
    ("rearm", "Alertes : la prochaine alerte de chaque détecteur sera envoyée (Telegram + SMS)"),
    ("zigbee", "Santé du réseau Zigbee : liens (LQI, RSSI), coupures, voisins — /zigbee [heures] (administrateurs)"),
    ("graph", "Graphique température / pression / humidité / vent : /graph [d|w|m|y|wtd|mtd|ytd] [temperature|pression|humidity|vent|data|mot libre : tension, dioxyde…]"),
    ("play", "Joue la sonnerie Nokia sur le haut-parleur du Pi : /play [1 à 5 fois]"),
    ("heating", "Chauffage Netatmo : /heating on (normal) · /heating away (absent, plus bas)"),
    ("away", "Absent : tout armer + chauffage en position absent"),
    ("home", "De retour : tout désarmer + chauffage en position normale (administrateurs)"),
    ("arm", "Armer : /arm all, /arm <groupe> ou /arm <appareil>"),
    ("disarm", "Désarmer : /disarm all, /disarm <groupe> ou /disarm <appareil> (alias /unarm)"),
    ("stale", "Entités sans nouvelle depuis N h (24 par défaut) : appareils à nettoyer"),
    ("export", "Relevés bruts d'un capteur en CSV : /export [heures] <mot> (ex. /export 24 dioxyde) (administrateurs)"),
    ("shutdown", "Éteindre le Pi (avec confirmation)"),
    ("stop", "stop listener|ping|monitor"),
    ("start", "start listener|ping|monitor"),
    ("id", "Identifiants du chat et de l'utilisateur (pour configurer un groupe)"),
    ("help", "Cette aide"),
]

# Droits : le chat privé du propriétaire (telegram_chat_id) a tous les droits. Dans un groupe de « telegram_groups »,
# « telegram_admins » ont tous les droits et « telegram_members » seulement ceux-ci ; les autres sont ignorés sans réponse.
GROUPS = set(id_list(CFG.get("telegram_groups")))
ADMINS = set(id_list(CFG.get("telegram_admins")))
if CHAT_ID.lstrip("-").isdigit() and int(CHAT_ID) > 0:
    ADMINS.add(int(CHAT_ID))  # un chat privé a pour identifiant celui de l'utilisateur : le propriétaire est administrateur partout
MEMBERS = set(id_list(CFG.get("telegram_members")))
MEMBER_COMMANDS = {"help", "status", "update", "list", "state", "stale", "data", "changes", "arm", "on", "off", "heating", "away", "graph", "play", "launch", "send", "pause", "id"}


def sender_role(chat_id, user_id):
    """"admin", "member" ou None (à ignorer)."""
    if str(chat_id) == CHAT_ID:
        return "admin"
    if chat_id in GROUPS:
        if user_id in ADMINS:
            return "admin"
        if user_id in MEMBERS:
            return "member"
    return None


def member_allows(cmd, args):
    """Un membre peut lire, armer, allumer/éteindre un interrupteur (/on, /off : control.exclude s'applique) et piloter l'aspirateur ;
    jamais désarmer, éteindre le Pi, remettre la data à zéro, ni /rearm, /git, /restart, /stop, /start."""
    if cmd.lstrip("/") not in MEMBER_COMMANDS:
        return False
    return not ((cmd == "/data" and args[:1] == ["reset"]) or (cmd == "/status" and args[:1] == ["zigbee"]))


def help_text(role):
    if role == "admin":
        return HELP
    return "🛠 Commandes autorisées ici\n" + "\n".join(f"/{c} — {d}" for c, d in COMMANDS if c in MEMBER_COMMANDS)


HELP = "🛠 Commandes\n" + "\n".join(f"/{c} — {d}" for c, d in COMMANDS) + (
    "\n\nlistener : écoute Telegram (stop = mode éco, 1 appel / jour)"
    "\nping : heartbeat Healthchecks (stop = alerte après la grâce)"
    "\nmonitor : résumé du matin (stop = le cron tourne mais n'envoie rien)")


def ping_stamp(result, now):
    """Valeur de `last_ping` après une tentative. Un échec réseau est retenté dans PING_RETRY s : avec une période de
    4 h et 1 h de grâce, attendre le ping suivant (4 h) transformerait une coupure d'une minute en fausse alerte."""
    return now - PING_EVERY + PING_RETRY if result is False else now


def send_chart(chat_id, png, caption):
    """Graphique envoyé APRÈS la réponse, au chat d'où la commande est partie seulement."""
    try:
        summary._send_photo_to(chat_id, png, caption)
    except Exception as e:
        print(f"graphique non envoyé à {chat_id} : {type(e).__name__}: {e}", file=sys.stderr, flush=True)


def code_signature():
    """Dates de modification de tous les .py : le listener importe arm, summary, vacuum… et doit redémarrer si l'un change."""
    return tuple(sorted((p.name, p.stat().st_mtime) for p in HERE.glob("*.py")))


def syntax_error():
    """None si tout le code se compile, sinon le message d'erreur (pour ne pas redémarrer sur un code cassé)."""
    files = [str(p) for p in sorted(HERE.glob("*.py"))]
    r = subprocess.run([sys.executable, "-m", "py_compile", *files], capture_output=True, text=True, timeout=60)
    return None if r.returncode == 0 else (r.stderr or r.stdout).strip()[-600:]


def git_pull():
    """/git pull : git pull --ff-only sur la branche courante, comme run.sh. Retourne le texte de réponse."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}

    def git(*args, timeout=90):
        return subprocess.run(["git", *args], cwd=HERE, capture_output=True, text=True, timeout=timeout, env=env)

    branch = git("rev-parse", "--abbrev-ref", "HEAD", timeout=15).stdout.strip()
    if not branch or branch == "HEAD":
        return "❌ Dépôt en HEAD détaché : pas de git pull automatique."
    old = git("rev-parse", "--short", "HEAD", timeout=15).stdout.strip()
    r = git("pull", "-q", "--ff-only", "origin", branch)
    if r.returncode != 0:
        return f"❌ git pull a échoué ({branch}) :\n{(r.stderr or r.stdout).strip()[-500:]}"
    new = git("rev-parse", "--short", "HEAD", timeout=15).stdout.strip()
    if old == new:
        return f"✅ Déjà à jour ({new}, {branch})."
    log = git("log", "--oneline", "-8", f"{old}..{new}", timeout=15).stdout.strip()
    changed = git("diff", "--name-only", old, new, timeout=15).stdout.split()
    text = f"✅ Mis à jour {old} → {new} ({branch})\n{log}"
    if any(f.endswith(".py") for f in changed):
        text += "\n🔄 Le listener redémarre dans quelques secondes pour charger le nouveau code."
    return text


def can_poweroff():
    """Le droit d'éteindre est-il en place (règle sudoers de setup-power.sh) ?"""
    if os.geteuid() == 0:
        return True
    try:
        return subprocess.run(["sudo", "-n", "-l", "systemctl", "poweroff"], capture_output=True,
                              timeout=10).returncode == 0
    except Exception:
        return False


def shutdown_signal_text(st):
    if SHUTDOWN_SIGNAL == "none" or not st["ping"]:
        return "aucun" + (" (ping désactivé)" if not st["ping"] else "")
    return {"fail": "/fail (alerte DOWN immédiate, puis UP au redémarrage)",
            "log": "/log (note dans le journal, sans alerte)"}.get(SHUTDOWN_SIGNAL, "aucun")


MODEM_PENDING = {"t": None}  # demande de redémarrage du modem en attente (en mémoire, comme pour /shutdown)
PI_PENDING = {"t": None}  # idem pour /restart pi
REBOOT_MARK = HERE / "reboot_requested.json"  # écrit juste avant un /restart pi : le listener annonce son retour au démarrage
RESTART_USAGE = ("Usage : /restart listener (le bot, relit config.json) · /restart netatmo (recharge l'intégration) · /restart homeassistant · /restart pi · /restart modem\n"
                 "Le Pi et le modem demandent une confirmation.")


def can_reboot():
    """Le droit de redémarrer est-il en place (règle sudoers de setup-power.sh, à relancer après sa mise à jour) ?"""
    if os.geteuid() == 0:
        return True
    try:
        return subprocess.run(["sudo", "-n", "-l", "systemctl", "reboot"], capture_output=True, timeout=10).returncode == 0
    except Exception:
        return False


def ack_updates(tg, offset):
    try:  # acquitter la commande : sinon elle serait relivrée au prochain démarrage
        tg.call("getUpdates", offset=offset, timeout=0)
    except Exception as e:
        print(f"acquittement Telegram KO : {e}", file=sys.stderr)


def netatmo_reload(tg, offset, chat_id):
    """Exécuté APRÈS l'envoi de la réponse : recharge l'intégration Netatmo de HA (jusqu'à une minute ou deux)."""
    try:
        ok, text = hacontrol.reload_integration("netatmo")
    except Exception as e:
        ok, text = False, f"❌ Rechargement impossible : {type(e).__name__}: {e}"
    print(f"rechargement de Netatmo demandé : {ok}", flush=True)
    tg.reply(text, chat_id=chat_id)


def ha_restart(tg, offset, chat_id):
    """Exécuté APRÈS l'envoi de la réponse : redémarre HA, puis attend son retour dans un thread (le bot reste réactif)."""
    ack_updates(tg, offset)

    def job():
        try:
            ok, text = hacontrol.restart_ha()
        except Exception as e:
            ok, text = False, f"❌ Redémarrage de HA impossible : {type(e).__name__}: {e}"
        print(f"redémarrage de HA demandé : {ok}", flush=True)
        try:
            summary._send_to(chat_id if chat_id is not None else CHAT_ID, text)
        except Exception as e:
            print(f"message de retour de HA non envoyé : {e}", file=sys.stderr, flush=True)
    threading.Thread(target=job, daemon=True).start()


def reboot_pi(tg, offset, chat_id):
    """Exécuté APRÈS l'envoi de l'acquittement : enregistre la data, note la demande (annonce du retour au démarrage), redémarre le Pi."""
    ack_updates(tg, offset)
    try:
        log_net("listener")
        pi_cum()
    except Exception as e:
        print(f"enregistrement data KO : {e}", file=sys.stderr)
    try:
        REBOOT_MARK.write_text(json.dumps({"chat": str(chat_id if chat_id is not None else CHAT_ID), "t": time.time()}))
    except OSError as e:
        print(f"reboot_requested.json non écrit : {e}", file=sys.stderr)
    print(f"redémarrage du Pi : data enregistrée, attente {SHUTDOWN_DELAY} s, dry_run={SHUTDOWN_DRY_RUN}", flush=True)
    time.sleep(SHUTDOWN_DELAY)
    if SHUTDOWN_DRY_RUN:
        REBOOT_MARK.unlink(missing_ok=True)
        tg.reply("🧪 Simulation (shutdown.dry_run) : le Pi n'a PAS redémarré.", chat_id=chat_id)
        return
    cmd = ["systemctl", "reboot"] if os.geteuid() == 0 else ["sudo", "-n", "systemctl", "reboot"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:  # le Pi tourne toujours : on retire la note pour ne pas annoncer un retour qui n'a pas eu lieu
        REBOOT_MARK.unlink(missing_ok=True)
        print(f"redémarrage du Pi : échec (code {r.returncode}) : {(r.stderr or r.stdout).strip()[:200]}", flush=True)
        tg.reply(f"❌ Redémarrage impossible : {(r.stderr or r.stdout).strip()[:300]}", chat_id=chat_id)


def announce_reboot():
    """Au démarrage du listener : si un /restart pi vient d'avoir lieu, prévenir que le Pi est revenu (le réseau peut mettre un moment à revenir)."""
    try:
        mark = json.loads(REBOOT_MARK.read_text())
    except (OSError, ValueError):
        return
    REBOOT_MARK.unlink(missing_ok=True)
    chat = str(mark.get("chat") or CHAT_ID)

    def job():
        for _ in range(20):
            try:
                summary._send_to(chat, "✅ Le Pi a redémarré (demandé par /restart pi). Home Assistant, Netatmo et les capteurs Zigbee mettent encore 1 à 3 minutes à revenir.")
                return
            except Exception:
                time.sleep(15)
    threading.Thread(target=job, daemon=True).start()


def modem_restart(tg, offset, chat_id):
    """Exécuté APRÈS l'envoi de la réponse : acquitte la commande, redémarre le modem, signale un échec."""
    try:
        tg.call("getUpdates", offset=offset, timeout=0)
    except Exception as e:
        print(f"acquittement Telegram KO : {e}", file=sys.stderr)
    ok, detail = modemwatch.restart_now(chat_id)
    print(f"redémarrage du modem demandé : {ok} ({detail})", flush=True)
    if not ok:
        tg.reply(f"❌ Redémarrage du modem impossible : {detail}", chat_id=chat_id)


def restart(tg, offset):
    """Exécuté APRÈS l'envoi de la réponse : relit config.json et le code en se relançant, sans dépendre de systemd."""
    print("redémarrage demandé par /restart", flush=True)
    try:  # acquitter la commande : sinon le nouveau processus la recevrait de nouveau
        tg.call("getUpdates", offset=offset, timeout=0)
    except Exception as e:
        print(f"acquittement Telegram KO : {e}", file=sys.stderr)
    try:
        log_net("listener")
        pi_cum()
    except Exception as e:
        print(f"enregistrement data KO : {e}", file=sys.stderr)
    os.execv(sys.executable, [sys.executable, str(ME)])


def power_off(tg, offset):
    """Exécuté APRÈS l'envoi de l'acquittement."""
    st = load_state()
    print(f"arrêt : acquittement, signal Healthchecks ({SHUTDOWN_SIGNAL}), dry_run={SHUTDOWN_DRY_RUN}", flush=True)
    # 1. Acquitter la commande chez Telegram : sans cela elle serait relivrée au prochain démarrage.
    try:
        tg.call("getUpdates", offset=offset, timeout=0)
    except Exception as e:
        print(f"acquittement Telegram KO : {e}", file=sys.stderr)
    # 2. Signal à Healthchecks
    signalled = False
    if SHUTDOWN_SIGNAL == "fail":
        signalled = heartbeat(ok=False, body="arrêt volontaire demandé par /shutdown")
    elif SHUTDOWN_SIGNAL == "log":
        heartbeat(endpoint="/log", body="arrêt volontaire demandé par /shutdown")
    # 3. Enregistrer la data en cours (les compteurs repartent à 0 au prochain démarrage)
    try:
        log_net("listener")
        pi_cum()
    except Exception as e:
        print(f"enregistrement data KO : {e}", file=sys.stderr)
    print(f"arrêt : signal envoyé={signalled}, data enregistrée, attente {SHUTDOWN_DELAY} s", flush=True)
    time.sleep(SHUTDOWN_DELAY)
    if SHUTDOWN_DRY_RUN:  # tout a été exécuté sauf l'extinction : on remet le check au vert
        if signalled:
            heartbeat()
        tg.reply("🧪 Simulation (shutdown.dry_run) : le Pi n'a PAS été éteint. Acquittement, signal Healthchecks "
                 "et enregistrement de la data ont bien été exécutés.")
        return
    cmd = ["systemctl", "poweroff"] if os.geteuid() == 0 else ["sudo", "-n", "systemctl", "poweroff"]
    print(f"arrêt : exécution de {' '.join(cmd)}", flush=True)
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print(f"arrêt : échec (code {r.returncode}) : {(r.stderr or r.stdout).strip()[:200]}", flush=True)  # le Pi tourne toujours : on annule l'échec signalé
        if signalled:
            heartbeat()
        tg.reply(f"❌ Extinction impossible : {(r.stderr or r.stdout).strip()[:300]}")


def status_text(st):
    icon = lambda b: "🟢" if b else "🔴"
    mode = "long polling" if st["listener"] else f"éco (1 appel / {SLOW_POLL // 3600} h)"
    return (f"{icon(st['listener'])} listener : {mode}\n"
            f"{icon(st['ping'])} ping Healthchecks : {'actif' if st['ping'] else 'arrêté'}"
            f" (toutes les {PING_EVERY // 3600} h, alerte après {ALERT_AFTER} h sans ping)\n"
            f"{icon(st['monitor'])} monitor (résumé du matin) : {'actif' if st['monitor'] else 'arrêté'}\n"
            f"{data_compact()}")


def handle(text, st, role="admin", chat_id=None):
    parts = text.lower().split()
    cmd = parts[0].split("@")[0] if parts else ""
    args = parts[1:]
    if cmd == "/restart" and args[:1] == ["modem"]:
        if args[1:2] != ["confirm"]:
            MODEM_PENDING["t"] = time.monotonic()
            return ("⚠️ Redémarrer le modem 4G ?\n• Internet sera coupé 1 à 3 minutes (Telegram aussi) ; vous aurez un message au retour\n"
                    "• simple redémarrage, aucune remise aux réglages d'usine\n\n"
                    f"Confirmez dans les {CONFIRM_WINDOW} s : /restart modem confirm")
        t = MODEM_PENDING["t"]
        MODEM_PENDING["t"] = None
        if t is None or time.monotonic() - t > CONFIRM_WINDOW:
            return "Aucune demande de redémarrage du modem en attente (ou expirée). Refaites /restart modem."
        return "📶 Redémarrage du modem demandé, patientez…", lambda tg, offset: modem_restart(tg, offset, chat_id)
    if cmd == "/restart":
        name, confirmed = "".join(a for a in args if a != "confirm"), "confirm" in args  # « home assistant » = « homeassistant »
        if name == "netatmo":
            return "🔄 Je recharge l'intégration Netatmo dans HA…", lambda tg, offset: netatmo_reload(tg, offset, chat_id)
        if name in ("homeassistant", "ha", "hass"):  # sans confirmation : HA revient seul, le bot reste en marche et prévient au retour
            return "🔄 Redémarrage de Home Assistant demandé (1 à 3 minutes), un message arrive à son retour…", lambda tg, offset: ha_restart(tg, offset, chat_id)
        if name in ("pi", "raspberry", "raspberrypi", "reboot"):
            if not confirmed:
                if not can_reboot():
                    return ("❌ Redémarrage du Pi non autorisé : lancez d'abord sudo ./setup-power.sh sur le Pi "
                            "(le script a été mis à jour : même s'il a déjà servi pour /shutdown, il faut le relancer une fois).")
                PI_PENDING["t"] = time.monotonic()
                return (f"⚠️ Redémarrer le Pi ?{' (SIMULATION : dry_run actif, il ne redémarrera pas)' if SHUTDOWN_DRY_RUN else ''}\n"
                        "• coupure de 1 à 3 minutes : bot, Home Assistant, caméras, capteurs\n"
                        "• il revient seul ; un message arrive à son retour\n"
                        "• aucune alerte Healthchecks : il revient avant la fin du délai de grâce\n\n"
                        f"Confirmez dans les {CONFIRM_WINDOW} s : /restart pi confirm")
            t = PI_PENDING["t"]
            PI_PENDING["t"] = None
            if t is None or time.monotonic() - t > CONFIRM_WINDOW:
                return "Aucune demande de redémarrage du Pi en attente (ou expirée). Refaites /restart pi."
            return (f"{'🧪 Simulation' if SHUTDOWN_DRY_RUN else '🔄 Redémarrage'} du Pi dans {SHUTDOWN_DELAY} s. Un message arrive à son retour.",
                    lambda tg, offset: reboot_pi(tg, offset, chat_id))
        if name != "listener":  # « /restart » seul ne fait plus rien : il faut dire quoi redémarrer
            return (f"❓ « /restart {' '.join(args)} » n'existe pas.\n\n" if args else "") + RESTART_USAGE
        problem = syntax_error()
        if problem:
            return f"❌ Redémarrage annulé : le code ne se compile pas.\n{problem}"
        return "🔄 Le listener redémarre (config.json et code relus). Il répond de nouveau dans quelques secondes.", restart
    if cmd == "/stop" and args[:1] == ["pi"]:
        cmd, args = "/shutdown", args[1:]
    if cmd == "/shutdown":
        if args[:1] != ["confirm"]:
            if not can_poweroff():
                print("/shutdown refusé : droit sudo absent (setup-power.sh)", flush=True)
                return "❌ Extinction non autorisée : lancez d'abord sudo ./setup-power.sh sur le Pi."
            PENDING["t"] = time.monotonic()
            return (f"⚠️ Éteindre le Pi ?{' (SIMULATION : dry_run actif, il ne sera pas éteint)' if SHUTDOWN_DRY_RUN else ''}\n• signal Healthchecks : {shutdown_signal_text(st)}\n"
                    "• il ne redémarrera pas seul : il faudra remettre le courant (ou le débrancher/rebrancher)\n\n"
                    f"Confirmez dans les {CONFIRM_WINDOW} s : /shutdown confirm")
        t = PENDING["t"]
        PENDING["t"] = None
        if t is None or time.monotonic() - t > CONFIRM_WINDOW:
            return "Aucune demande d'extinction en attente (ou expirée). Refaites /shutdown."
        return (f"{'🧪 Simulation' if SHUTDOWN_DRY_RUN else '⏻ Extinction'} dans {SHUTDOWN_DELAY} s.\nSignal Healthchecks : {shutdown_signal_text(st)}.\n"
                "Le Pi redémarrera quand le courant sera remis.", power_off)
    if cmd in ("/stop", "/start") and len(parts) > 1 and parts[1] in SERVICES:
        st[parts[1]] = cmd == "/start"
        save_state(st)
        note = ""
        if parts[1] == "ping" and not st["ping"]:
            note = "\n⚠️ Healthchecks va alerter après la période de grâce."
        return f"✅ {parts[1]} → {'start' if st[parts[1]] else 'stop'}{note}\n\n" + status_text(st)
    if cmd == "/zigbee" or (cmd == "/status" and args[:1] == ["zigbee"]):
        rest = args[1:] if cmd == "/status" else args
        try:
            hours = float(next((x for x in rest if x.replace(".", "", 1).isdigit()), 24))
            return zigbee.report(hours, debug="debug" in rest)
        except Exception as e:
            return f"❌ /zigbee impossible : {type(e).__name__}: {e}\n(ZHA est-il bien l'intégration Zigbee de HA ?)"
    if cmd == "/status":
        return status_text(st)
    if cmd == "/help":
        return help_text(role)
    if cmd == "/data":
        if parts[1:2] == ["reset"]:
            before = data_compact()
            log_net("listener")  # les octets en cours restent dans l'ancien cycle
            reset_cycle()
            return f"✅ Compteur remis à zéro\nAvant : {before}\n\n{data_block()}"
        return "\n".join(x for x in (data_block(), "", routercount.text() or summary.router_volume_text()) if x is not None).rstrip()
    try:
        if cmd in ("/on", "/off"):
            return control.act(cmd == "/on", " ".join(parts[1:]) or None)
        if cmd == "/state":
            return summary.state_text(" ".join(parts[1:])) if parts[1:] else "Usage : /state <mot> (ex. /state living room camera)"
        if cmd == "/git":
            if [a.lower() for a in parts[1:]] != ["pull"]:
                return "Seul « /git pull » est permis : mise à jour du code sur le Pi."
            return git_pull()
        if cmd == "/alerts":
            return alerts.status_text()
        if cmd == "/rearm":
            return alerts.rearm()
        if cmd == "/graph":
            if not args or args[0] in ("help", "aide", "?"):  # sans argument : la syntaxe ; « /graph d » donne le graphique par défaut (24 h)
                return summary.GRAPH_USAGE

            def graph_after(tg, offset, args=list(args), target=chat_id if chat_id is not None else CHAT_ID):
                res = summary.graph_report(args)
                if isinstance(res, str):
                    tg.reply(res, chat_id=target)
                else:
                    send_chart(target, *res)
            return "📈 Je prépare le graphique…", graph_after
        if cmd == "/play":  # sonnerie Nokia sur le haut-parleur du Pi ; un nombre (1 à 5) répète la mélodie
            times = int(args[0]) if args and args[0].isdigit() else 1
            ok, detail = sound.play(times)
            return ("🔔 " if ok else "❌ ") + detail
        if cmd == "/heating":
            return heating.act(args[0] if args else None, chat_id)
        if cmd == "/away":  # absent : tout armer, chauffage en position « absent »
            return arm.act(True, "all", chat_id) + "\n\n" + heating.act("away", chat_id)
        if cmd == "/home":  # de retour : tout désarmer, chauffage en position normale
            return arm.act(False, "all", chat_id) + "\n\n" + heating.act("on", chat_id)
        if cmd in vacuum.ACTIONS:
            return vacuum.act(cmd, " ".join(parts[1:]) or None, chat_id)
        if cmd in ("/arm", "/disarm", "/unarm"):  # /unarm : alias de /disarm
            return arm.act(cmd == "/arm", " ".join(parts[1:]) or None, chat_id)
        if cmd == "/export":
            hours, words = exportdata.parse_args(args)
            if not words:
                return ("Usage : /export [heures] <mot> [mot …]\nEx. /export dioxyde · /export 48 living room carbon · /export 2j wind\n"
                        "Les capteurs dont le nom, l'entity_id ou l'appareil contient tous les mots ; durée : 24 par défaut, « 48 » ou « 2j ».")

            def export_after(tg, offset, hours=hours, words=words, target=chat_id if chat_id is not None else CHAT_ID):
                try:
                    csv, report = exportdata.build(hours, words, match_all=True, limit=exportdata.MAX_ENTITIES)
                    if csv is None:
                        tg.reply("\n".join(report), chat_id=target)
                        return
                    tg.send_document(csv.encode("utf-8"), exportdata.filename(hours, words), report[0], target, "text/csv")
                    tg.reply("\n".join(report[1:]) or report[0], chat_id=target)
                except Exception as e:
                    print(f"/export KO : {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                    tg.reply(f"❌ Export impossible : {type(e).__name__}: {e}", chat_id=target)
            return "📄 Je prépare l'export…", export_after
        if cmd == "/diag":
            return diag.report(" ".join(args) or "netatmo")  # « netatmo », ou « netatmo thermostat » pour viser un appareil
        if cmd == "/changes":  # le bloc « Highlights » du résumé, sans plafond de lignes (construit comme /update, sans le graphique)
            summary.build_report(False, detail=True)
            return summary.LAST_HEAD or "Le bloc « Highlights » est désactivé (changes.enabled)."
        if cmd == "/coupures":
            nums = [a for a in args if a.replace(".", "", 1).isdigit()]
            return outages.report(min(float(nums[0]), 240.0) if nums else 48.0, debug="debug" in args)
        if cmd == "/restore":
            listing = args[:1] == ["list"]
            nums = [a for a in args if a.replace(".", "", 1).isdigit()]
            return switchrestore.report(float(nums[0]) if nums else 24.0, act=not listing)
        if cmd == "/stale":
            try:
                hours = float(parts[1]) if parts[1:2] else 24.0
            except ValueError:
                return "Usage : /stale [heures]   (24 par défaut)"
            return summary.stale_text(hours)
        if cmd == "/list":
            if parts[1:2] == ["all"]:
                return summary.list_flat_text()
            return summary.list_text(" ".join(parts[1:]) or None)
        if cmd == "/update":
            if parts[1:2] == ["all"]:
                title, dlines = summary.data_section_lines()
                return summary.all_states_text() + f"\n\n{title}\n" + "\n".join(dlines) + "\n\n📊 Détail data\n" + summary.data_details_text()
            if parts[1:]:
                return summary.all_states_text(" ".join(parts[1:]))
            text, png, caption = summary.build_report()
            if not png:
                return text
            return text, lambda tg, offset: send_chart(chat_id if chat_id is not None else CHAT_ID, png, caption)
    except Exception as e:
        return f"❌ Home Assistant : {e}"
    return f"❓ Commande inconnue : {text.split()[0] if parts else ''}\n\n" + HELP


def handle_message(msg, bot_username=None):
    """Un message Telegram -> (texte, suite, chat_id de la réponse), ou None s'il faut l'ignorer."""
    text = msg.get("text")
    words = text.split() if text else []
    if not words:
        return None
    chat_id = msg.get("chat", {}).get("id")
    user_id = msg.get("from", {}).get("id")
    first = words[0]
    if "@" in first and bot_username and first.split("@", 1)[1].lower() != bot_username:
        return None  # commande adressée à un autre bot du groupe
    cmd = first.split("@")[0].lower()
    if not cmd.startswith("/") and str(chat_id) != CHAT_ID:
        return None  # une conversation de groupe qui n'est pas une commande ne nous concerne pas
    role = sender_role(chat_id, user_id)
    if cmd == "/id":  # utile avant de configurer un groupe : il n'est pas encore autorisé
        print(f"/id demandé : chat {chat_id}, utilisateur {user_id}", flush=True)
        return (f"chat_id = {chat_id}\nuser_id = {user_id}\nrôle ici : {role or 'non autorisé'}", None, chat_id)
    if role is None:
        print(f"message ignoré (non autorisé) : chat {chat_id}, utilisateur {user_id}, commande {cmd}", flush=True)
        return None  # on n'obéit qu'au propriétaire et aux groupes configurés, sans répondre aux autres
    if role == "member" and not member_allows(cmd, [w.lower() for w in words[1:]]):
        print(f"commande refusée ({cmd}) : membre {user_id}", flush=True)
        return ("⛔ Cette commande est réservée aux administrateurs.", None, chat_id)
    print(f"commande reçue ({role}, chat {chat_id}, utilisateur {user_id}) : {text[:40]}", flush=True)
    out = handle(text, load_state(), role, chat_id)
    reply, after = out if isinstance(out, tuple) else (out, None)
    return reply, after, chat_id


def loop():
    tg = Telegram()
    try:
        bot_username = (tg.call("getMe").get("result", {}).get("username") or "").lower() or None
    except Exception as e:
        bot_username = None
        print(f"getMe KO : {e}", file=sys.stderr)
    offset = 0
    last_ping = last_poll = last_sample = 0.0
    last_log_day = datetime.now().day
    signature = code_signature()
    warned = None
    print("listener démarré", flush=True)
    print(f"Telegram : chat privé {CHAT_ID} · groupes autorisés {sorted(GROUPS)} · administrateurs {sorted(ADMINS)} · membres {sorted(MEMBERS)}",
          flush=True)
    announce_reboot()  # « Le Pi a redémarré » après un /restart pi
    arm.start_timers()  # retour automatique des /arm et /disarm temporaires
    outages.start()  # signe de vie : note les arrêts du Pi (coupure de courant, plantage, redémarrage)
    switchrestore.start()  # thread : prises revenues éteintes après une coupure -> remises en marche
    modemwatch.start()  # thread : coupure d'Internet -> redémarrage automatique du modem (plafonné)
    routercount.start()  # thread : compteur de trafic du routeur 4G, un relevé toutes les 30 min
    smsfwd.start()  # thread : SMS reçus par le routeur -> Telegram, indépendant de la page smsweb
    alerts.start()  # thread : première alerte du jour de chaque détecteur (si « alerts » est configuré)
    try:  # menu "/" de Telegram ; ~0,6 Ko, une fois au démarrage
        tg.call("setMyCommands", commands=json.dumps([{"command": c, "description": d} for c, d in COMMANDS]))
        for gid in GROUPS:  # dans un groupe, le menu ne propose que ce que les membres peuvent faire
            tg.call("setMyCommands", scope=json.dumps({"type": "chat", "chat_id": gid}),
                    commands=json.dumps([{"command": c, "description": d} for c, d in COMMANDS if c in MEMBER_COMMANDS]))
    except Exception as e:
        print(f"setMyCommands KO : {e}", file=sys.stderr)
    while True:
        st = load_state()
        now = time.time()

        if now - last_ping >= PING_EVERY:
            last_ping = ping_stamp(heartbeat(), now)  # ne fait rien si /stop ping

        if now - last_sample >= 3600:  # compteur du Pi : une lecture par heure (il repart à 0 au reboot), gardée pour le volume d'hier
            log_pi(pi_cum())
            last_sample = now

        if datetime.now().day != last_log_day:  # une ligne de data par jour
            log_net("listener")
            last_log_day = datetime.now().day

        if code_signature() != signature:  # mis à jour par le git pull du matin ou par /git pull
            problem = syntax_error()
            if problem:  # un code cassé ne doit pas remplacer le listener qui tourne : on garde l'ancien et on prévient
                if problem != warned:
                    warned = problem
                    print(f"code mis à jour mais invalide, pas de redémarrage : {problem}", file=sys.stderr, flush=True)
                    try:
                        tg.reply(f"⚠️ Code mis à jour mais invalide : le listener garde l'ancienne version.\n{problem}")
                    except Exception:
                        pass
            else:
                print("code mis à jour, redémarrage", flush=True)
                try:  # acquitter les commandes déjà traitées (/git pull…) : sinon le nouveau processus les recevrait de nouveau
                    tg.call("getUpdates", offset=offset, timeout=0)
                except Exception:
                    pass
                log_net("listener")
                pi_cum()
                os.execv(sys.executable, [sys.executable, str(ME)])

        if not st["listener"] and now - last_poll < SLOW_POLL:
            # mode éco : on dort jusqu'au prochain ping ou au prochain poll, sans toucher au réseau
            tg.close()
            time.sleep(max(60, min(last_ping + PING_EVERY, last_poll + SLOW_POLL) - now))
            continue

        try:
            res = tg.call("getUpdates", offset=offset, timeout=POLL_TIMEOUT if st["listener"] else 0,
                          allowed_updates='["message"]')
            last_poll = time.time()
        except Exception as e:
            print(f"getUpdates KO : {e}", file=sys.stderr)
            time.sleep(60)
            continue

        for upd in res.get("result", []):
            offset = upd["update_id"] + 1
            result = handle_message(upd.get("message", {}), bot_username)
            if result is None:
                continue
            text, after, chat_id = result
            sent = tg.reply(text, chat_id=chat_id)
            if not sent.get("ok"):  # ex. le bot n'a pas le droit d'écrire dans ce groupe
                print(f"réponse non envoyée à {chat_id} : {sent.get('description')}", file=sys.stderr, flush=True)
            if after:
                after(tg, offset)


def main():
    # systemd envoie SIGTERM à l'arrêt et au reboot : on enregistre alors la data en cours avant de partir
    asked = {"stop": False}  # un plantage du listener ne doit pas passer pour un arrêt propre

    def on_sigterm(*_):
        asked["stop"] = True
        sys.exit(0)
    signal.signal(signal.SIGTERM, on_sigterm)
    try:
        loop()
    finally:
        try:
            if asked["stop"]:
                outages.mark_clean()  # arrêt demandé au système : le prochain démarrage saura qu'il était propre
            log_net("listener")
            pi_cum()
        except Exception as e:
            print(f"enregistrement final KO : {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
