#!/usr/bin/env python3
"""
Overlay OBS : progression des succès Steam en temps réel.

    http://localhost:5000          -> overlay (source Navigateur OBS, 350 x 190)
    http://localhost:5000/control  -> choix du jeu, bascule Auto / Manuel
    http://localhost:5000/api/data -> données JSON lues par l'overlay
"""

# =============================================================================
# CONFIGURATION
# =============================================================================
STEAM_API_KEY = ""      # https://steamcommunity.com/dev/apikey (à garder secrète)
STEAM_ID = ""           # SteamID64 : 17 chiffres, commence par 7656
CHECK_INTERVAL = 15     # secondes entre deux vérifications (5 minimum)
PORT = 5000             # sur macOS, AirPlay occupe souvent 5000 : essayez 5001
LANG = "french"         # langue des succès : french, english, german...
# =============================================================================

import logging
import socket
import sys
import threading
import time
import unicodedata
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

import requests
from flask import Flask, Response, jsonify, request
from werkzeug.serving import make_server

HOST = "127.0.0.1"               # accessible uniquement depuis cet ordinateur
STEAM_API = "https://api.steampowered.com"
SCHEMA_TTL = 6 * 3600            # durée du cache des noms et icônes, par jeu
GAMES_TTL = 10 * 60              # durée du cache de la liste des jeux possédés
RATE_LIMIT_PAUSE = 60            # pause minimale si Steam répond « 429 »
MAX_EVENTS = 20                  # nouveaux succès gardés pour l'overlay

log = logging.getLogger("steam_overlay")


# =============================================================================
# Accès à l'API Steam
# =============================================================================
class SteamError(Exception):
    """Erreur présentable à l'utilisateur. kind : network, config ou private."""

    def __init__(self, message, kind="network", retry_after=0):
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.retry_after = retry_after


def steam_get(path, **params):
    """Appelle l'API Steam et renvoie le JSON.

    Les exceptions de requests contiennent l'URL, donc la clé API : on les
    remplace par nos propres messages pour ne jamais l'écrire dans le journal.
    """
    params["key"] = STEAM_API_KEY
    try:
        reply = requests.get(f"{STEAM_API}/{path}", params=params, timeout=(5, 10))
    except requests.Timeout:
        raise SteamError("Steam ne répond pas (délai dépassé)") from None
    except requests.RequestException:
        raise SteamError("Connexion à Steam impossible") from None

    if reply.status_code == 429:
        header = reply.headers.get("Retry-After", "")
        pause = int(header) if header.isdigit() else 0
        raise SteamError("Trop de requêtes vers Steam, pause en cours",
                         retry_after=max(pause, RATE_LIMIT_PAUSE))
    try:
        data = reply.json()
    except ValueError:
        data = None

    # GetPlayerAchievements répond 400 ou 403 AVEC un JSON explicatif
    # (profil privé, jeu sans succès) : l'appelant l'interprète.
    if isinstance(data, dict) and (reply.ok or "playerstats" in data):
        return data
    if reply.status_code in (401, 403):
        raise SteamError("Clé API Steam refusée", kind="config")
    raise SteamError(f"Réponse inattendue de Steam (HTTP {reply.status_code})")


def fetch_current_game():
    """Jeu lancé en ce moment : (appid, nom), ou None si aucun."""
    data = steam_get("ISteamUser/GetPlayerSummaries/v2/", steamids=STEAM_ID)
    players = data.get("response", {}).get("players", [])
    if not players:
        raise SteamError("STEAM_ID introuvable", kind="config")
    player = players[0]
    gameid = str(player.get("gameid", ""))
    if gameid.isdigit():
        # Un raccourci « jeu non-Steam » a un identifiant 64 bits, sans succès.
        appid = int(gameid)
        return (appid if appid < 2**32 else None), player.get("gameextrainfo", "")
    if player.get("communityvisibilitystate") != 3:
        raise SteamError("Profil Steam privé", kind="private")
    return None


