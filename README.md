# HouseMonitor

Envoie chaque matin sur Telegram un résumé des dernières 24 h de **toutes** les entités Home Assistant.
Python 3 seulement, aucune dépendance. Prévu pour tourner sur le même Raspberry Pi que Home Assistant
(adresse `http://127.0.0.1:8123`).

> Fonctionne avec Home Assistant **Container / Supervised / Core** sur Raspberry Pi OS.
> Sur Home Assistant **OS**, il n'y a pas de cron système : il faut passer par un add-on ou une automatisation.

Le script découvre les entités tout seul et les résume selon leur type :

| Type HA                              | Résumé                                              |
|--------------------------------------|-----------------------------------------------------|
| `sensor` numérique (température, …)  | `Salon : 11°C à 07h00 → 16°C à 17h00, actuel 15°C`  |
| `binary_sensor` (Arlo, mouvement, …) | `Arlo terrasse : 3 alertes (02h10, 06h45, 23h30)`   |
| `switch` / `light` / `input_boolean` | `Arrosage : 1 cycle (06h00), éteint`                |

Les entités sans activité (0 alerte, 0 cycle) ne sont pas listées pour garder le message court.

## Installation
1. Home Assistant : Profil → Sécurité → *Jetons d'accès longue durée* → créer un jeton.
2. Telegram : créer un bot avec @BotFather (token), envoyer un message au bot, puis ouvrir
   `https://api.telegram.org/bot<TOKEN>/getUpdates` pour lire `chat.id`.
3. `cp config.example.json config.json` et remplir les jetons.
   - `healthchecks` : URL de ping + cadence (voir plus bas).
   - `listener` : réglages du listener Telegram (voir plus bas).
   - `domains` : types d'entités inclus.
   - `exclude` : préfixes d'`entity_id` à ignorer (ex. `sensor.sun_`).
4. Tester : `python3 summary.py --dry` (affiche sans envoyer), puis `./run.sh`.
5. Cron (`crontab -e`) pour 7h30 : `30 7 * * * /home/pi/HouseMonitor/run.sh`
   Vérifier qu'il n'y a qu'**une** ligne : `crontab -l`. Si elle est en double :
   `crontab -l | awk '!seen[$0]++' | crontab -` (`run.sh` ignore de toute façon un second run simultané).
6. Listener : voir *Commandes Telegram* ci-dessous (service systemd, pas un cron).

`run.sh` fait d'abord un `git pull` (mise à jour automatique du script, 1×/jour), puis lance `summary.py`.

Le regroupement par appareil passe par le moteur de templates de Home Assistant (une requête locale vers
`/api/template`), car l'API REST ne décrit que les entités. Si cette requête échoue, `/list` retombe sur la liste à plat
et le précise ; le détail est dans `run.log`. Les entités sans appareil (helpers, automations, soleil) sont
regroupées à part, par domaine.

Après toute modification de `config.json`, vérifiez-le avant de relancer quoi que ce soit :
```bash
cd ~/HouseMonitor && python3 -c "import common; print('config OK')"
```
Un `config.json` invalide fait échouer le résumé **et** met le listener en boucle de redémarrage (systemd le relance toutes
les 30 s) : le bot ne répond plus et plus aucun ping n'est envoyé.

## Qui tourne comment
| Service | Mécanisme | Lancement |
|---|---|---|
| résumé du matin (`summary.py`) | cron, 1×/jour | `30 7 * * * /home/pi/HouseMonitor/run.sh` |
| listener (`listener.py`) | service systemd permanent | `sudo systemctl enable --now housemonitor-listener` |
| ping Healthchecks | dans la boucle du listener (4 h) + fin du résumé | rien à lancer |

## Commandes Telegram (listener)
`listener.py` tourne en permanence (service systemd) et écoute vos commandes sur le même bot :