def fetch_achievements(appid):
    """Succès du joueur : (nom du jeu, liste). La liste est vide si le jeu
    n'a pas de succès."""
    data = steam_get("ISteamUserStats/GetPlayerAchievements/v1/",
                     steamid=STEAM_ID, appid=appid, l=LANG)
    stats = data.get("playerstats", {})
    if not stats.get("success"):
        error = str(stats.get("error", "")).lower()
        if "not public" in error or "private" in error:
            raise SteamError("Statistiques de jeu privées", kind="private")
        if "does not have any stats" in error or "no stats" in error:
            return "", []
        raise SteamError("Succès indisponibles pour ce jeu")
    return stats.get("gameName", ""), stats.get("achievements") or []


_schemas = {}    # appid -> (instant du chargement, {nom API: infos})


def get_schema(appid):
    """Noms lisibles et icônes des succès, mis en cache par appid."""
    cached = _schemas.get(appid)
    if cached and time.time() - cached[0] < SCHEMA_TTL:
        return cached[1]
    try:
        data = steam_get("ISteamUserStats/GetSchemaForGame/v2/", appid=appid, l=LANG)
    except SteamError as exc:
        # Pas bloquant : on affiche sans icône et on réessaie au prochain tour.
        log.warning("Schéma du jeu %s indisponible : %s", appid, exc.message)
        return cached[1] if cached else {}
    items = data.get("game", {}).get("availableGameStats", {}).get("achievements", [])
    # La casse diffère parfois entre les deux API, d'où lower().
    schema = {str(item.get("name", "")).lower(): item for item in items}
    _schemas[appid] = (time.time(), schema)
    return schema


_owned = {"time": 0.0, "games": []}


def sort_key(name):
    """Tri alphabétique sans tenir compte des accents ni de la casse."""
    letters = unicodedata.normalize("NFD", name.lower())
    return "".join(c for c in letters if not unicodedata.combining(c))


def get_owned_games():
    """Jeux possédés, triés par nom, en cache quelques minutes."""
    if _owned["games"] and time.time() - _owned["time"] < GAMES_TTL:
        return _owned["games"]
    data = steam_get("IPlayerService/GetOwnedGames/v1/", steamid=STEAM_ID,
                     include_appinfo=1, include_played_free_games=1)
    response = data.get("response", {})
    if "games" not in response:
        raise SteamError("Liste de jeux vide ou privée : rendez « Détails des jeux » "
                         "public, ou saisissez l'AppID", kind="private")
    games = [{"appid": g["appid"],
              "name": g.get("name") or f"AppID {g['appid']}",
              "hours": round(g.get("playtime_forever", 0) / 60)}
             for g in response["games"]]
    games.sort(key=lambda g: sort_key(g["name"]))
    _owned.update(time=time.time(), games=games)
    return games


# =============================================================================
# Mise en forme
# =============================================================================
def format_date(timestamp):
    """Timestamp Steam (UTC) -> heure locale, ex. « 22/12/2026 à 15:42 »."""
    if not timestamp:    # certains très vieux succès n'ont pas de date
        return "Date inconnue"
    moment = datetime.fromtimestamp(timestamp)
    return f"{moment:%d/%m/%Y} à {moment:%H:%M}"


def describe(achievement, schema):
    """Succès brut + schéma -> données prêtes à afficher."""
    apiname = achievement["apiname"]
    info = schema.get(apiname.lower(), {})
    return {
        "name": info.get("displayName") or achievement.get("name") or apiname,
        "description": info.get("description") or achievement.get("description") or "",
        "icon": info.get("icon") or "",
        "unlocktime": achievement.get("unlocktime", 0),
        "date": format_date(achievement.get("unlocktime", 0)),
    }


def pick_name(appid, *candidates):
    """Premier nom exploitable. Steam renvoie parfois « ValveTestApp123 »."""
    for name in candidates:
        if name and not name.startswith("ValveTestApp"):
            return name
    for game in _owned["games"]:
        if game["appid"] == appid:
            return game["name"]
    return f"AppID {appid}"


# =============================================================================
# État partagé entre la surveillance (thread) et le serveur web
# =============================================================================
def make_snapshot(status, message="", hint="", game=None, **extra):
    """État affichable. status : ok, no_game, no_achievements, private, config,
    error ou starting. stale=True : dernières données connues, Steam injoignable."""
    snapshot = {"status": status, "message": message, "hint": hint, "game": game,
                "unlocked": 0, "total": 0, "percent": 0, "last": None, "stale": False}
    snapshot.update(extra)
    return snapshot


class Tracker:
    def __init__(self):
        self.lock = threading.Lock()
        self.wake = threading.Event()        # réveille la boucle sans attendre
        self.session = str(time.time())      # change à chaque démarrage
        self.mode = "auto"
        self.manual_appid = None
        self.selection = 0                   # +1 à chaque changement de réglage
        self.snapshot = make_snapshot("starting", "Connexion à Steam…")
        self.checked_at = ""
        self.seen = {}                       # appid -> succès déjà connus
        self.events = []                     # nouveaux succès à animer
        self.event_id = 0

    # --- Réglages ------------------------------------------------------------
    def select(self, mode, appid=None):
        with self.lock:
            if appid:
                self.manual_appid = appid
            elif mode == "manual" and not self.manual_appid and self.snapshot["game"]:
                # Passage en Manuel sans choix : on garde le jeu déjà affiché.
                self.manual_appid = self.snapshot["game"]["appid"]
            self.mode = mode
            self.selection += 1
        self.wake.set()

    def add_event(self, achievement, game_name):
        """À appeler avec le verrou."""
        self.event_id += 1
        self.events.append(dict(achievement, id=self.event_id, game=game_name))
        del self.events[:-MAX_EVENTS]

    def to_json(self):
        with self.lock:
            return dict(self.snapshot, session=self.session, mode=self.mode,
                        manual_appid=self.manual_appid, checked_at=self.checked_at,
                        events=list(self.events), last_event_id=self.event_id)

    # --- Surveillance ----------------------------------------------------------
    def poll(self):
        """Une vérification complète. Renvoie la pause demandée par Steam (0 sinon)."""
        with self.lock:
            selection, mode, appid = self.selection, self.mode, self.manual_appid
            previous = self.snapshot

        game, unlocked, schema, pause = None, None, {}, 0
        try:
            problem = config_problem()
            if problem:
                raise SteamError(problem, kind="config")

            running_name = ""
            if mode == "auto":
                running = fetch_current_game()
                appid, running_name = running if running else (None, "")
            if appid:
                game = {"appid": appid, "name": pick_name(appid, running_name)}
                api_name, achievements = fetch_achievements(appid)
                game["name"] = pick_name(appid, running_name, api_name)

            if not appid and running_name:
                snapshot = make_snapshot("no_achievements", running_name,
                                         "Jeu non-Steam : pas de succès à suivre")
            elif not appid and mode == "auto":
                snapshot = make_snapshot("no_game", "Aucun jeu lancé",
                                         "En attente d'une partie sur Steam")
            elif not appid:
                snapshot = make_snapshot("no_game", "Aucun jeu choisi",
                                         "Sélectionnez un jeu dans la page de contrôle")
            elif not achievements:
                snapshot = make_snapshot("no_achievements", game["name"],
                                         "Ce jeu n'a pas de succès Steam", game)
            else:
                # Ordre chronologique : le dernier débloqué est en fin de liste.
                unlocked = sorted((a for a in achievements if a.get("achieved")),
                                  key=lambda a: a.get("unlocktime", 0))
                schema = get_schema(appid)
                total = len(achievements)
                snapshot = make_snapshot(
                    "ok", game=game, unlocked=len(unlocked), total=total,
                    # Arrondi vers le bas : 100 % seulement quand tout est fait.
                    percent=len(unlocked) * 1000 // total / 10,
                    last=describe(unlocked[-1], schema) if unlocked else None)
        except SteamError as exc:
            log.warning("%s", exc.message)
            pause = exc.retry_after
            same_game = game is None or previous["game"] == game or (
                previous["game"] and previous["game"]["appid"] == game["appid"])
            if exc.kind == "network" and previous["status"] == "ok" and same_game:
                # Coupure passagère : on garde les dernières données à l'écran.
                snapshot = dict(previous, stale=True)
            else:
                hints = {"network": "Nouvel essai automatique",
                         "config": "Vérifiez la configuration en haut du script",
                         "private": "Rendez « Détails des jeux » public sur Steam"}
                status = "error" if exc.kind == "network" else exc.kind
                snapshot = make_snapshot(status, exc.message, hints[exc.kind], game)

        with self.lock:
            if selection != self.selection:
                return pause    # réglage modifié entre-temps : résultat périmé
            if unlocked is not None:
                self.detect_new(appid, unlocked, schema, snapshot["game"]["name"])
            self.snapshot = snapshot
            self.checked_at = f"{datetime.now():%H:%M:%S}"
        return pause

    def detect_new(self, appid, unlocked, schema, game_name):
        """Compare avec la vérification précédente. Le premier passage sur un jeu
        sert de référence, sans animation. À appeler avec le verrou."""
        known = self.seen.get(appid)
        self.seen[appid] = {a["apiname"] for a in unlocked}
        if known is None:
            return
        for achievement in unlocked:
            if achievement["apiname"] not in known:
                item = describe(achievement, schema)
                log.info("Nouveau succès : %s (%s)", item["name"], game_name)
                self.add_event(item, game_name)

    def run(self):
        """Boucle de fond : ne doit jamais s'arrêter."""
        while True:
            self.wake.clear()
            pause = 0
            try:
                pause = self.poll()
            except Exception:
                log.exception("Erreur inattendue pendant la vérification")
            if pause:
                time.sleep(pause)    # quota atteint : même un clic doit attendre
            else:
                self.wake.wait(max(5, CHECK_INTERVAL))