| Commande | Effet |
|---|---|
| `/help` | Liste des commandes (aussi dans le menu « / » de Telegram) |
| `/status` | État des 3 services + data 4G |
| `/data` | Data 4G depuis le dernier reset : part du script et total du Pi (voir *Compteur de data du Pi*) |
| `/data reset` | Remet le compteur à 0 ; remise à zéro automatique le même jour du mois suivant |
| `/list` | Les **appareils** Home Assistant, avec le nombre et le type de leurs entités (un appareil expose souvent plusieurs capteurs : batterie, signal…) |
| `/list <mot>` | Le détail des appareils dont le nom, le fabricant, le modèle, la pièce ou une entité contient `<mot>` (ex. `/list roomba`, `/list salon`) |
| `/list all` | Toutes les entités à plat, par domaine, avec leur `entity_id` |
| `/update` | Le résumé du matin, tout de suite |
| `/update all` | État actuel de **toutes** les entités, **regroupées par appareil** (les capteurs d'une prise sous son interrupteur), avec l'heure du dernier changement |
| `/on <nom>` · `/off <nom>` | Allume / éteint l'interrupteur d'un appareil (voir *Piloter un interrupteur*) |
| `/export [heures] <mot>` | Relevés bruts des capteurs qui contiennent le mot, en pièce jointe CSV (voir *Exporter l'historique brut*) |
| `/stale [heures]` | Entités **sans nouvelle depuis N h** (24 par défaut), avec leur âge : le moyen de repérer les appareils d'une ancienne installation |

`/list` et `/update all` n'affichent ni les entités **désactivées** dans Home Assistant (entité ou intégration : elles
n'existent pas dans son API), ni les entités « fantômes » (`restored`, intégration non chargée), ni, par défaut,
les entités actuellement **indisponibles**. Un pied de page indique combien sont masquées. Pour tout voir :
`"hide_unavailable": false` dans `config.json` (les fantômes restent masqués). Le résumé du matin n'est pas filtré
sur l'état actuel : un capteur tombé en panne en cours de journée y figure encore avec ses mesures.
| `/stop ping` / `/start ping` | Coupe / relance le heartbeat Healthchecks (⚠️ couper = alerte après la grâce) |
| `/stop monitor` / `/start monitor` | Coupe / relance le résumé du matin (le cron tourne, mais n'envoie rien) |
| `/restore [heures]` · `/restore list` | Rallume les prises **allumées avant une coupure** et revenues éteintes (24 h par défaut) ; `list` montre lesquelles sans rien actionner (voir *Prises remises en marche après une coupure*) |
| `/restart netatmo` | Recharge l'intégration **Netatmo** dans HA (comme « Recharger » dans Settings → Devices & services) : sans confirmation, HA ne redémarre pas |
| `/restart homeassistant` | Redémarre **HA**, sans confirmation ; un message arrive à son retour (voir *Redémarrer HA, Netatmo ou le Pi*) |
| `/restart pi` | Redémarre le **Pi**, après confirmation (`/restart pi confirm` dans les 60 s) ; un message arrive à son retour |
| `/shutdown` (alias `/stop pi`) | Éteint le Pi après confirmation par `/shutdown confirm` (voir *Éteindre le Pi à distance*) |
| `/arm all` · `/arm <groupe>` · `/arm <appareil>` | Arme les groupes définis dans `config.json`, ou un appareil d'un groupe (voir *Armement*) |
| `/disarm all` · `/disarm <groupe>` · `/disarm <appareil>` | Les désarme (alias : `/unarm`) |
| `/stop listener` / `/start listener` | Mode éco (1 appel toutes les `listener.slow_poll_hours`, 24 h) / mode réactif |

Les réponses de plus de 4 000 caractères (limite Telegram) arrivent en pièce jointe `.txt`, en un seul
message. Les réponses `/stop`, `/start` et `/status` se terminent par le statut des trois services.
L'état est dans `state.json`.
Seuls les messages venant de votre `telegram_chat_id` sont pris en compte.

Installation du service :
```bash
sudo cp housemonitor-listener.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now housemonitor-listener
systemctl status housemonitor-listener      # doit être "active (running)"
journalctl -u housemonitor-listener -f       # logs en direct
```
(Adaptez `User=` et les chemins dans le `.service` si vous n'êtes pas l'utilisateur `pi`.)
Le listener se relance tout seul quand le `git pull` du matin modifie `listener.py`.

### Résumé du matin : graphiques (températures, pression, humidité)
Au lieu d'une ligne par capteur, les températures (capteurs en °C ou °F, convertis en °C ; hors point de rosée, ressenti, windchill), les pressions (hPa,
hors déficit de pression de vapeur) et les humidités (%) sont dessinées sur **une seule image à trois graphiques les uns sous les autres**, envoyée après le texte :
tous les relevés des dernières 24 h, avec 1013 hPa en repère pointillé sur le graphique de pression. **Une pastille = un capteur, de la même couleur sur les trois graphiques** :
la légende du message est une seule liste de pastilles et de noms, avec, pour chaque capteur qui expose un point de rosée (« Dewpoint », « Indoor Dewpoint », « Dew point »…), sa plage sur 24 h (`rosée 2.9°C-7.1°C`), sans titre de grandeur (l'unité est
écrite sur chaque graphique). Chez Ecowitt, « Weather Station Outdoor » (température et humidité extérieures) et « Weather Station Indoor » (console : température et humidité
intérieures, pressions absolue et relative) sont deux capteurs, donc deux couleurs.
- Styles : `"chart_styles": [{"match": "outdoor", "bold": true}, {"match": "grenier", "dashed": true}]` (défaut) : **trait épais = extérieur (« outdoor »), pointillés = grenier**,
  rappelé dans la légende (`🟠 Weather Station Outdoor — trait épais`, `🔵 Thermomètre Grenier2 — pointillés`). Aucun autre capteur n'est en pointillés.
- `"chart_metrics": ["temperature", "pressure", "humidity", "wind"]` (défaut) : grandeurs dessinées (« wind » : vitesse en courbe, rafales en nuage de points, rafale max du jour en pointillés (seulement dans /graph ; le résumé la garde en texte), direction en points sur l'axe de droite, 0–360°) ; celles qui ne sont pas listées restent en lignes de texte.
  `"temperature_chart": false` supprime les graphiques.
- **Pluie** : s'il a plu sur les dernières 24 h, un **graphique « pluie »** s'ajoute **sous les autres** et les capteurs de pluie (Monthly Rain, Event Rain…) disparaissent du texte au profit d'**une seule ligne**
  (`Pluie : 8.25mm sur 24 h · pic 7mm/h à 23h00 · mois 18.25mm`, sous la station météo). Courbe bleue = pluie **cumulée** depuis le début de la fenêtre (axe de gauche, en paliers, calculée
  d'après le premier compteur disponible de `"rain_counters": ["total rain", "yearly rain", "monthly rain", "weekly rain", "daily rain"]`, dont seules les hausses comptent : une remise à zéro à minuit ou en début de mois
  n'est pas comptée) ; courbe orange = **intensité** « Rain Rate » (axe de droite). Il n'a pas plu (cumul nul et intensité nulle) : rien ne change, `Monthly Rain : 10.4mm (daily 1.5mm hier)` reste comme avant.
  `"rain_chart": false` désactive ce comportement. Résumé du matin et `/update` seulement : `/graph` ne le fait pas (`/graph d pluie` dessine les séries de pluie à la demande).
- L'image est dessinée par `chart.py` en bibliothèque standard (pas de matplotlib) et envoyée par `/update` au chat d'où la commande est partie. Si le dessin échoue, les valeurs
  passent dans le texte. `python3 summary.py --dry` écrit l'image dans `temperatures.png`.

### Graphiques : les déconnexions et les arrêts se voient
Un graphique ne doit pas mentir sur ce qu'il n'a pas mesuré. Deux choses y apparaissent désormais :
- **Capteur déconnecté** : quand HA enregistre « indisponible » pour un capteur, sa courbe **s'interrompt** au lieu de relier les deux côtés du trou (avant, ces relevés étaient ignorés et le trait restait continu).
- **Arrêt du Pi ou de Home Assistant** : une **bande grisée** traverse tous les graphiques, les courbes sont coupées pendant l'arrêt (aucun relevé n'existe alors, même pour un capteur qui continuait à mesurer), et la légende nomme chaque arrêt :
  `▒ Pi arrêté le 15/12 20h37-20h44 : pas de relevés`. Cinq minutes sur 24 h ne font que deux pixels : la bande en a toujours au moins trois. Les trois derniers arrêts de la fenêtre sont nommés.
Les arrêts viennent du suivi du listener (`outages.py`) : le **Pi** par son signe de vie (arrêt noté au redémarrage, à ±2 min près) et **HA seul** par une interrogation de son API locale toutes les 30 s (redémarrage, mise à jour, plantage ; le Pi continuait de tourner).
Ils sont gardés 90 jours dans `outages_log.json` ; seul ce qui arrive après la mise en service du suivi est connu (le suivi de HA seul est plus récent que celui du Pi), `/coupures` reconstitue en plus le passé avec le journal de HA.
Même principe pour `/graph` sur toutes les périodes.

### Graphiques à la demande (`/graph`)
`/graph` seul rappelle la syntaxe ; `/graph d` renvoie le graphique du résumé du matin (24 h) (température, pression, humidité, une pastille par capteur), sur la période et la grandeur demandées. Autorisé aux membres du groupe.
- **Période** (`d` = 24 h, comme dans le résumé) : `d` (24 heures), `w` (7 jours), `m` (30 jours), `y` (12 mois) ; `wtd`, `mtd`, `ytd` : depuis lundi, depuis le début du mois, depuis le 1er janvier
  (« to date »). Aussi : jour, semaine, mois, an.
- **Grandeur** (toutes par défaut) : `temperature`, `pression`, `humidity`, `vent` ou `data` (une seule ; `data` = débit download / upload du modem sur la période, total estimé dans la légende ; absent des graphiques par défaut). Exemples : `/graph d`, `/graph w`, `/graph mtd pression`, `/graph d temperature`, `/graph ytd humidity` (un mot de grandeur sans période = 24 h).
- L'axe du temps s'adapte : heures (jusqu'à 36 h), jours (`JJ/MM`), puis mois (`MM/AA`). Au-delà de 36 h, les relevés sont moyennés par paquets (700 points au plus par courbe).
- **Au-delà de 9 jours (`m`, `y`, `ytd`, et `mtd` tard dans le mois)** : HA ne garde l'historique détaillé que 10 jours par défaut (`recorder: purge_keep_days`), mais ses **statistiques à long terme**
  (moyenne, minimum, maximum par jour) ne sont pas supprimées. `/graph` les lit par l'API WebSocket de HA (`hastats.py`, bibliothèque standard, avec le même jeton que le reste). La courbe est la
  moyenne par jour ; pour la **température**, une **zone translucide entre le minimum et le maximum du jour** (de la couleur du capteur) s'y ajoute : quand les zones de plusieurs capteurs se chevauchent,
  les couleurs se superposent et on voit encore chacune. `"chart_band_metrics": ["temperature", "humidity"]` étend la zone à d'autres grandeurs (défaut : température seulement). Seuls les capteurs
  qui ont une `state_class` (tous vos capteurs de mesure) ont des statistiques ; elles commencent à la date où HA les a enregistrées pour la première fois.
- Un capteur muet plus de 1,6 jour (panne, pile) **coupe** sa courbe et sa zone au lieu de relier les deux côtés du trou.
- Si les statistiques ne sont pas disponibles, le graphique se rabat sur l'historique détaillé et la légende le dit (« statistiques à long terme de HA indisponibles », « HA ne remonte que jusqu'au … »).
- `/graph m debug` (ou n'importe quelle période) n'envoie pas d'image mais, pour chaque capteur retenu, le nombre de relevés (ou de jours de statistiques) lus dans HA, leurs dates extrêmes, le minimum et le maximum,
  et si les statistiques de HA ont répondu :
  utile pour comprendre une légende ou une courbe inattendue.
- Les capteurs « sans nouvelles » ne sont pas écartés ici : leurs relevés passés apparaissent.

### Résumé du matin : alimentation du Pi
Une ligne `⚡ Alimentation du Pi : N alertes de sous-tension sur 24 h, dernière à HHhMM` est ajoutée au résumé et à `/update`
(compte les « Under-voltage detected » du journal du noyau, `journalctl -k`). Le journal étant volatil, la fenêtre ne remonte pas
avant le dernier démarrage (la ligne l'indique). Elle signale aussi une sous-tension ou un CPU bridé **en ce moment**
(`vcgencmd get_throttled`). La ligne disparaît si le journal n'est pas lisible : l'utilisateur doit être dans le groupe `adm`
ou `systemd-journal` (`groups`).

### Résumé du matin : avertissement « sans nouvelles »
En tête du résumé, `⚠️ Sans nouvelles` liste tout appareil de mesure dont **aucun** capteur (à relevés réguliers, batterie exclue) n'a donné de
nouvelles depuis 6 h : `• Weather Station : aucune donnée depuis 27/10 12h03 (2 j)`. Sans cela, un capteur figé ressemble à une valeur « stable ».
Un appareil qui n'émet que sur événement (porte, mouvement, bouton) n'est jamais signalé. Réglages de `summary` : `stale_hours` (6 ; `0` désactive),
`stale_ignore` (textes dans le nom de l'appareil à ne pas signaler). `/stale` donne la liste détaillée de toutes les entités silencieuses.
**Intégration qui ne se recharge pas, caméras disparues** : le résumé écartait sans un mot toute entité « fantôme » (HA la marque `restored` quand son intégration n'est pas chargée), et « Sans nouvelles » ne regardait que les capteurs de mesure.
Après un redémarrage du Pi, une intégration qui ne repart pas (Netatmo : jeton expiré, cloud injoignable, réseau pas encore prêt au démarrage) faisait donc disparaître **tous** ses appareils, caméra et capteurs de CO2 compris, sans trace. Le bloc signale maintenant :
- un **appareil qui marchait** (capteur de mesure ou caméra utilisable) et dont toutes les entités sont désormais fantômes : `• Netatmo Weather Station - Living Room : intégration non chargée dans HA, vue le 19/11 14h40` (un appareil qui garde une entité utilisable n'est pas signalé) ;
- une **caméra** (`camera.*`) ou une entité de la config `arm` : `… : introuvable dans HA` (renommée, supprimée), ou `… : indisponible depuis 19/11 21h06 (10 h)` (au bout de `stale_hours` h seulement : les micro-coupures sont normales).
Le Pi retient dans `monitored_seen.json` (ignoré par git) ce qui a déjà marché, d'où le « vue le » : les fantômes d'une ancienne installation, jamais vus en état de marche, ne sont pas signalés. Un appareil déjà tombé avant la mise à jour de ce code n'est donc connu qu'après sa première
apparition (sauf une caméra, signalée tout de suite). `"summary": {"monitored_ignore": ["camera.netatmo_jardin", "ancienne station"]}` retire de cette liste ce que vous avez supprimé exprès (entity_id ou texte du nom).

### Résumé du matin : détecteurs, aspirateur, lignes masquées
- **🛡 Détecteurs / caméras** : les entités de la config `arm` (groupes et surnoms), les caméras et les détecteurs de mouvement
  (nom contenant motion, mouvement, pir, camera, détecteur, présence) y sont regroupés avec leur appareil. Une entité armable
  affiche son état (`armé` / `désarmé`) et ses changements sur la fenêtre.
- **Aspirateur** (appareil ayant une entité `vacuum.*`, ex. Roomba) : seulement les alertes qui ont eu lieu (`Bin full : 1 alerte (12h15)` ; « Charging » est ignoré) et les compteurs
  de missions qui ont varié, avec leur variation entre parenthèses (`Successful missions : 100 (+1)`), puis `Total missions : 164 (+1)` (ou `(-)` s'il n'a pas
  varié ; toujours présent). Les durées (temps de ménage…) ne figurent pas dans le résumé.
- **Section « 📡 Data »** : les volumes de données du routeur 4G (Downloaded/Uploaded data, issus des débits) sont rangés dans leur propre
  section, non dans « Appareils ». Elle contient aussi « ■ Calcul data Pi » (data du script et du Pi depuis le début du cycle, comme `/data`), présenté comme
  un appareil, avec les mêmes sous-puces et sans ligne vide ; il est aussi dans `/update`.
- **Débits (KiB/s, Mbit/s…)** : au lieu de la vitesse, le résumé donne le **volume** échangé sur la fenêtre (intégrale des relevés
  du débit, donc approximatif) et le **pic** avec son heure : `Downloaded data : ≈ 1,20 Go sur 24 h · pic de download 222 KiB/s à 14h52` (idem `Uploaded data` / `pic d'upload`).
- **Rattacher une entité à un bloc** : `"summary": {"attach": {"input_boolean.motion_sensor_armed": "Mezzanine motion detector"}}`
  place une entité sans appareil (un helper) sous le bloc de l'appareil de ce nom (le nom doit être identique).
- **Station météo (Ecowitt)** — réglages par défaut, modifiables dans `summary` de `config.json` (un réglage présent remplace le défaut
  correspondant en entier) :
  - `hide` : capteurs masqués, par texte contenu dans le nom (défaut : dewpoint, hourly rain, rain rate, relative pressure, solar lux,
    solar radiation, total rain, vapour pressure deficit, weekly rain, yearly rain, feels like) ;
  - `blocks` : lignes gardées **à la suite**, dans l'ordre. Défaut : `Wind Speed`, `Wind Gust` et `Wind Direction` avec leur ligne
    habituelle (variation, heures, valeur actuelle), puis `Max Daily Gust (hier) : 43.9km/h` (maximum de la veille, minuit à minuit ;
    `-` s'il n'y a pas de relevé), **seulement si cette valeur diffère de celle d'avant-hier** (mode `yesterday_changed`). Modes : `line` (ligne habituelle), `max` (maximum de la fenêtre et son heure), `current` (valeur
    actuelle, avec la lettre cardinale pour une direction en °), `yesterday` (maximum de la veille), `yesterday_changed` (idem, seulement s'il a changé par rapport à l'avant-veille) ;
  - `order` : groupes de capteurs affichés à la suite, dans l'ordre. Défaut : `Monthly Rain` puis `Event Rain` ;
  - `hide_if_zero` : lignes masquées quand leur valeur est nulle. Défaut : `[{"match": "event rain", "when": "current"}]` (« Event Rain » absent
    quand sa valeur actuelle est 0 mm ; `"when": "window"` : seulement s'il vaut 0 pendant toutes les 24 h) ;
  - `annotate` : capteur annexe affiché à côté d'un capteur principal du même appareil. Défaut : `Indoor Temperature (dew point) : … (15°C-15.8°C)`
    (plage) et `Monthly Rain : 10.4mm (daily 1.5mm hier)`, ou `(-)` s'il n'a pas plu hier (mode `yesterday`).
  Exemple : `"summary": {"hide": ["solar lux"], "blocks": [{"title": "Wind", "lines": [{"match": "wind speed", "mode": "max"}]}],
  "annotate": [{"entity": "monthly rain", "with": "daily rain", "label": "daily", "mode": "yesterday"}]}`.
- **Températures en °F** : le résumé les convertit en °C (HA laisse certains capteurs dans leur unité d'origine). `/update all` garde
  la valeur brute de HA.
- **Alertes peu nombreuses** : `"min_alerts": [{"match": "connectivity", "min": 3}]` (défaut) : une ligne d'alertes dont le nom contient « connectivity » n'apparaît
  qu'à partir de 3 alertes sur la fenêtre. « Windchill » est masqué par défaut (`hide`).
- **Lignes masquées** : `"summary": {"hide": ["texte"]}` (vide par défaut) retire du résumé du matin tout capteur dont le nom
  contient ce texte. `/update all` montre toujours tout.
- Batteries : une batterie dont le nom contient « batter » est masquée au-dessus du seuil, même sans unité.

### Résumé du matin : appareils sans interrupteur et batteries
Les capteurs/alertes d'un appareil sans interrupteur (ex. détecteur PIR) sont regroupés sous « 🏠 Appareils » (`■ nom` puis ses lignes).
Les batteries (%) au-dessus de 30 % sont masquées ; à 30 % ou moins elles apparaissent avec ⚠️.
Seuil réglable : `"summary": {"battery_warn": 30}`.

### Résumé du matin : les appareils à interrupteur
Pour chaque appareil qui a un interrupteur (prise connectée…), le résumé tient sur **une ligne** : nombre de cycles et heures,
statut actuel, énergie consommée sur la fenêtre, par exemple
`Déshumidificateur entrée : 2 cycles (07h10, 19h40), allumé · énergie totale 5,04 kWh (+1,20 kWh sur 24 h)`. Toutes les prises connectées sont listées, même sans cycle (« aucun cycle, éteint »).
- La puissance, le courant et la tension ne sont **pas** affichés. La tension n'est signalée que si elle sort de la plage
  normale (`⚠️ tension 186–231 V`), réglable : `"summary": {"voltage_range": [195, 255]}` (défaut : 195–255 V). Les 0 V (prise hors mesure) sont ignorés.
- L'énergie est la **consommation sur la fenêtre**, calculée d'après le compteur cumulatif (kWh, Wh ou MWh) de l'appareil ;
  une baisse du compteur est comptée comme une remise à zéro.
- Un appareil sans activité (jamais allumé, éteint, 0 énergie, tension normale) n'apparaît pas.
- Ses autres interrupteurs (verrou enfant, rétro-éclairage) et tous ses capteurs sont absorbés dans cette ligne ; les
  capteurs de mouvement (`binary_sensor`) restent dans « Alertes ».
- L'interrupteur principal est celui qui porte le nom de l'appareil, sinon celui dont l'`entity_id` est le plus court.
`/update all` garde **tout**, regroupé par appareil. Si le regroupement échoue, le résumé retombe sur une ligne par entité.

### Piloter un interrupteur (`/on`, `/off`)
`/on déshumidificateur entrée` allume l'interrupteur de l'appareil, `/off …` l'éteint. Le nom est cherché dans le nom de
l'appareil, de l'entité et son `entity_id`, sans casse ni accents, mots dans n'importe quel ordre. S'il désigne plusieurs
appareils (« déshumidificateur » → entrée et garage), rien n'est actionné et le bot liste les candidats, sauf si l'un porte
exactement ce nom. `/on` seul liste les appareils pilotables.
- Seul l'**interrupteur principal** est actionné ; les autres interrupteurs de l'appareil sont signalés « non touchés ».
- La réponse relit l'état 2 s après l'ordre ; une erreur interne de Home Assistant est retentée une fois.
```json
"control": {
  "domains": ["switch"],
  "exclude": ["switch.prise_routeur", "switch.congelateur"]
}
```
`domains` : types pilotables (`switch` par défaut ; permis : `switch`, `light`, `input_boolean`, `fan`). `exclude` : `entity_id`
exacts ou préfixes à **ne jamais** piloter. Mettez-y tout ce dont l'arrêt à distance serait gênant : la prise du routeur ou
du Pi, du congélateur… Comme pour toute commande, seul votre `telegram_chat_id` est écouté.

### Piloter l'aspirateur (`/launch`, `/send`, `/pause`)
`/launch Roomba` lance l'aspiration standard, `/send Roomba home` le renvoie à sa base, `/pause Roomba` le met en pause. Le nom est cherché
dans les entités `vacuum.*` (sans casse ni accents) ; avec un seul aspirateur il est facultatif ; ambigu -> rien n'est actionné. Le bot
attend jusqu'à 15 s que le robot réagisse avant de signaler un échec, et répond « rien à faire » s'il est déjà dans l'état demandé.
Après `/launch`, il suit le robot (lecture locale de HA toutes les 20 s) et écrit sur Telegram : erreur, **bac plein ou absent**, robot qui
ne démarre pas (5 min), et un récapitulatif à la fin (durée, surface, bac, batterie). Les textes viennent des attributs de l'intégration
Roomba de HA (`bin_full`, `error`, `cleaning_time`…), pas des notifications de l'appli iRobot, que HA ne relaie pas.

### Chercher des mesures (`/update <mot>`) et voir une entité (`/state`)
`/update` donne le résumé, `/update all` tout, et `/update température` (ou `/update zzz`) **toutes** les entités dont le nom, l'entity_id,
l'appareil, le modèle ou la pièce contient le mot (plusieurs mots : tous doivent y être), regroupées par appareil, indisponibles comprises.
Quelques mots français courants cherchent aussi l'anglais : température, humidité, pression, vent, pluie, batterie, bruit, rafale, tension,
puissance, énergie, courant, mouvement. `/state living room camera` affiche l'état, la date du dernier changement et les attributs (jusqu'à
12 entités ; jetons d'accès et adresses d'image masqués) : utile sans accès à Developer tools de HA.

### Mettre à jour et redémarrer depuis Telegram (`/git pull`, `/restart listener`)
`/git pull` exécute `git pull --ff-only origin <branche courante>` dans le dépôt du Pi et répond avec les nouveaux commits (seule cette
commande est permise). Le listener redémarre seul quand un fichier `.py` a changé, **après vérification que tout le code se compile** : sinon
il garde l'ancienne version et vous prévient. `/restart listener` (administrateurs) relance le listener pour relire `config.json` (lu seulement au
démarrage), sans passer par systemd. Équivalent : `sudo systemctl restart housemonitor-listener`. `/restart` seul, ou suivi d'un mot inconnu,
ne fait **rien** et rappelle les cibles possibles (`listener`, `netatmo`, `homeassistant`, `pi`, `modem`) : une faute de frappe ne relance plus le bot.

### Utiliser le bot dans un groupe Telegram
1. Créez le groupe, ajoutez le bot comme membre. Dans BotFather, `/setjoingroups` doit autoriser les groupes ; laissez le **mode confidentialité**
   actif (le bot ne reçoit alors que les commandes adressées à lui : tapez `/commande@nom_du_bot`, ou choisissez la commande dans le menu `/`).
2. Dans le groupe, envoyez `/id@nom_du_bot` : réponse avec l'identifiant du groupe (négatif) et le vôtre ; chaque membre peut le faire. Les
   messages ignorés (non autorisés) sont aussi écrits dans le journal : `journalctl -u housemonitor-listener -n 40`.
3. Dans `config.json` :
   ```json
   "telegram_groups": [-5371954972],
   "telegram_admins": [111111111],
   "telegram_members": [222222222],
   "telegram_notify_chats": []
   ```
   - `telegram_chat_id` (votre chat privé avec le bot) garde **tous** les droits ; `telegram_admins` : tous les droits, y compris dans le groupe.
   - `telegram_members` : `/update`, `/list`, `/state`, `/stale`, `/status`, `/data`, `/arm`, `/on`, `/off`, `/heating`, `/away`, `/play`, `/launch`, `/send`, `/pause`, `/help`, `/id`.
     **Refusés** : `/disarm` (et `/unarm`), `/home`, `/shutdown`, `/data reset`, `/rearm`, `/git`, `/restart`, `/stop`, `/start`.
   - Les autres utilisateurs du groupe sont ignorés sans réponse, comme les commandes adressées à un autre bot et les messages qui ne sont pas des commandes.
   - **Les suites d'une commande lancée dans le groupe y reviennent aussi** : réponse immédiate, fin de ménage, bac plein ou erreur de Roomba
     après `/launch`, message de fin d'un `/arm` ou `/disarm` avec durée. Votre chat privé les reçoit toujours aussi ; le groupe ne reçoit rien
     des commandes lancées en privé, sauf s'il est dans `telegram_notify_chats`.
   - `telegram_notify_chats` : chats qui reçoivent aussi tous les messages sortants du bot (résumé du matin, alertes, fin de ménage…). Vide par défaut.
4. `/restart listener` dans votre chat privé (ou `sudo systemctl restart housemonitor-listener`) : la configuration n'est lue qu'au démarrage.

### SMS reçus par le routeur : transmission à Telegram (`smsfwd.py`, dans le listener)
Pour qu'aucun SMS envoyé au routeur ne soit perdu quand vous n'êtes pas là. Un thread du listener lit la boîte de réception du routeur et
envoie chaque nouveau SMS dans votre chat Telegram privé (`📩 SMS de Maman (+336…) — date` puis le texte). **Indépendant de la page web** :
elle peut être arrêtée ou ne pas exister.
- `config.json` : `"smsfwd": {"enabled": true, "poll_seconds": 300, "to_notify_chats": false, "skip": []}` (en plus du bloc `sms` du routeur).
  `poll_seconds` (60 au minimum) est aussi le délai avant Telegram ; chaque lecture se connecte au routeur (son interface web est alors
  déconnectée si elle est ouverte). `to_notify_chats` : aussi les groupes de `telegram_notify_chats`. `skip` : mots (expéditeur ou texte) qui
  empêchent la transmission, ex. `["code", "otp"]` : les SMS passent par les serveurs de Telegram, filtrez ceux qui contiennent des codes de
  confirmation.
- Rien n'est marqué lu ni supprimé sur le routeur. Au premier lancement, l'historique de la boîte n'est pas transmis. Au plus 5 messages par
  lecture (le reste à la lecture suivante) ; un échec Telegram est retenté. Un SMS reçu pendant une panne du Pi reste dans la boîte du
  routeur et est transmis au redémarrage.
- Les messages sont aussi gardés dans `sms_inbox.json` (500 derniers, ignoré par git) ; le résultat de la dernière lecture est dans `sms_poll.json`.
- Test de la lecture sans afficher les messages : `python3 routersms.py --probe-inbox`.
- Reprend les anciens réglages `smsweb.forward_telegram`, `forward_to_notify_chats`, `forward_skip` et `poll_seconds` s'il n'y a pas de bloc `smsfwd`.

### Page web locale pour envoyer des SMS (`smsweb.py`)
Une page (réseau local seulement, **sans mot de passe**, par choix) pour que la famille envoie des SMS à des contacts enregistrés depuis la
maison. Programme et service **séparés** du listener, dans le même dépôt ; il partage `routersms.py` et le verrou du routeur (un seul
administrateur à la fois : le bot et la page passent l'un après l'autre).
- `config.json` : `"smsweb": {"port": 8081, "host": "0.0.0.0", "max_per_day": 10, "show_inbox": true, "contacts": [{"name": "Marie",
  "number": "+33612345678"}]}`. Plafond de 10 envois par jour pour la page, **séparé** de celui des alertes du bot (5).
- Installation : `sed "s#/home/pi#$HOME#; s#User=pi#User=$USER#" housemonitor-smsweb.service | sudo tee /etc/systemd/system/housemonitor-smsweb.service`,
  puis `sudo systemctl daemon-reload && sudo systemctl enable --now housemonitor-smsweb` (démarre avec le Pi). La page :
  `http://<adresse-du-Pi>:8081`. Il se relance seul après un `git pull` (si le code se compile).
- **Port 80** (pour ne pas avoir à saisir de port : `http://<adresse-du-Pi>`) : le fichier de service autorise l'écoute sur ce port privilégié sans
  lancer le programme en root (`AmbientCapabilities=CAP_NET_BIND_SERVICE`). Dans cet ordre : réinstallez le fichier de service (commande `sed … |
  sudo tee …` ci-dessus) puis `sudo systemctl daemon-reload`, mettez `"port": 80` dans `smsweb`, puis `sudo systemctl restart housemonitor-smsweb`.
  Vérifiez d'abord que rien d'autre n'écoute sur le port 80 : `sudo ss -ltnp | grep ':80 '`. Sur Raspberry Pi OS, `http://<nom-du-Pi>.local`
  (ex. `http://raspi4.local`) fonctionne aussi sur la plupart des appareils ; une adresse IP fixe (réservation DHCP dans le routeur) évite que l'adresse change.
- Envoi : seulement vers un contact de la liste (jamais un numéro saisi à la main), avec confirmation.
- La page **ne lit pas le routeur** : elle affiche les messages reçus d'après `sms_inbox.json`, écrit par `smsfwd`. `"show_inbox": false` masque
  les messages reçus (la page ne propose alors que l'envoi) : à préférer si des enfants l'utilisent, puisque les SMS reçus peuvent contenir des
  codes de confirmation.
- **Rafraîchissement et sonnerie** : la page relit le fichier local toutes les 15 s (`refresh_seconds`, aucun accès au routeur) et, à l'arrivée
  d'un nouveau SMS, joue la mélodie « Gran Vals » (celle des vieux Nokia, générée par le navigateur) et fait clignoter le titre de l'onglet. Le bouton
  « 🔕 Son désactivé » du bloc « Reçus » active le son (le navigateur exige un toucher pour autoriser l'audio ; le choix est mémorisé sur l'appareil).
  Limites : la page doit rester ouverte au premier plan (un onglet en arrière-plan ou un écran verrouillé peut suspendre le son), le volume et l'interrupteur
  silencieux de l'appareil s'appliquent, et un SMS n'apparaît qu'à la prochaine lecture de la boîte du routeur par `smsfwd` (`poll_seconds`, 300 s par défaut).
- Sans mot de passe, tout appareil du réseau local peut envoyer (dans la limite du plafond). N'ouvrez jamais ce port sur internet. Une page
  tierce ne peut pas déclencher d'envoi : les requêtes d'envoi exigent un en-tête propre à la page et une origine identique.

### Haut-parleur du Pi : `/play` (sonnerie Nokia)
`/play` joue sur le haut-parleur branché au jack du Pi la mélodie « Gran Vals » de Tárrega, la sonnerie des vieux Nokia ; `/play 3` la répète
3 fois (5 au plus). Permise aux membres du groupe. La mélodie est calculée par le programme (fichier WAV dans `/tmp`) : rien à installer sauf le lecteur
(`sudo apt install alsa-utils`, déjà présent sur Raspberry Pi OS). Le bot essaie dans l'ordre : `audio.command`, `paplay` (session PipeWire/PulseAudio de
l'utilisateur), puis `aplay`. Si le son ne sort pas :
- `aplay -l` liste les cartes ; le jack s'appelle en général « Headphones » : `"audio": {"device": "plughw:Headphones,0"}` dans `config.json` ;
- sous Bookworm avec bureau, PipeWire tient souvent la carte : laissez `paplay` faire (rien à régler), ou fixez la commande complète, ex.
  `"audio": {"command": ["paplay", "{file}"]}` ;
- choisir la sortie jack (et non HDMI) : `sudo raspi-config` → System Options → Audio ; régler le volume : `alsamixer` ; `"audio": {"volume": 0.6}` règle l'amplitude du signal.
- Sonnerie à chaque nouveau SMS : `"smsfwd": {"ring": true, "ring_quiet": [22, 7]}` (désactivée par défaut ; pas de sonnerie entre 22h et 7h ; le message Telegram part
  quand même). L'horloge du Pi n'a pas de pile : juste après un redémarrage, les heures calmes peuvent être décalées jusqu'à la synchronisation réseau.

### Redémarrage du modem 4G (`/restart modem`, redémarrage automatique)
- **Historique** : chaque coupure d'Internet d'une minute ou plus est notée (début, fin, modem redémarré ou non) dans `outages_log.json`, ignoré par git ; elle apparaît dans les « Highlights du jour » du résumé et dans `/coupures`. Les redémarrages du modem (`modem_state.json`) y figurent aussi quand ils sont à la demande. L'historique commence à la mise en service de ce suivi.
- `/restart modem` (administrateurs seulement, pas les membres du groupe) demande le **redémarrage** du routeur TL-MR6400, après confirmation
  (`/restart modem confirm` dans les 60 s). Internet est coupé 1 à 3 minutes, Telegram aussi ; un message « Modem de retour » arrive ensuite. C'est un
  simple redémarrage : le bot ne fait **jamais** de remise aux réglages d'usine. Il utilise les identifiants du bloc `sms` (même routeur).
- **Redémarrage automatique** (thread du listener, `modemwatch.py`) : Internet est « coupé » quand ni `1.1.1.1:443` ni `8.8.8.8:53` ne répondent.
  Coupé depuis 10 min et routeur joignable sur le réseau local -> redémarrage, au plus **2 par 24 h**, espacés d'au moins **30 min** (une vraie panne
  d'opérateur ne le fait pas redémarrer en boucle). Au retour d'Internet, un message Telegram donne la durée de la coupure et ce qui a été fait. Les
  coupures de moins de 2 minutes ne donnent pas de message. L'historique est dans `modem_state.json` (ignoré par git).
- `config.json` : `"modem": {"auto_restart": true, "down_minutes": 10, "max_per_day": 2, "min_gap_minutes": 30}` ; `"auto_restart": false` désactive
  le redémarrage automatique (la surveillance et le message de retour restent). `/restart modem` compte dans le plafond.
- La requête de redémarrage est **lue dans la page du routeur** (`SysRebootRpm`), jamais devinée ; si le format n'est pas reconnu, rien n'est envoyé.
  Test sans redémarrer : `python3 routersms.py --probe-reboot`.
- Telegram ne marche pas quand Internet est coupé : `/restart modem` sert quand le modem est dégradé mais joignable ; la coupure franche est traitée
  par le redémarrage automatique.

### Chauffage Netatmo (`/heating`, `/away`, `/home`)
- `/heating on` met le chauffage en **position normale** (le programme de la maison : preset `schedule` de HA), `/heating away` en position **absent**
  (température plus basse : preset `away`). `/heating` seul affiche l'état des thermostats et les thermostats trouvés dans HA.
- `/away` = `/arm all` **puis** `/heating away` ; `/home` = `/disarm all` **puis** `/heating on` (les deux réponses sont envoyées à la suite).
- `config.json` : `"heating": {"entities": ["climate.living_room"]}`. **Une entité par maison suffit** : les modes de Netatmo s'appliquent à la
  maison entière, et l'API de Netatmo limite le nombre d'appels. Si vous avez plusieurs maisons dans Netatmo, ne listez que celles qui doivent suivre
  ces commandes. Sans entité configurée, rien n'est actionné. Le preset est choisi parmi `preset_modes` de l'entité ; s'il n'y est pas, rien n'est envoyé
  et la liste disponible est affichée. La réponse relit l'état 3 s après l'ordre.
- Droits dans le groupe : `/heating` et `/away` sont permis aux membres ; `/home` (qui désarme) est réservé aux administrateurs.

### Armement (`/arm`, `/disarm`)
(Dans ce README, les menus de Home Assistant sont donnés avec leurs noms anglais.)
`/arm all` met en marche les caméras et détecteurs que **vous** listez dans `config.json`, par groupes ; `/disarm` (alias
`/unarm`) fait l'inverse. `/arm` seul affiche les groupes et les entités que chacun toucherait, sans rien actionner.

La cible peut être `all`, un **groupe**, un **surnom**, ou le **nom d'un appareil** (ou d'une entité) : `/arm caméra jardin`,
`/disarm arlo terrasse`. Les accents et la casse sont ignorés. Un nom d'appareil ne peut viser que des entités **déjà
présentes dans vos groupes** : une prise de chauffage dont le nom contient « salon » n'est jamais touchée par
`/arm salon`. Si le nom correspond à plusieurs appareils (« salon » → caméra et détecteur), rien n'est actionné et le bot
liste les candidats, sauf si l'un d'eux porte exactement ce nom.
```json
"arm": {
  "groups": {
    "netatmo":  {"prefixes": ["camera.netatmo_"]},
    "cameras":  {"entities": ["camera.arlo_terrasse", "camera.arlo_garage"]},
    "presence": {"entities": ["switch.detecteur_salon", "input_boolean.alarme_armee"]}
  }
}
```
Un groupe peut lister des `entities` exactes et/ou des `prefixes` d'`entity_id`. Pour trouver les noms : `/list netatmo`,
`/list camera`, `/list presence` (le détail des entités d'un appareil). Après modification : valider avec
`python3 -c "import common; print('config OK')"`, puis `sudo systemctl restart housemonitor-listener`.

`/arm` appelle `<domaine>.turn_on` sur chaque entité, `/disarm` `<domaine>.turn_off`. Un appel en erreur interne (HTTP 5xx, par
exemple un échec passager du cloud d'un fabricant) est retenté une fois après 3 s ; la réponse le signale (« ↻ réussi au 2e essai »). La réponse relit l'état de chaque
entité 2 s après l'ordre et signale les entités introuvables, indisponibles ou dont le service échoue.

**Surnoms** : un nom court de votre choix pour une ou plusieurs entités, indépendant des noms d'appareils de Home Assistant
(qui peuvent changer). Il est cherché avant la recherche par nom, sans tenir compte de la casse ni des accents ; un groupe de
même nom l'emporterait. `/arm all` n'agit que sur les **groupes** : une entité qui n'a qu'un surnom n'est pas armée par `all`.
```json
"arm": {
  "groups": {"cameras":  {"entities": ["camera.living_room_camera"]},
             "presence": {"entities": ["input_boolean.motion_sensor_armed"]}},
  "nicknames": {"living room camera": "camera.living_room_camera",
                "motion sensor": "input_boolean.motion_sensor_armed"}
}
```
Un surnom est soumis aux mêmes garde-fous : une sirène ou une lumière nommée par erreur est refusée.

Garde-fous : seuls les domaines `camera`, `switch`, `input_boolean` et `automation` sont autorisés. Une sirène, une
lumière, une serrure ou un volet listés par erreur sont refusés et jamais actionnés. Comme pour toutes les commandes, seul
votre `telegram_chat_id` est écouté.

À savoir :
- Ce que fait `turn_on` dépend de l'intégration : pour une caméra Netatmo, c'est à ma connaissance l'activation de la
  surveillance. Vérifiez sur un groupe d'essai que l'état relu change bien.
- Un **détecteur de mouvement** n'est généralement qu'un capteur en lecture seule : Home Assistant ne peut pas le « mettre
  en marche ». Soit son intégration expose un interrupteur ou une automatisation, qu'on met alors dans le groupe, soit on
  passe par un **helper** de type Toggle (`input_boolean.motion_sensor_armed`, créé dans Settings → Devices & services → Helpers → Create helper → Toggle) que vos automatisations d'alerte testent comme condition, et
  qu'on met dans le groupe.
- Les alarmes (`alarm_control_panel`), qui demandent souvent un code, ne sont pas gérées.

### Première alerte du jour (Telegram)
Le listener surveille les détecteurs et caméras listés dans `alerts.watch` et envoie **un seul** message par appareil et par
jour : `🚨 Première alerte du jour — PIR à 14h43`. La lecture se fait en local sur HA toutes les 20 s (aucune data 4G),
seul le message utilise la 4G.

```json
"alerts": {
  "armed_by": "input_boolean.motion_sensor_armed",
  "watch": [
    {"entity": "binary_sensor.pir_motion", "name": "PIR"},
    {"entity": "camera.living_room_camera", "name": "Caméra salon", "state": "recording"}
  ]
}
```
- `armed_by` : si cette entité est « off » (`/disarm`), aucune alerte n'est envoyée et la 1re alerte du jour n'est pas consommée.
  Il s'applique à tous les appareils de `watch`, sauf si une entrée a son propre `armed_by`. Pour une caméra, mettre
  l'entité de la caméra elle-même : `{"entity": "...", "name": "Caméra salon", "armed_by": "camera.living_room_camera"}`.
- États déclencheurs par défaut : `on` (binary_sensor), `recording` (camera) ; pour une entité `event.*`, tout nouvel événement.
  Pour trouver l'état d'une caméra qui détecte un mouvement : HA → Developer tools → States, filtrez sur la caméra.
- **SMS en plus** : `"sms_service": "notify.sms_moi"` dans le bloc `alerts` envoie aussi la première alerte par SMS, via un
  service `notify` de HA (par ex. celui du routeur 4G TP-Link, voir ci-dessous). Sans cette clé, pas de SMS ; un échec du SMS
  n'empêche jamais le message Telegram. Test depuis HA : Developer tools → Actions → `notify.sms_moi`.
- **SMS par le routeur 4G TP-Link TL-MR6400** (firmware 1.0.x, sans HA) : bloc `"sms": {"host", "user", "password", "to",
  "max_per_day"}` dans `config.json` (le mot de passe du routeur reste dans ce fichier, jamais dans git). Test : `python3 routersms.py "texte"`.
  Le protocole vient de l'interface web du routeur (pas de documentation officielle). Se connecter déconnecte l'interface web
  du routeur (un seul administrateur à la fois) ; après un échec de connexion plus aucune tentative pendant 1 h (le routeur
  bloque 2 h après 10 échecs) ; 5 SMS par jour au maximum. Les SMS sont facturés selon votre forfait.
- **`/rearm`** remet la journée à zéro : la prochaine alerte de chaque appareil est envoyée (Telegram et SMS), puis de nouveau
  une seule fois jusqu'au lendemain. Les mouvements antérieurs à `/rearm` ne sont pas rejoués.
- **`/alerts`** (administrateurs) montre, pour chaque appareil surveillé : l'état et la date du dernier changement dans HA (ou « INTROUVABLE » si l'entité a changé de nom),
  le déclencheur, l'état de l'armement, si l'alerte du jour est déjà partie, la dernière passe de surveillance et la dernière erreur. À lancer en premier quand une alerte n'arrive pas.
- Un fichier `alerts_state.json` (ignoré par git) retient les appareils déjà alertés aujourd'hui. Redémarrer le listener
  après modification de `config.json` : `sudo systemctl restart housemonitor-listener`.

### Armer / désarmer pour une durée
`/arm all 30` (minutes), `/disarm all 24h`, `/disarm motion sensor 2d` (unités m, h, d ; 1 minute à 30 jours). À l'échéance, les
entités reviennent à l'état qu'elles avaient **avant** la commande et un message Telegram le confirme. Une nouvelle commande
sur les mêmes entités annule la minuterie précédente (l'état d'origine est conservé). `/arm` seul liste les minuteries en cours.
Un nombre sans unité est des minutes, sauf si le texte entier est un nom d'appareil (« camera 2 »). Les minuteries sont dans
`arm_timers.json` (ignoré par git) et survivent au redémarrage du listener ; le Pi n'a pas d'horloge à pile, donc juste
après un reboot l'heure peut être fausse jusqu'à la synchro réseau.

### Dépannage : caméra Netatmo
- `/arm` ou `/disarm` renvoie « HTTP 500 » : HA a reçu `429 Too Many Requests` de l'API Netatmo (limite de requêtes, visible avec
  `docker logs homeassistant | grep 429`). Réessayez dans quelques minutes.
- Aucun événement de mouvement dans HA et `Webhook not registered - https and port 443 is required` dans le journal : Netatmo ne peut pas
  joindre HA. Il faut un abonnement Home Assistant Cloud actif (Settings → Home Assistant Cloud) ou HA exposé en HTTPS sur le
  port 443. Sans cela, les détections ne sont visibles que dans l'appli Netatmo.
- `403 Forbidden` du flux vidéo local : recharger l'intégration Netatmo.

### Highlights du jour (`changes.py`, `/changes`)
**En tête** du résumé du matin, juste sous le titre, un bloc « 🔎 Highlights du jour » rassemble ce qu'il faut savoir d'abord, par ordre d'importance. `/changes` (tous les membres) donne le même bloc sans limite de lignes ; le détail reste dans les sections du résumé.
- **L'installation elle-même** : `⏻` arrêt du Pi (propre ou brutal, heures du suivi du listener), `📶` **coupure d'Internet** avec sa durée et le redémarrage automatique du modem, `📶` redémarrage du modem à la demande,
  `🔄` redémarrage de Home Assistant seul, `↩️` prises remises en marche automatiquement.
- **Alertes** : `🚨` détecteurs de mouvement, caméras, bac plein du Roomba… les quatre capteurs les plus chargés (nombre d'alertes et dernière heure) puis « … et N autres » ; le détail reste dans la section « Alertes ». Le filtre `min_alerts` s'applique toujours
  (un capteur « connectivity » à moins de 3 alertes n'est pas signalé).
- **Déconnexions et reconnexions depuis la veille** : `📴` un appareil dont la disponibilité tombe (plus de 90 % la veille, 60 % ou moins sur les dernières 24 h), `📶` un appareil qui revient. Trois appareils ou plus qui changent ensemble sont regroupés :
  `📴 3 appareils déconnectés depuis la veille : Netatmo Garage, Switch Abri, Switch Garage2 (…) : même cause ?`. Les appareils **muets depuis plusieurs jours** ne sont pas un changement : ils ne figurent pas ici mais dans leur section.
- **Alimentation du Pi** (sous-tension), `🔋` **batteries faibles** (30 % ou moins, `battery_warn`), `⚡` **tension d'une prise hors plage** (`voltage_range`).
- **Changements vs l'habituel** sur **tous** les paramètres sauf la météo extérieure : détaillés ci-dessous.
La section « ⚠️ Sans nouvelles » (tous les appareils muets, avec l'heure de leur dernière nouvelle, et les caméras ou appareils dont l'intégration ne charge plus) **reste telle quelle, juste sous les highlights**. Sans rien de notable : une ligne « Highlights du jour : rien de notable… ». Le bloc se désactive avec `"changes": {"enabled": false}` : les lignes d'alimentation reprennent leur place d'avant (le « Sans nouvelles » n'a pas bougé).

**Changements vs l'habituel.** Chaque jour de 24 h est réduit à quelques chiffres, et le dernier jour est jugé contre l'**habituel** (médiane des 7 jours précédents), pas seulement contre la veille : un écart n'est signalé que s'il dépasse un **seuil absolu** ET la **variation normale du capteur** (3 écarts absolus médians).
Un salon à 12 °C alors qu'il est d'habitude à 19 °C ressort ; une journée un peu plus froide que la veille non.
- **Température et humidité intérieures** : moyenne (seuils 3 °C et 10 points) et amplitude de la journée (le capteur dont le nom contient `outdoor` est ignoré, `changes.outdoor_words`).
- **CO2** (lissé comme dans le résumé) : pic au-dessus de 1000 ppm, ou moyenne plus haute de 150 ppm. **Bruit** (dB) : moyenne plus haute de 6 dB, ou pics nettement plus forts : « présence ? ».
- **Consommation des prises** (kWh par jour) : doublée (et au moins 0,3 kWh de plus), tombée à un quart de l'habituel, ou apparue sur une prise qui ne consommait pas.
- **Appareils** : `🆕` nouveau dans HA, `🗑` retiré de HA (mémorisés dans `devices_seen.json`, ignoré par git ; la première exécution ne fait que noter l'existant), `📴` déconnecté / `📶` reconnecté (disponible plus de 90 % des 24 h d'avant, moins de 60 % maintenant, ou l'inverse).
  Un appareil déjà dans « Sans nouvelles » n'est pas répété.
- **Data 4G** : le volume d'hier du routeur est comparé à l'habituel (au moins 2× et 50 Mo de plus).
- **Tous les autres capteurs numériques** (tension d'une prise, signal Wi-Fi ou Zigbee, température du CPU du Pi, débits, qualité de l'air…) : la **moyenne des dernières 24 h** est comparée à celle des jours précédents d'après les **statistiques horaires de HA**
  (une seule requête, seuls les capteurs qui ont une `state_class` en ont). Il faut d'abord l'écart absolu minimal de l'unité (3 °C, 10 %, 6 dB, 8 dBm, 150 ppm, 8 V, 40 W…), ou à défaut 50 % de l'habituel, **et** quatre écarts absolus médians du capteur :
  un capteur naturellement très variable ne déclenche rien. `📈` Les plus forts écarts d'abord, six au plus puis « … et N autres : /changes ». La puissance et le courant d'une prise qui mesure sa consommation ne sont pas répétés (le kWh le dit).
  **Jamais jugés** : la météo extérieure (`outdoor`, vent, rafales, pluie, UV, soleil, éclairement, pression, point de rosée) et les batteries. Réglages : `"generic": false` (désactive), `"generic_relative": 0.5`, `"generic_max": 6`, `"exclude": ["texte"]`.
- Sans écart : une ligne « Rien de notable vs hier… ». Un capteur n'est jugé qu'avec au moins 3 jours de relevés ; HA en garde 10.
- Réglages : `"changes": {"enabled": true, "baseline_days": 7, "temperature": 3.0, "humidity": 10, "co2_mean": 150, "co2_max": 1000, "noise": 6, "energy_ratio": 2.0, "energy_min_kwh": 0.3, "data_ratio": 2.0, "max_lines": 8, "outdoor_words": ["outdoor"], "exclude": []}` ;
  `exclude` : textes de noms de capteurs à ne jamais juger.
- Les capteurs sont reconnus par leur unité et leur nom (`Noise` en dB, `Carbon dioxide` en ppm, `Humidity` en %, un compteur en kWh, Wh ou MWh). Un capteur au nom inhabituel n'est pas jugé : `/changes` ne le mentionnera pas.
- Pas d'intelligence artificielle ici : ce sont des statistiques simples, reproductibles, qui marchent hors ligne. Une analyse en langage naturel (corrélations, explications) pourrait s'ajouter plus tard sur un serveur, en lui envoyant le texte du résumé (quelques ko par jour) plutôt qu'en faisant parler le Pi à une API.

### Un appareil a disparu ? (`/diag`)
`/diag [mot]` (administrateurs) dit **pourquoi** un appareil ou une intégration de Home Assistant n'apparaît plus, sans accès à l'interface de HA et sans rien modifier. Le premier mot désigne l'intégration (`netatmo` par défaut), les suivants affinent l'appareil :
`/diag`, `/diag netatmo thermostat`, `/diag tuya`.
- **Intégration** : chargée, en nouvelle tentative (service injoignable) ou en erreur, avec la raison donnée par HA.
- **Registre des appareils de HA** : l'appareil existe-t-il encore, est-il **désactivé** (par l'intégration ou par vous), ses entités sont-elles en marche, **fantômes** (connues mais plus fournies), masquées, désactivées ou absentes ? Les entités `climate.*` sont détaillées.
- **Journal de HA** : les dernières lignes d'erreur qui mentionnent le mot (jeton expiré, limite d'API 429, délai dépassé) ; si l'API du journal est refusée, la commande `docker logs` à lancer sur le Pi est donnée.
- **Vue d'ensemble** quand vous ciblez un appareil (`/diag netatmo thermostat`) : combien d'appareils de l'intégration répondent encore. Si le reste marche, le problème est propre à ce type d'appareil (autorisation manquante, maison ou appareil retiré côté fabricant) ; si plus rien ne répond, c'est la connexion ou le jeton.
- **Maisons** : les appareils sont regroupés par maison d'après les liens entre appareils de HA ; une maison dont l'entité est fantôme est signalée (« la maison entière n'est plus fournie », pas un thermostat isolé).
- Une connexion **par le lien Home Assistant Cloud** (Nabu Casa) est signalée : son quota d'API est partagé avec d'autres installations, et la documentation de HA recommande plutôt un compte développeur Netatmo personnel.
- Et une **piste** par cas : désactivé (où le réactiver), connu mais plus fourni par le service (droits, maison ou jeton à comparer avec l'application du fabricant), absent du registre (supprimé ou jamais renvoyé), intégration non chargée (`/restart netatmo`).
Les autres commandes qui aident à distance : `/list <mot>`, `/state <mot>`, `/stale` (les fantômes y sont marqués 👻), `/restart netatmo` (recharge et donne l'état), `/coupures`.

### Coupure générale ou prise seule ? (`/coupures`)
`/coupures [heures]` (administrateurs ; 48 h par défaut, 240 au plus) reconstitue ce qui s'est passé et conclut pour chaque prise redémarrée :
- **Prises** : une prise qui perd le courant revient à sa dernière valeur sauvegardée, donc son **compteur d'énergie recule** (38,39 → 38,36 kWh) ; c'est la signature utilisée (baisse d'au moins 0,01 kWh), pour les prises qui mesurent l'énergie.
- **Home Assistant** : le journal de HA (`/api/logbook`) donne ses démarrages. Un démarrage dans les 10 minutes qui précèdent le retour de la prise : coupure **générale** (le Pi a perdu le courant avec la prise), ou redémarrage du Pi.
  Journal lisible sans démarrage : **la prise seule** a perdu le courant ; plusieurs prises en même temps sans démarrage de HA : un circuit coupé sans le Pi. Journal illisible : le bot le dit au lieu de deviner (`/coupures debug` montre les champs reçus de HA).
- **Pi** : le listener écrit un **signe de vie** toutes les 2 minutes (`uptime_beat.json`, `"outages": {"beat_seconds": 120}`) et note, au démarrage, l'arrêt du Pi avec ses heures exactes, **propre** (arrêt demandé) ou **brutal** (coupure de courant, plantage), dans `outages_log.json`
  (90 jours, ignorés par git). Ce suivi n'existe qu'à partir de la mise en service ; avant, seuls le journal de HA et les compteurs des prises renseignent. Sur le Pi : `python3 outages.py [heures]`.
- **Dates fiables** : un Pi n'a pas d'horloge à pile, elle retarde de plusieurs minutes juste après le démarrage. Un redémarrage se reconnaît donc à l'**identifiant de démarrage** du noyau (pas à une heure), et l'heure du retour n'est notée
  qu'une fois l'horloge synchronisée (ou après 15 minutes). Un arrêt noté avant ce correctif avec une heure incohérente s'affiche « vers 20h38 (retour non daté) ».
- **Compteur remis à zéro** : certains compteurs, comme celui de la pompe d'arrosage Wi-Fi, repartent de 0 à chaque démarrage de HA. Ils sont signalés à part (« repère d'un démarrage de HA ») et ne comptent pas comme preuve de coupure ; une prise Zigbee qui perd le courant, elle, revient à sa dernière valeur sauvegardée.
- Limites : une prise sans compteur d'énergie n'est pas vue ; un compteur qui repart à 0 à chaque coupure est vu aussi, mais une remise à zéro volontaire serait comptée.

### Prises remises en marche après une coupure (`switchrestore.py`, `/restore`)
Après une coupure de courant, une prise Zigbee revient avec son réglage de démarrage, souvent « éteinte », même si elle était allumée. Le listener contrôle toutes les 5 minutes les prises éteintes et **rallume celles qui étaient allumées juste avant**,
d'après l'**historique de HA** (pas d'instantané : il serait écrasé par la coupure). Un passage de `on` à `off` est attribué à une coupure dans deux cas seulement :
- **Redémarrage du Pi ou de HA** : le `off` est enregistré dans l'heure qui suit un démarrage (`boot_window_minutes`). Une prise privée de courant reste « allumée » dans HA tant qu'il ne l'a pas relue (Zigbee ne la déclare indisponible qu'après ~2 h de silence) :
  le redémarrage lui fait lire sa vraie position. Cas réel : puissance tombée de 249 à 0 W vers 14h12, Pi redémarré à 14h48, `off` enregistré à 14h50.
- **Indisponibilité** : `on` → `unavailable` → `off` (coupure plus longue, que Zigbee a fini par constater).

Une prise éteinte à la main passe de `on` à `off` sans l'un ni l'autre : elle n'est **jamais** rallumée. Message dans votre chat privé :
`↩️ Coupure détectée : prises remises en marche • Switch Abri : remise en marche (allumée avant le redémarrage du Pi de 19/11 14h48, revenue éteinte à 14h50)`.
- Le `off` doit dater d'au moins 3 minutes (`settle_seconds`) ; seules les prises revenues depuis moins de 6 h (`max_age_hours`) sont traitées automatiquement ; 3 essais au plus par prise, puis un message d'abandon.
- Ne sont jamais touchées : les entités de `control.exclude` (prise du routeur, pompe d'arrosage…) et celles de `restore.exclude`, entity_id exacts ou préfixes. **Mettez-y tout ce qu'il serait dangereux de rallumer seul.** Domaines : ceux de `control.domains` (`switch` par défaut).
- `/restore [heures]` (administrateurs) le fait tout de suite sur la période demandée (24 h par défaut ; `/restore 48` pour avant-hier) ; `/restore list` montre les candidates sans rien actionner. Sur le Pi : `python3 switchrestore.py [heures]` (liste seulement).
- **Limites** : une coupure sans redémarrage du Pi et plus courte que ~2 h n'est pas reconnue (HA garde « allumée » une prise qui est éteinte) ; une prise éteinte à la main dans l'heure qui suit un redémarrage, ou pendant une coupure, est rallumée ; les démarrages pris en compte sont le dernier du Pi et ceux que le journal de HA signale (`started`) : un Pi qui a redémarré deux fois, comme le 19/11 à 14h16 puis 14h48, est couvert si le journal est lisible (`/coupures debug`).
  Les autres entités d'un même appareil (verrou enfant, rétro-éclairage) sont remises comme avant, elles aussi.
- Réglages : `"restore": {"enabled": true, "every_minutes": 5, "max_age_hours": 6, "settle_seconds": 180, "boot_window_minutes": 60, "exclude": []}` ; `"enabled": false` coupe le contrôle automatique (`/restore` marche toujours).
- Complément à régler **sur la prise** si son modèle le permet : l'état au retour du courant (« power on behavior » / « power outage memory » : mémoriser la dernière position), pour ne pas dépendre du Pi.

### Redémarrer HA, Netatmo ou le Pi (`/restart netatmo|homeassistant|pi`)
Administrateurs seulement (jamais les membres d'un groupe).
- **`/restart netatmo`** recharge l'intégration Netatmo de HA, sans confirmation (HA ne redémarre pas, rien n'est perdu). C'est le geste à faire quand « Sans nouvelles » signale
  « intégration non chargée dans HA ». La réponse donne l'état après rechargement (`chargée`, ou `nouvelle tentative en cours` avec la raison donnée par HA si Netatmo reste injoignable).
- **`/restart homeassistant`** (alias `ha`, `home assistant`) redémarre HA, sans confirmation : il vérifie d'abord sa configuration et **refuse** de redémarrer
  si elle est invalide (le bot rapporte l'erreur, HA continue de tourner). Le bot reste réactif, puis écrit « Home Assistant est de retour (N s) » ; sinon il prévient au bout de 7 minutes.
- **`/restart pi`** demande confirmation (`/restart pi confirm`), enregistre le compteur de data, puis exécute `systemctl reboot`. Au redémarrage du listener, un message « Le Pi a redémarré » arrive
  (`reboot_requested.json`, ignoré par git). `shutdown.dry_run` simule aussi ce redémarrage. Pas de signal Healthchecks : le Pi revient bien avant la fin du délai de grâce.
- Il faut le **jeton d'un administrateur** de HA (le jeton longue durée de votre compte propriétaire convient) pour recharger une intégration.
- Le redémarrage du Pi demande un droit de plus : relancer **une fois** `sudo ./setup-power.sh` (la règle `sudoers` couvre maintenant `systemctl poweroff` **et** `systemctl reboot`, rien d'autre ; le script est sûr à relancer). Sans lui, `/restart pi`
  répond que le droit est absent et ne fait rien.

### Éteindre le Pi à distance (`/shutdown`)
Pour une coupure de courant prévue. Installation, **une fois** : `sudo ./setup-power.sh` (règle `sudoers`
limitée à `systemctl poweroff` et `systemctl reboot`, rien d'autre).

```
vous    : /shutdown
bot     : ⚠️ Éteindre le Pi ?  • signal Healthchecks : /fail …  Confirmez dans les 60 s : /shutdown confirm
vous    : /shutdown confirm
bot     : ⏻ Extinction dans 5 s. …            (acquittement)
```
Ensuite, dans l'ordre : acquittement de la commande chez Telegram, signal à Healthchecks, enregistrement des
compteurs de data, extinction. Si l'extinction échoue, le `/fail` est annulé par un ping OK et l'erreur vous est envoyée.

Garde-fous :
- **Confirmation obligatoire** (60 s) : `/stop pi` est à une lettre de `/stop ping`, une faute de frappe ne doit pas
  éteindre une machine que l'on ne peut rallumer qu'en la rebranchant.
- La demande en attente n'existe qu'en mémoire : si Telegram rejouait `/shutdown confirm` au redémarrage, elle serait
  ignorée (le Pi n'a pas d'horloge à pile, on ne peut pas se fier à l'âge du message). La commande est en outre
  acquittée chez Telegram avant l'extinction.
- Sans la règle `sudoers`, `/shutdown` refuse **avant** d'envoyer quoi que ce soit.

Signal envoyé à Healthchecks, réglable dans `config.json` → `shutdown.healthchecks` :

| Valeur | Effet | À choisir si |
|---|---|---|
| `"fail"` (défaut) | Alerte DOWN immédiate (mail + Telegram), puis alerte UP au redémarrage avec la durée d'arrêt | vous voulez une confirmation et la durée exacte de la coupure |
| `"log"` | Note « arrêt volontaire » dans le journal du check, **sans alerte** ; si le Pi revient avant période + grâce (5 h), aucune alerte, sinon DOWN | vous ne voulez pas d'alerte pour un arrêt voulu |
| `"none"` | Rien | — |

Healthchecks n'a pas de signal « arrêt » : ses points d'entrée sont `/start`, `/fail`, `/log` et les codes de sortie.
`/log` est le plus proche d'un arrêt voulu qui n'est pas un échec.

**Tester sans éteindre** : `"shutdown": {"dry_run": true}` dans `config.json` (puis
`sudo systemctl restart housemonitor-listener`). `/shutdown` exécute alors toute la chaîne (confirmation, acquittement,
signal Healthchecks, enregistrement de la data), puis remet le check au vert et répond « 🧪 Simulation : le Pi n'a PAS été
éteint ». Remettez `false` pour le vrai arrêt.

Mettre le check en *pause* (API Healthchecks, clé d'API requise) n'est pas proposé : un check en pause n'alerte
plus, donc si le Pi ne redémarre pas après la coupure, personne ne le saurait.

Le Pi **ne redémarre pas tout seul** après un arrêt : il repart quand le courant est coupé puis remis (ou en le
débranchant/rebranchant). Home Assistant (Docker, `unless-stopped`) revient avec lui. Ne faites pas `docker stop`
avant : un conteneur arrêté à la main n'est pas relancé au démarrage avec cette politique.

### Coût data du listener
Pas de webhook possible derrière la 4G : le Pi interroge Telegram (`getUpdates`) en **long polling sur
une connexion persistante**. Le handshake TLS (~6 Ko) n'est payé qu'à la connexion, ensuite chaque appel
vide coûte ~0,6 Ko. Réglable via `listener.poll_timeout` (secondes) dans `config.json` :

| `poll_timeout` | appels / jour | data / mois | réactivité |
|---|---|---|---|
| 60 | 1 440 | ~26 Mo | immédiate |
| 300 (défaut) | 288 | ~5 Mo | immédiate |
| 600 | 144 | ~2,6 Mo | immédiate, mais le NAT 4G peut couper (= reconnexion, 6 Ko) |
| `/stop listener` | 1 | ~0,2 Mo | jusqu'à 24 h (le ping Healthchecks continue toutes les 4 h) |

## Surveillance : être alerté si le script ne tourne plus
Le Pi ne peut pas s'auto-surveiller (s'il meurt ou perd la 4G, il ne peut rien envoyer).
On utilise donc un *dead man's switch* externe : [Healthchecks.io](https://healthchecks.io) (gratuit).

### Créer le check
*Add Check* → **Name** `MyHouseMonitor`, **Schedule** Simple, **Period** `4 hours`, **Grace** `1 hour`.
Ces deux valeurs doivent correspondre à `healthchecks.period_hours` / `grace_hours` dans `config.json`
(le script ne les envoie pas à Healthchecks, il s'en sert pour afficher "alerte après X h" dans `/status`).

**Tags** : facultatif, ce sont juste des étiquettes pour filtrer le tableau de bord quand on a plusieurs
checks (ex. `pi maison`). Avec un seul check, laissez vide.

Une fois créé, cliquez sur le check : l'URL de ping (`https://hc-ping.com/xxxxxxxx-…`) est affichée en haut.
Copiez-la dans `config.json` → `healthchecks.url`. Vous pouvez supprimer "My First Check".

### Être alerté
Onglet **Integrations** (menu du haut) :
- **Email** : déjà présent sur l'adresse du compte, vérifiez qu'il est bien associé au check.
- **Telegram** : *Add Integration* → Telegram → suivre le lien vers leur bot @HealthchecksBot → *Start*.
  C'est un autre bot que le vôtre : si votre token casse, l'alerte arrive quand même.
- Variante avec *votre* bot : intégration **Webhook**, méthode GET, URL
  `https://api.telegram.org/bot<TOKEN>/sendMessage?chat_id=<CHAT_ID>&text=⚠️ HouseMonitor : $NAME est $STATUS`

Conseil : Email **+** Telegram, deux canaux indépendants pour zéro coût.

### Qui pinge et quand
Un ping qui échoue (réseau coupé un instant) est **retenté 5 minutes plus tard**, et non au prochain créneau de 4 h : avec une
période de 4 h et 1 h de grâce, un seul ping manqué suivi d'une attente de 4 h déclencherait une fausse alerte.
Le listener pinge toutes les `healthchecks.ping_interval_hours` (4 h, ~6 Ko/ping ≈ 1 Mo/mois),
et le résumé du matin pinge aussi. Avec période 4 h + grâce 1 h, une panne est signalée en 5 h max.

Comportement :
- run OK → ping → Healthchecks attend le prochain run.
- run en erreur (HA injoignable, Telegram KO…) → ping `/fail` → **alerte immédiate**.
- Pi éteint / plus de 4G / listener mort → aucun ping → **alerte après période + grâce** (≤ 4h30).

## Dépannage : « entité ignorée » dans le résumé
Si une entité a des données illisibles dans l'historique (par exemple une marque de suppression après avoir retiré puis
rajouté une intégration), le résumé l'ignore, part quand même, et ajoute en pied de message `⚠️ N entités ignorées : …`.
Le détail (type d'erreur) est dans `run.log`. Un résumé qui échoue complètement envoie à Healthchecks la trace de
l'erreur, visible dans l'onglet *Log* du check, sur la ligne du ping en échec.

## Dépannage : DNS (« Could not resolve host », « Temporary failure in name resolution »)
```bash
python3 dnscheck.py
```
Montre les routes IPv4/IPv6 du Pi, ce que résout le système (5 essais par nom : on voit si les échecs sont
intermittents) et ce que répond chaque serveur DNS interrogé directement (ceux de `/etc/resolv.conf`, plus
Cloudflare et Quad9). Si les serveurs publics répondent et pas celui du routeur, le DNS du routeur est en cause.

Le résumé, le listener et les pings résistent mieux qu'un `ping` ou un `git pull` lancés à la main : le listener garde
une connexion ouverte avec Telegram (aucune résolution tant qu'elle tient), réessaie en boucle, et l'envoi du
résumé et le `git pull` de `run.sh` font 3 essais. Une panne DNS intermittente passe donc inaperçue côté script.

## Dépannage : des appareils d'une ancienne installation apparaissent encore
Après un déménagement, le résumé du matin peut montrer l'ancienne installation jusqu'à 24 h (il lit l'historique des
dernières 24 h) ; `/list` et `/update all` montrent l'état actuel, sans fenêtre de temps. Si des appareils restent
visibles dans `/list`, c'est qu'ils existent encore dans Home Assistant. Envoyez `/stale 24` : vous obtenez la liste
des entités muettes, avec leur âge, puis désactivez l'intégration correspondante (Settings → Devices & services).
Une entité désactivée dans Home Assistant disparaît de son API, donc du résumé et de `/list`.
Une valeur figée (MQTT, capteur « template », bouton laissé sur `on`) n'est jamais « indisponible » : seul `/stale` la montre.

## Consommation data (4G)
Les appels à Home Assistant restent sur `127.0.0.1` : **zéro** trafic internet.
Seuls le `git pull` et l'envoi Telegram sortent sur la 4G. Chaque exécution ajoute une ligne à `netlog.csv` :

```
date,source,git_pull_octets,telegram_octets,total_octets
2026-10-12 07:30,summary,2140,8930,11070
2026-10-13 00:00,listener,0,190412,190412
```
`source` = `summary` (une ligne par run du matin) ou `listener` (une ligne par jour, cumul des polls + pings).

- `telegram_octets` : taille réelle requête + réponse, plus ~6 Ko estimés de handshake TLS.
- `telegram_octets` inclut aussi le ping Healthchecks (~6 Ko).
- `git_pull_octets` : delta de `/proc/net/dev` sur l'interface par défaut pendant le pull
  (approximatif : inclut ce que HA envoie pendant ces quelques secondes).
  Forcer l'interface avec `IFACE=wwan0 ./run.sh` si besoin.

Le message Telegram se termine par le cumul du cycle (`📡 Data 4G : 310 Ko depuis le 13/10 (remise à zéro auto le 13/11)`).

**Cycle de comptage** : par défaut du 1er au 1er du mois. `/data reset` fait démarrer un nouveau cycle
maintenant ; il se remet à zéro seul à minuit le même jour du mois suivant (calez-le sur le jour de
renouvellement de votre forfait 4G). Si ce jour n'existe pas (31 → février), c'est le dernier jour du mois.
`netlog.csv` n'est jamais effacé, seul le point de départ du cycle (`data_cycle.json`) change.
Ordre de grandeur attendu : ~15 Ko/jour pour le résumé, ~170 Ko/jour pour le listener (réglage par défaut).

### Compteur de data du Pi (internet seulement)
Les chiffres ci-dessus ne concernent que le script. Pour connaître le total du Pi (Home Assistant, ses
intégrations cloud comme Arlo, mises à jour système…), installez le compteur, **une seule fois** :
```bash
sudo ./setup-netcount.sh
```
Il crée des compteurs `nftables` qui ne comptent que les échanges avec des adresses **non locales**,
donc ce qui passe réellement par le routeur 4G : le trafic local avec vos appareils (Wi-Fi, Zigbee,
MQTT…) n'est pas compté. Il est relancé à chaque démarrage par systemd, et une règle `sudoers` limitée à la
seule lecture de ces compteurs permet au listener de les lire sans mot de passe.

`/data` et le message du matin affichent alors :
```
📡 Data 4G depuis le 13/10 (remise à zéro auto le 13/11)
• Script HouseMonitor : 312 Ko
• Pi au total : 410 Mo
• dont HA, système… (hors script) : 409,7 Mo
```
Sans le compteur, la ligne « Pi au total » indique « non mesuré » ; le reste fonctionne.

À savoir :
- Les compteurs du noyau repartent à 0 au reboot : le listener les lit toutes les heures et cumule, il ne
  perd donc au pire que l'heure précédant un arrêt brutal (un arrêt propre ou un `reboot` enregistre tout).
- Le trafic compté est celui vu par le Pi, en-têtes IP/TCP inclus ; le routeur 4G ajoute un peu de son côté.
  Pour la référence « forfait », comparez au compteur de votre routeur.
- L'IPv6 : le préfixe du réseau local est exclu au chargement. Si le préfixe change durablement,
  relancez `sudo ./setup-netcount.sh` (cela remet les compteurs du noyau à 0, sans effet sur le cumul).
- Désinstaller : `sudo systemctl disable --now housemonitor-netcount && sudo rm /etc/systemd/system/housemonitor-netcount.service /etc/sudoers.d/housemonitor-netcount /usr/local/sbin/housemonitor-netcount && sudo nft delete table inet housemonitor`
- Le `git pull` du matin est mesuré avec ce compteur quand il est installé (plus de trafic local mélangé).

## Exporter l'historique brut d'un capteur (CSV)
**Depuis Telegram** (administrateurs) : `/export [durée] <mot> [mot …]` envoie en pièce jointe un CSV de **tous les relevés** de HA (heure locale, entité, nom, valeur, unité) des capteurs dont le nom,
l'`entity_id` ou l'appareil contient **tous** les mots, suivi d'un résumé par capteur (nombre de relevés, intervalle médian, min, max, valeurs). Durée : `48` ou `48h` (heures), `2j` (jours), 24 h par défaut ;
HA ne garde que 10 jours de relevés détaillés. Mots français courants acceptés (`dioxyde`, `pluie`, `vent`…). Ex. `/export dioxyde`, `/export 48 living room carbon`, `/export 2j wind`.
Au plus 40 capteurs et 8 Mo par export (le Pi est sur une 4G à data comptée ; `"export": {"max_entities": 40, "max_mb": 8}` pour changer) : au-delà, le bot demande de préciser avec un mot de plus. `/export 24 switch` donne par exemple tous les capteurs des prises (27 chez vous).

**Sur le Pi** : `python3 exportdata.py [heures] [mot ...]` écrit `export_<heures>h.csv` pour les capteurs dont le nom contient **un des** mots
(défaut : `download upload`, sur 24 h) et affiche le rythme des relevés. Ex. `python3 exportdata.py 48 wind`.

## Volume du routeur 4G (estimation)
Les capteurs download / upload de l'intégration routeur donnent, toutes les 30 s, le débit moyen des 30 s écoulées (Wi-Fi compris : vérifié avec une caméra Wi-Fi).
Le résumé du matin affiche « Downloaded / Uploaded data : ≈ … » (« au moins » : intégrale des débits sur 24 h, un relevé valant au plus 2 min) et le pic ; `"traffic_volume": false`
(dans `summary`) ne garde que les pics. `/data` ajoute la ligne « Routeur 4G, 24 dernières heures » et `/graph d data` trace les deux débits avec les totaux dans la légende.
C'est un minimum : l'opérateur annonce davantage (≈ 40 à 60 % comptés les jours calmes) et un appel vidéo Teams de 30 min n'apparaît pas du tout dans ces capteurs (les jours d'appels, l'opérateur affiche des Go). `volume.py jj/mm [Mo opérateur]` compare un jour donné.

## Compteur du routeur 4G (`routercount.py`)
Le routeur TP-Link tient son propre compteur de trafic (module `status` de son interface web : `wan.dailyStatistics` = volume du jour, remis à zéro à minuit, et
`wan.totalStatistics` = cumul depuis la mise en service). Contrairement aux capteurs de débit de HA, il compte tout ce qui passe par la 4G (appels vidéo compris).
Un thread du listener le lit toutes les 30 minutes (`"router_counter": {"every_minutes": 30}`, `0` pour désactiver ; il faut le bloc `sms` pour l'adresse et le mot de passe du routeur)
et garde les relevés dans `router_counter.csv` (sur le Pi, ignoré par git, 90 jours). `/data`, le résumé du matin et `/graph … data` affichent « Compteur du routeur 4G : aujourd'hui … · hier … · 24 h … ».
Chaque lecture ouvre une session d'administration : l'interface web du routeur est déconnectée quelques secondes. Test : `python3 routercount.py` (une lecture, enregistrée).
Quand le compteur est disponible, les lignes Download / Upload du résumé ne donnent plus que les pics de débit. `python3 routersms.py --probe-counters` a servi à trouver ce compteur.

## Disponibilité d'un appareil (`availability.py`)
`python3 availability.py [heures] [mot ...]` calcule, d'après l'historique de HA, pour chaque **appareil** (nom affiché dans HA, ex. « Switch Abri ») le pourcentage de temps où il n'était pas « unavailable »,
le nombre de coupures et la plus longue, les moins disponibles d'abord. Un mot filtre sur le nom de l'appareil ou de l'entité (ex. `python3 availability.py 48 abri chambre2`).
Seul « unavailable » compte (« unknown » est normal pour certains capteurs). Utile pour juger une liaison Zigbee faible ; HA garde le détail 10 jours.

## Santé du réseau Zigbee (`/zigbee`)
`/zigbee [heures]` (administrateurs ; `/status zigbee` aussi) lit la liste des appareils ZHA dans HA (la commande WebSocket de la visualisation du réseau) et affiche, du moins bon au meilleur,
pour chaque appareil : type (routeur, capteur sur pile), LQI et RSSI vus par le coordinateur, dernier contact, disponibilité sur la période avec le nombre de coupures et la plus longue (historique de HA),
et ses voisins (appareils qu'il entend, avec le LQI). Repères : LQI < 80 ou RSSI < -85 dBm = lien faible, disponibilité < 98 % = coupures (⚠️). « Voisins » = ce que chacun entend, pas le chemin réel des messages.
`/zigbee debug` montre les champs fournis par HA si un chiffre manque (selon la version de ZHA). Lecture seule : aucune commande n'est envoyée aux appareils. Sur le Pi : `python3 zigbee.py [heures] [debug]`.
Les appareils Wi-Fi (Netatmo, Ecowitt…) n'ont pas de LQI : leur disponibilité se lit avec `python3 availability.py`.

Après l'ordre, `/heating` (et `/away`, `/home`) relit l'état du thermostat toutes les 5 s pendant 30 s : ✅ dès que le preset est confirmé. Sinon ⏳ ; un message arrive ensuite
dans le chat d'où l'ordre est parti quand Netatmo confirme (relecture toutes les 30 s, 15 min au plus), ou un ⚠️ si rien n'a changé au bout de 15 min. Un nouvel ordre arrête le suivi du précédent.

La section « 📡 Data » du résumé du matin tient en trois lignes : le compteur du routeur 4G (aujourd'hui · hier · 24 h), le calcul du script HouseMonitor et le reste du Pi (HA, système…).
Le détail (Pi au total, remise à zéro du cycle, `/data reset`) reste dans `/data`.
La ligne du routeur ne donne que le volume d'hier (le jour précédent complet) ; « aujourd'hui » et « 24 h » restent dans `/data`. `/update all` ajoute ces trois lignes à la fin de la liste des entités.
`/update all` ajoute en plus, après les trois lignes, un « 📊 Détail data » : compteur du routeur (aujourd'hui · hier · 24 h), pics de débit download / upload, et le bloc complet de `/data` (script, Pi au total, reste du Pi, cycle).

**Résumé plus court** : la ligne « ⚡ Alimentation du Pi » n'apparaît que s'il y a eu une alerte de sous-tension (ou une sous-tension / un bridage du CPU en ce moment). Une mesure presque constante s'écrit « Noise : 36dB (stable) » :
`"stable_tolerance": {"dB": 2}` (dans `summary`, défaut) donne l'écart max-min toléré par unité ; ajoutez par exemple `"%": 1` ou `"hPa": 1` pour d'autres grandeurs.
Un redémarrage du Pi dans les dernières 24 h ajoute « ⏻ Pi redémarré à hh:mm (il y a N h) » au résumé (d'après /proc/uptime : seul un redémarrage du Pi compte, pas celui du listener).
Tolérances « stable » par défaut : 2 dB, 2 % (humidité…), 1 hPa, 200 ppm (CO2). Une tolérance de `stable_tolerance` s'ajoute à ces défauts, elle ne les remplace pas.

**Énergie d'une prise** : `+x kWh/j` est la hausse du compteur sur la fenêtre. Une chute du compteur à moins de la moitié est une remise à zéro (on repart de la nouvelle valeur) ; une petite baisse, comme 38,39 → 38,36 kWh quand une prise perd le courant et revient à sa dernière valeur sauvegardée, ne compte pour rien (elle ajoutait auparavant tout le compteur : « +39,55 kWh/j » au lieu de 0,64).

**CO2 lissé** : un capteur de CO2 Netatmo peut sauter de ±100 ppm d'un relevé à l'autre sans que l'air change (le salon de l'exemple : écart-type 103 ppm, contre 13 ppm dans la chambre, même modèle). Les capteurs dont le nom contient
« carbon dioxide » sont donc remplacés par leur **moyenne glissante sur 120 minutes** (chaque relevé = la moyenne des relevés des 2 h précédentes) : dans le résumé du matin (« Living Room Carbon dioxide (moy. 120 min) : 508ppm (stable) »,
minimum, maximum et valeur actuelle sont ceux de la courbe lissée) et dans `/graph d dioxyde`, dont la légende le précise. `/export`, `/update all` et `/state` gardent les relevés bruts.
`"summary": {"smooth": [{"match": "carbon dioxide", "minutes": 120}]}` règle la durée (60 min laisse des ondulations de ±40 ppm sur le salon), `"smooth": []` désactive le lissage ; `match` peut viser un autre capteur bruité.
Un jour calme (écart max-min lissé de 200 ppm au plus) s'écrit « (stable) » ; au-delà, minimum, maximum et heures s'affichent.

**Résumé, mise en forme** : silences de plus de 24 h réduits à « nom - N j » (nom sans le préfixe avant le dernier « - ») ; prises « on / off (N↻ heures) · 0,37 kWh (+0,02/j) » (↻ = cycles, soit les passages à « on ») (compteur cumulé de la prise, puis ce qui s'y est ajouté par jour) ;
« Event Rain : 1mm à 01h21 » (`"event_only": ["event rain"]` dans `summary`) ; section « 📡 Data depuis le jj/mm (hier) » : trois lignes « cumul du cycle (+volume d'hier) » : routeur 4G (compteur du routeur), script, reste du Pi (le Pi garde ses relevés horaires dans `pi_counter.csv` : l'hier du Pi et du reste du Pi n'apparaît qu'après deux jours de relevés).
`/data reset` enregistre aussi le cumul du routeur à cet instant (`router_base` dans le fichier du cycle) : le total du routeur repart de zéro avec les autres compteurs. Si les relevés du routeur sont plus récents que le cycle, la ligne le dit (« compteur lu depuis le … »).
`python3 firstseen.py [mot]` donne la date de départ d'un compteur d'énergie (premières statistiques de HA).

## `/graph <période> <mot>` : toutes les séries d'un mot
Un mot qui n'est ni une période ni une grandeur connue (temperature, pression, humidity, vent, data) sert de recherche : toutes les séries numériques (capteurs avec unité) dont le nom, l'entity_id, l'appareil
ou l'unité contient tous les mots sont tracées, un graphique par unité (4 au plus), une couleur par série (8 au plus). Ex. `/graph d tension` (toutes les prises, en V), `/graph w dioxyde` (CO₂ en ppm),
`/graph d bruit`, `/graph m co2 living`. Alias français : tension, dioxyde, co2, bruit, puissance, énergie, luminosité, rosée… `/graph d tension debug` liste les entités retenues sans dessiner.
Au-delà de 9 jours, la moyenne par jour des statistiques de HA ; la légende donne min, max et valeur actuelle de chaque série.
Les thermostats (entités `climate.*`) sont inclus quand le mot correspond (ex. `/graph w thermostat`) : la température mesurée (trait plein) et la consigne (pointillés) sont des attributs de l'entité, lus dans l'historique détaillé de HA (10 jours au plus).

**Thermostat dans le graphique des températures** : la température mesurée du thermostat Netatmo (entité `climate.*`) est tracée comme un capteur, avec sa consigne en pointillés de la même couleur (légende « Netatmo Thermostat (consigne en pointillés) »),
dans le résumé du matin et dans `/graph … temperature`. Ce sont des attributs de l'entité, lus dans l'historique détaillé de HA (10 jours au plus). `"chart_thermostats": false` (dans `summary`) les retire.