def config_problem():
    if not STEAM_API_KEY:
        return "STEAM_API_KEY manquante"
    if not (STEAM_ID.isdigit() and len(STEAM_ID) == 17):
        return "STEAM_ID invalide (17 chiffres)"
    return ""


# =============================================================================
# Serveur web
# =============================================================================
app = Flask(__name__)
tracker = Tracker()


@app.get("/")
def overlay_page():
    return Response(OVERLAY_HTML, mimetype="text/html")


@app.get("/control")
def control_page():
    return Response(CONTROL_HTML, mimetype="text/html")


@app.get("/api/data")
def api_data():
    reply = jsonify(tracker.to_json())
    reply.headers["Cache-Control"] = "no-store"
    return reply


@app.get("/api/games")
def api_games():
    problem = config_problem()
    if problem:
        return jsonify(error=problem), 400
    try:
        return jsonify(games=get_owned_games())
    except SteamError as exc:
        return jsonify(error=exc.message), 502


# Les deux routes POST exigent du JSON (get_json) : un autre site web ouvert
# dans le navigateur ne peut donc pas les déclencher à votre insu.
@app.post("/api/control")
def api_control():
    body = request.get_json()
    if not isinstance(body, dict) or body.get("mode") not in ("auto", "manual"):
        return jsonify(error="Mode invalide"), 400
    appid = body.get("appid")
    if appid is not None and (type(appid) is not int or not 0 < appid < 2**32):
        return jsonify(error="AppID invalide"), 400
    tracker.select(body["mode"], appid)
    return jsonify(ok=True)


@app.post("/api/test")
def api_test():
    """Rejoue l'animation dans l'overlay, sans toucher aux vraies données."""
    request.get_json()
    with tracker.lock:
        sample = tracker.snapshot["last"] or {
            "name": "Succès de démonstration", "icon": "",
            "description": "Voici ce que verront vos spectateurs",
            "date": format_date(time.time())}
        game = tracker.snapshot["game"]
        tracker.add_event(sample, game["name"] if game else "")
    return jsonify(ok=True)


# =============================================================================
# Page overlay (source Navigateur OBS)
# =============================================================================
OVERLAY_HTML = r"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<title>Overlay succès Steam</title>
<style>
  /* Couleurs modifiables ici, ou dans le « CSS personnalisé » de la source OBS */
  :root {
    --fond: rgba(20, 23, 28, .90);
    --texte: #f4f1ea;
    --discret: #b3b8c0;
    --rail: rgba(255, 255, 255, .14);
    --accent: #ffc247;
    --alerte: #ff7a59;
  }
  * { box-sizing: border-box; margin: 0; }
  html, body { background: transparent; overflow: hidden; }
  body { font: 14px/1.3 "Segoe UI", system-ui, -apple-system, "Helvetica Neue", Arial, sans-serif;
         color: var(--texte); }
  [hidden] { display: none !important; }

  #card { position: relative; width: 338px; height: 178px; margin: 6px; overflow: hidden;
          border-radius: 12px; background: var(--fond);
          box-shadow: 0 0 0 1px rgba(255, 255, 255, .09); transition: box-shadow .5s; }
  #card.celebrate, #card.complete { box-shadow: 0 0 0 2px var(--accent); }

  .layer { position: absolute; inset: 0; padding: 13px 15px;
           transition: opacity .45s, transform .55s cubic-bezier(.2, .8, .2, 1); }
  .ellipsis { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .clamp { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }

  /* --- Affichage compact --- */
  .top { display: flex; align-items: baseline; justify-content: space-between; height: 28px; }
  #game { font-size: 16px; font-weight: 600; }
  #count { color: var(--discret); font-variant-numeric: tabular-nums; }
  #percent { font-size: 25px; line-height: 28px; font-weight: 700; font-variant-numeric: tabular-nums; }
  #rail { height: 8px; margin: 7px 0 11px; border-radius: 4px; background: var(--rail); overflow: hidden; }
  #bar { width: 0; height: 100%; border-radius: 4px; background: var(--accent);
         transition: width 1.4s cubic-bezier(.2, .8, .2, 1); }
  .last { display: flex; align-items: center; gap: 12px; height: 72px; }
  .last > div:last-child { min-width: 0; }
  .label { font-size: 12px; color: var(--discret); }
  #last-name { font-size: 15px; line-height: 1.2; font-weight: 600; }
  #last-date { font-size: 13px; margin-top: 2px; color: var(--accent); font-variant-numeric: tabular-nums; }

  /* Icône : le trophée dessiné reste visible si l'image manque */
  .icon { flex: none; width: 60px; height: 60px; border-radius: 7px; overflow: hidden;
          background: var(--rail) center/55% no-repeat url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23b3b8c0' stroke-width='1.6' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M7 4h10v6a5 5 0 0 1-10 0zM7 6H4v1a3 3 0 0 0 3 3M17 6h3v1a3 3 0 0 1-3 3M12 15v4M8 20h8'/%3E%3C/svg%3E"); }
  .icon img { display: block; width: 100%; height: 100%; object-fit: cover; }

  /* --- Messages (aucun jeu, profil privé...) --- */
  #message { display: flex; flex-direction: column; justify-content: center; gap: 3px; }
  #message-title { font-size: 18px; font-weight: 600; }
  #message-hint { color: var(--discret); }

  /* --- Nouveau succès --- */
  #unlock { display: flex; align-items: center; gap: 15px; opacity: 0; transform: translateY(100%); }
  #unlock > div:last-child { min-width: 0; }
  #unlock .icon { width: 92px; height: 92px; border-radius: 10px; }
  #unlock .label { font-size: 13px; font-weight: 600; color: var(--accent); }
  #unlock-name { font-size: 19px; line-height: 1.2; font-weight: 700; margin: 2px 0 3px; }
  #unlock-desc { font-size: 13px; color: var(--discret); }
  #unlock-date { font-size: 13px; margin-top: 4px; font-variant-numeric: tabular-nums; }
  .celebrate #compact, .celebrate #message { opacity: 0; transform: translateY(-40%); }
  .celebrate #unlock { opacity: 1; transform: none; }
  .celebrate #unlock .icon { animation: pop .8s .15s cubic-bezier(.2, 1.5, .4, 1) backwards; }
  .celebrate::after { content: ""; position: absolute; inset: 0; transform: translateX(-100%);
          background: linear-gradient(105deg, transparent 35%, rgba(255, 226, 160, .38) 50%, transparent 65%);
          animation: sweep 1.2s .35s ease-out; }
  @keyframes pop { from { transform: scale(.4) rotate(-14deg); opacity: 0; } }
  @keyframes sweep { to { transform: translateX(100%); } }

  /* Point orange : données non actualisées (Steam ou programme injoignable) */
  #offline { position: absolute; top: 6px; right: 6px; width: 7px; height: 7px;
             border-radius: 50%; background: var(--alerte); }
</style>
</head>
<body>
<div id="card">
  <div id="compact" class="layer" hidden>
    <div id="game" class="ellipsis"></div>
    <div class="top"><div id="count"></div><div id="percent"></div></div>
    <div id="rail"><div id="bar"></div></div>
    <div class="last">
      <div class="icon"><img id="last-icon" alt="" hidden></div>
      <div>
        <div class="label" id="last-label">Dernier succès</div>
        <div id="last-name" class="clamp"></div>
        <div id="last-date"></div>
      </div>
    </div>
  </div>
  <div id="message" class="layer">
    <div id="message-title" class="clamp">Connexion…</div>
    <div id="message-hint" class="clamp"></div>
  </div>
  <div id="unlock" class="layer">
    <div class="icon"><img id="unlock-icon" alt="" hidden></div>
    <div>
      <div class="label">Succès débloqué</div>
      <div id="unlock-name" class="clamp"></div>
      <div id="unlock-desc" class="clamp"></div>
      <div id="unlock-date"></div>
    </div>
  </div>
  <div id="offline" hidden></div>
</div>

<script>
const REFRESH = 2000;       // lecture de /api/data (local : aucun appel à Steam)
const HIGHLIGHT = 9000;     // durée de la mise en avant d'un nouveau succès
const GAP = 700;            // respiration entre deux mises en avant
const MAX_QUEUE = 5;        // au-delà, seuls les plus récents sont animés

const $ = id => document.getElementById(id);
let session = null, lastEvent = 0, queue = [], playing = false;

function setIcon(img, url) {
  if (img.dataset.url === url) return;
  img.dataset.url = url;
  img.hidden = true;
  if (!url) { img.removeAttribute('src'); return; }
  img.onload = () => { img.hidden = false; };
  img.onerror = () => { img.hidden = true; img.dataset.url = ''; };
  img.src = url;
}

function render(d) {
  const ok = d.status === 'ok';
  $('compact').hidden = !ok;
  $('message').hidden = ok;
  $('offline').hidden = !d.stale;
  $('card').classList.toggle('complete', ok && d.unlocked === d.total);
  if (!ok) {
    $('message-title').textContent = d.message;
    $('message-hint').textContent = d.hint;
    return;
  }
  $('game').textContent = d.game.name;
  $('count').textContent = `${d.unlocked} / ${d.total} succès`;
  $('percent').textContent = d.percent.toLocaleString('fr-FR') + '\u00a0%';
  // Une frame d'attente pour que la barre s'anime aussi au premier affichage.
  requestAnimationFrame(() => { $('bar').style.width = d.percent + '%'; });
  $('last-label').hidden = !d.last;
  $('last-name').textContent = d.last ? d.last.name : "Aucun succès débloqué pour l'instant";
  $('last-date').textContent = d.last ? d.last.date : '';
  setIcon($('last-icon'), d.last ? d.last.icon : '');
}

function collectEvents(d) {
  if (session === null) {            // ouverture de la page : ne rien rejouer
    session = d.session; lastEvent = d.last_event_id; return;
  }
  if (session !== d.session) {       // le programme a redémarré
    session = d.session; lastEvent = 0;
  }
  queue = queue.concat(d.events.filter(e => e.id > lastEvent)).slice(-MAX_QUEUE);
  lastEvent = d.last_event_id;
  playNext();
}

function playNext() {
  if (playing || !queue.length) return;
  playing = true;
  const e = queue.shift();
  setIcon($('unlock-icon'), e.icon);
  $('unlock-name').textContent = e.name;
  $('unlock-desc').textContent = e.description;
  $('unlock-date').textContent = e.date;
  $('card').classList.add('celebrate');
  setTimeout(() => {
    $('card').classList.remove('celebrate');
    setTimeout(() => { playing = false; playNext(); }, GAP);
  }, HIGHLIGHT);
}

async function refresh() {
  try {
    const d = await (await fetch('/api/data', { cache: 'no-store' })).json();
    render(d);
    collectEvents(d);
  } catch (err) {
    $('offline').hidden = false;     // programme arrêté : on garde l'affichage
  }
  setTimeout(refresh, REFRESH);
}
refresh();
</script>
</body>
</html>
"""

# =============================================================================
# Page de contrôle
# =============================================================================
CONTROL_HTML = r"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Contrôle de l'overlay Steam</title>
<style>
  :root { --fond: #14171c; --bloc: #1d2128; --trait: #353b45; --texte: #f4f1ea;
          --discret: #b3b8c0; --accent: #ffc247; --alerte: #ff9a80; }
  * { box-sizing: border-box; margin: 0; }
  body { font: 16px/1.45 "Segoe UI", system-ui, -apple-system, "Helvetica Neue", Arial, sans-serif;
         background: var(--fond); color: var(--texte); padding: 32px 20px 48px; }
  main { max-width: 860px; margin: auto; display: grid; gap: 32px 40px;
         grid-template-columns: minmax(0, 1fr) 350px; align-items: start; }
  h1 { font-size: 24px; line-height: 1.2; grid-column: 1 / -1; }
  h2 { font-size: 16px; margin-bottom: 10px; }
  p { color: var(--discret); font-size: 14px; }
  section + section { margin-top: 28px; }
  button, input { font: inherit; color: inherit; border-radius: 8px; border: 1px solid var(--trait);
                  background: var(--bloc); padding: 10px 14px; }
  button { cursor: pointer; }
  button:hover { border-color: var(--discret); }
  :focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  input { width: 100%; }
  input::placeholder { color: #8d939d; }

  .modes { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .modes button { text-align: left; }
  .modes small { display: block; font-size: 13px; color: var(--discret); }
  button[aria-pressed=true] { border-color: var(--accent); box-shadow: inset 0 0 0 1px var(--accent); }

  #games { list-style: none; padding: 0; margin-top: 8px; height: 330px; overflow-y: auto;
           border: 1px solid var(--trait); border-radius: 8px; }
  #games button { width: 100%; display: flex; justify-content: space-between; gap: 12px; text-align: left;
                  border: 0; border-bottom: 1px solid var(--trait); border-radius: 0; background: none; }
  #games button:hover { background: var(--bloc); }
  #games button:focus-visible { outline-offset: -2px; }
  #games button[aria-pressed=true] { box-shadow: inset 3px 0 0 var(--accent); }
  #games span:last-child { flex: none; color: var(--discret); font-size: 13px; padding-top: 2px; }
  #games li.note { padding: 14px; color: var(--discret); font-size: 14px; }
  form { display: flex; gap: 8px; }
  form button { flex: none; }

  .preview { width: 350px; height: 190px; border-radius: 10px; overflow: hidden;
             background: repeating-conic-gradient(#3a414c 0 25%, #2c323b 0 50%) 0 0 / 20px 20px; }
  iframe { display: block; border: 0; width: 350px; height: 190px; }
  aside > * + * { margin-top: 12px; }
  #error { color: var(--alerte); font-size: 14px; margin-top: 8px; }
  #error:empty { display: none; }
  @media (max-width: 780px) { main { grid-template-columns: minmax(0, 1fr); } aside { order: -1; } }
</style>
</head>
<body>
<main>
  <h1>Overlay des succès Steam</h1>
  <div>
    <section>
      <h2>Jeu suivi</h2>
      <div class="modes">
        <button id="auto" type="button" aria-pressed="false">Auto<small>Le jeu lancé sur Steam</small></button>
        <button id="manual" type="button" aria-pressed="false">Manuel<small>Le jeu choisi ci-dessous</small></button>
      </div>
      <p id="error" role="alert"></p>
    </section>
    <section>
      <h2><label for="search">Mes jeux</label></h2>
      <input id="search" type="search" placeholder="Rechercher un jeu" autocomplete="off">
      <ul id="games"><li class="note">Chargement…</li></ul>
    </section>
    <section>
      <h2><label for="appid">AppID ou lien de la boutique Steam</label></h2>
      <form id="direct">
        <input id="appid" placeholder="Ex. 620" autocomplete="off">
        <button>Suivre ce jeu</button>
      </form>
    </section>
  </div>
  <aside>
    <h2>Aperçu en direct</h2>
    <div class="preview"><iframe src="/" title="Aperçu de l'overlay"></iframe></div>
    <button id="test" type="button">Tester l'animation</button>
    <p id="status" role="status"></p>
  </aside>
</main>

<script>
const $ = id => document.getElementById(id);
const MAX_ROWS = 100;
let games = [], state = null;

async function post(url, body) {
  $('error').textContent = '';
  try {
    const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                 body: JSON.stringify(body) });
    if (!r.ok) throw new Error((await r.json()).error);
    await refresh();
  } catch (err) {
    $('error').textContent = err instanceof TypeError ? 'Le programme ne répond pas.' : err.message;
  }
}
const follow = appid => post('/api/control', { mode: 'manual', appid });

function note(text) {
  const li = document.createElement('li');
  li.className = 'note';
  li.textContent = text;
  return li;
}

function drawGames() {
  const plain = s => s.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  const query = plain($('search').value.trim());
  const found = games.filter(g => plain(g.name).includes(query) || String(g.appid) === query);
  const rows = found.slice(0, MAX_ROWS).map(g => {
    const li = document.createElement('li'), b = document.createElement('button');
    const name = document.createElement('span'), hours = document.createElement('span');
    name.textContent = g.name;
    hours.textContent = g.hours ? g.hours + ' h' : '';
    b.type = 'button';
    b.dataset.appid = g.appid;
    b.append(name, hours);
    b.onclick = () => follow(g.appid);
    li.append(b);
    return li;
  });
  if (!rows.length) rows.push(note('Aucun jeu trouvé. Essayez avec son AppID ci-dessous.'));
  if (found.length > MAX_ROWS)
    rows.push(note(`${found.length - MAX_ROWS} autres jeux : précisez la recherche.`));
  $('games').replaceChildren(...rows);
  markSelected();
}

function markSelected() {
  if (!state) return;
  for (const b of $('games').querySelectorAll('button'))
    b.setAttribute('aria-pressed', state.mode === 'manual' && +b.dataset.appid === state.manual_appid);
}

async function loadGames() {
  try {
    const d = await (await fetch('/api/games')).json();
    if (d.error) { $('games').replaceChildren(note(d.error)); return; }
    games = d.games;
    drawGames();
  } catch (err) {
    $('games').replaceChildren(note('Le programme ne répond pas.'));
  }
}

async function refresh() {
  try {
    state = await (await fetch('/api/data', { cache: 'no-store' })).json();
    $('auto').setAttribute('aria-pressed', state.mode === 'auto');
    $('manual').setAttribute('aria-pressed', state.mode === 'manual');
    const what = state.status === 'ok'
      ? `${state.game.name} : ${state.unlocked} / ${state.total} succès`
      : [state.message, state.hint].filter(Boolean).join('. ');
    $('status').textContent = what
      + (state.stale ? '. Steam est injoignable, dernières données connues' : '')
      + (state.checked_at ? `. Dernière vérification à ${state.checked_at}.` : '');
    markSelected();
  } catch (err) {
    $('status').textContent = 'Le programme ne répond pas. Relancez-le puis rechargez cette page.';
  }
}

$('auto').onclick = () => post('/api/control', { mode: 'auto' });
$('manual').onclick = () => post('/api/control', { mode: 'manual' });
$('test').onclick = () => post('/api/test', {});
$('search').oninput = drawGames;
$('direct').onsubmit = e => {
  e.preventDefault();
  const text = $('appid').value.trim();
  const match = text.match(/\/app\/(\d+)/) || text.match(/^(\d+)$/);
  if (match) follow(+match[1]);
  else $('error').textContent = "Saisissez un AppID (des chiffres) ou un lien store.steampowered.com/app/…";
};
refresh();
loadGames();
setInterval(refresh, 2000);
</script>
</body>
</html>
"""


# =============================================================================
# Démarrage
# =============================================================================
def setup_logging():
    """Journal dans un fichier, car sans console (pythonw) rien ne s'affiche."""
    handlers = [RotatingFileHandler(Path(__file__).with_suffix(".log"), encoding="utf-8",
                                    maxBytes=500_000, backupCount=1)]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.ERROR)


def port_in_use():
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex((HOST, PORT)) == 0


def main():
    setup_logging()
    if port_in_use():
        log.error("Le port %s est déjà utilisé : le programme tourne déjà, ou un autre "
                  "logiciel l'occupe (sur macOS, le récepteur AirPlay prend le port 5000). "
                  "Changez PORT en haut du script.", PORT)
        sys.exit(1)
    if config_problem():
        log.warning("Configuration incomplète : %s", config_problem())
    server = make_server(HOST, PORT, app, threaded=True)
    threading.Thread(target=tracker.run, daemon=True).start()
    log.info("Overlay : http://localhost:%s   Contrôle : http://localhost:%s/control",
             PORT, PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Arrêt demandé")


if __name__ == "__main__":
    main()
