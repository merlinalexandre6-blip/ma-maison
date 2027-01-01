"""Ma Maison : serveur local qui parle à la Freebox, Philips Hue, TV Samsung et go2rtc."""
import asyncio, base64, collections, datetime as dt, hashlib, hmac, io, json, os, re, secrets, shutil, signal, socket, time, zipfile
from html import escape, unescape
from pathlib import Path
from urllib.parse import quote
import aiohttp
from aiohttp import web

HERE = Path(__file__).parent
DATA = Path(os.environ.get("DATA_DIR", "/data"))
CFG = DATA / "config.json"
PORT = int(os.environ.get("PORT", "8099"))
FBX = os.environ.get("FREEBOX_URL", "http://mafreebox.freebox.fr").rstrip("/")
NAME = "Ma Maison"
VERSION = (HERE / "VERSION").read_text().strip()
REPO = "merlinalexandre6-blip/ma-maison"
APPS = {"netflix": "3201907018807", "youtube": "111299001912", "prime": "3201910019365", "disney": "3201901017640"}
KEYS = {"KEY_POWER", "KEY_VOLUP", "KEY_VOLDOWN", "KEY_MUTE", "KEY_CHUP", "KEY_CHDOWN", "KEY_UP", "KEY_DOWN", "KEY_LEFT",
        "KEY_RIGHT", "KEY_ENTER", "KEY_RETURN", "KEY_HOME", "KEY_SOURCE", "KEY_PLAY", "KEY_PAUSE", "KEY_MENU"}


class Err(Exception):
    """Erreur lisible par l'utilisateur."""


class Store:
    def __init__(self):
        DATA.mkdir(parents=True, exist_ok=True)
        self.d = json.loads(CFG.read_text()) if CFG.exists() else {}

    def save(self):
        tmp = CFG.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.d, f, indent=1)
        os.replace(tmp, CFG)


store = Store()
cfg = store.d
S = {}            # session HTTP partagée
cache = {}        # clé -> (heure, valeur)


async def req(method, url, timeout=5, **kw):
    try:
        async with S["http"].request(method, url, timeout=aiohttp.ClientTimeout(total=timeout), **kw) as r:
            return await r.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
        raise Err(f"Appareil injoignable ({type(e).__name__})") from e


async def cached(key, ttl, fn):
    hit = cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = await fn()
    cache[key] = (time.time(), val)
    return val


def check_host(h):
    h = str(h or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9.\-]{1,100}(:\d{1,5})?", h):
        raise Err("Adresse IP invalide")
    return h


# ---------------------------------------------------------------- Freebox
class Freebox:
    def __init__(self):
        self.base = self.token = None
        self.perms = {}
        self.lock = asyncio.Lock()

    async def root(self):
        if not self.base:
            v = await req("GET", FBX + "/api_version")
            self.base = f"{FBX}/api/v{int(float(v['api_version']))}/"
        return self.base

    async def pair(self):
        r = await req("POST", await self.root() + "login/authorize/", json={
            "app_id": "fr.local.mamaison", "app_name": NAME, "app_version": "1.0", "device_name": "NAS"})
        if not r.get("success"):
            raise Err(r.get("msg") or "La Freebox a refusé la demande")
        cfg["fbx_pending"] = {"token": r["result"]["app_token"], "track": r["result"]["track_id"]}
        store.save()

    async def pair_status(self):
        p = cfg.get("fbx_pending")
        if not p:
            return "granted" if cfg.get("fbx_token") else "none"
        r = await req("GET", await self.root() + f"login/authorize/{p['track']}")
        st = r["result"]["status"]
        if st == "granted":
            cfg["fbx_token"] = p["token"]
            self.token = None
        if st != "pending":
            cfg.pop("fbx_pending", None)
            store.save()
        return st

    async def login(self):
        r = await req("GET", await self.root() + "login/")
        pw = hmac.new(cfg["fbx_token"].encode(), r["result"]["challenge"].encode(), hashlib.sha1).hexdigest()
        r = await req("POST", self.base + "login/session/", json={"app_id": "fr.local.mamaison", "password": pw})
        if not r.get("success"):
            raise Err("Accès Freebox refusé : refais la connexion dans Réglages")
        self.token = r["result"]["session_token"]
        self.perms = r["result"].get("permissions", {})

    async def call(self, method, path, body=None):
        if not cfg.get("fbx_token"):
            raise Err("Freebox non connectée")
        for attempt in (0, 1):
            async with self.lock:
                if not self.token:
                    await self.login()
            tok = self.token
            r = await req(method, self.base + path, headers={"X-Fbx-App-Auth": tok}, **({"json": body} if body is not None else {}))
            if r.get("success"):
                return r.get("result")
            if r.get("error_code") in ("auth_required", "invalid_session") and not attempt:
                if self.token == tok:
                    self.token = None
                continue
            if r.get("error_code") == "insufficient_rights":
                raise Err("Droit manquant : Freebox OS > Paramètres > Gestion des accès > Applications > Ma Maison, "
                          "coche « Modification des réglages de la Freebox »")
            raise Err(r.get("msg") or "Erreur Freebox")

    async def info(self):
        sysd, con, wifi = await asyncio.gather(self.call("GET", "system/"), self.call("GET", "connection/"),
                                               self.call("GET", "wifi/config/"), return_exceptions=True)
        if isinstance(con, Exception):
            raise con if isinstance(con, Err) else Err("Erreur Freebox")
        sysd = {} if isinstance(sysd, Exception) else sysd
        wifi = {} if isinstance(wifi, Exception) else wifi
        mi = sysd.get("model_info") or {}
        return {"model": mi.get("pretty_name") or "Freebox", "firmware": sysd.get("firmware_version"),
                "uptime": sysd.get("uptime_val"), "serial": sysd.get("serial"), "mac": sysd.get("mac"),
                "sensors": [{"name": s.get("name"), "value": s.get("value")} for s in sysd.get("sensors") or []],
                "fans": [{"name": s.get("name"), "value": s.get("value")} for s in sysd.get("fans") or []],
                "state": con.get("state"), "media": con.get("media"), "ipv4": con.get("ipv4"), "ipv6": con.get("ipv6"),
                "rate_down": con.get("rate_down"), "rate_up": con.get("rate_up"),
                "bytes_down": con.get("bytes_down"), "bytes_up": con.get("bytes_up"),
                "bandwidth_down": con.get("bandwidth_down"), "bandwidth_up": con.get("bandwidth_up"),
                "wifi": wifi.get("enabled"), "can_edit": bool(self.perms.get("settings"))}

    async def hosts(self):
        out = []
        for h in await self.call("GET", "lan/browser/pub/") or []:
            ips = h.get("l3connectivities") or []
            ips = sorted(ips, key=lambda a: (not a.get("active"), -(a.get("last_activity") or 0)))
            ap = h.get("access_point") or {}
            wi = ap.get("wifi_information") or {}
            out.append({"id": h.get("id"), "name": h.get("primary_name") or "Sans nom", "type": h.get("host_type"),
                        "active": bool(h.get("active")), "reachable": bool(h.get("reachable")),
                        "vendor": h.get("vendor_name"), "mac": (h.get("l2ident") or {}).get("id"),
                        "ipv4": next((a["addr"] for a in ips if a.get("af") == "ipv4"), None),
                        "ipv6": [a["addr"] for a in ips if a.get("af") == "ipv6" and a.get("active")],
                        "first_seen": h.get("first_activity"), "last_seen": h.get("last_time_reachable") or h.get("last_activity"),
                        "link": ap.get("connectivity_type"), "ssid": wi.get("ssid"), "band": wi.get("band"),
                        "signal": wi.get("signal"), "rx": ap.get("rx_rate"), "tx": ap.get("tx_rate"),
                        "names": sorted({n.get("name") for n in h.get("names") or [] if n.get("name")})})
        return out


fbx = Freebox()


# ---------------------------------------------------------------- Philips Hue (pont)
async def hue_req(method, path, body=None, ip=None):
    ip = ip or cfg["hue"]["ip"]
    # Le pont utilise un certificat auto-signé : chiffré, mais non vérifiable par une autorité publique.
    try:
        r = await req(method, f"https://{ip}/api{path}", json=body, ssl=False)
    except Err:
        r = await req(method, f"http://{ip}/api{path}", json=body)
    if isinstance(r, list):
        for x in r:
            if "error" in x:
                if x["error"].get("type") == 101:
                    raise Err("Appuie sur le bouton rond du pont Hue, puis réessaie dans les 30 secondes")
                raise Err("Hue : " + x["error"].get("description", "erreur"))
    return r


async def hue_pair(ip):
    r = await hue_req("POST", "", {"devicetype": "ma_maison#nas"}, ip)
    cfg["hue"] = {"ip": ip, "user": r[0]["success"]["username"]}
    store.save()


async def hue_state():
    u = cfg["hue"]["user"]
    lights, groups, scenes = await asyncio.gather(hue_req("GET", f"/{u}/lights"), hue_req("GET", f"/{u}/groups"),
                                                  cached("scenes", 300, lambda: hue_req("GET", f"/{u}/scenes")), return_exceptions=True)
    for x in (lights, groups):
        if isinstance(x, Exception):
            raise x
    scenes = {} if isinstance(scenes, Exception) or not isinstance(scenes, dict) else scenes
    ls = []
    for i, l in lights.items():
        st = l.get("state", {})
        ct = ((l.get("capabilities") or {}).get("control") or {}).get("ct") or {}
        ls.append({"id": i, "name": l.get("name"), "on": st.get("on"), "bri": st.get("bri"), "ct": st.get("ct"),
                   "hue": st.get("hue"), "sat": st.get("sat"), "xy": st.get("xy"), "mode": st.get("colormode"), "color": "xy" in st or "hue" in st,
                   "ctmin": ct.get("min", 153), "ctmax": min(ct.get("max", 500), 500), "reachable": st.get("reachable"),
                   "model": l.get("productname") or l.get("modelid"), "maker": l.get("manufacturername"),
                   "firmware": l.get("swversion"), "uid": l.get("uniqueid")})
    rooms = [{"id": i, "name": g.get("name"), "lights": g.get("lights", []),
              "scenes": sorted(({"id": k, "name": x.get("name")} for k, x in scenes.items() if x.get("group") == i), key=lambda x: str(x["name"]))}
             for i, g in groups.items() if g.get("type") in ("Room", "Zone")]
    return {"lights": ls, "rooms": rooms}


# ---------------------------------------------------------------- TV Samsung
class TV:
    def __init__(self):
        self.ws = None
        self.lock = asyncio.Lock()

    async def info(self):
        ip = cfg["tv"]["ip"]
        try:
            r = await req("GET", f"http://{ip}:8001/api/v2/", timeout=2)
        except Err:
            return {"on": False, "name": cfg["tv"].get("name", "TV Samsung"), "ip": ip, "mac": cfg["tv"].get("mac"),
                    "paired": bool(cfg["tv"].get("token"))}
        d = r.get("device", {})
        if d.get("wifiMac") and d["wifiMac"] != cfg["tv"].get("mac"):
            cfg["tv"]["mac"] = d["wifiMac"]
            cfg["tv"]["name"] = d.get("name") or "TV Samsung"
            store.save()
        return {"on": d.get("PowerState", "on") == "on", "name": d.get("name"), "model": d.get("modelName"), "ip": ip,
                "mac": d.get("wifiMac"), "os": d.get("OS"), "resolution": d.get("resolution"),
                "network": d.get("networkType"), "firmware": d.get("firmwareVersion"), "paired": bool(cfg["tv"].get("token"))}

    async def connect(self, wait=6):
        if self.ws is not None and not self.ws.closed:
            return
        t = cfg["tv"]
        url = f"wss://{t['ip']}:8002/api/v2/channels/samsung.remote.control?name={quote(base64.b64encode(NAME.encode()).decode())}"
        if t.get("token"):
            url += "&token=" + quote(t["token"])
        try:
            ws = await S["http"].ws_connect(url, ssl=False, timeout=aiohttp.ClientWSTimeout(ws_close=3))
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise Err("La télé ne répond pas. Est-elle allumée ?") from e
        try:
            async with asyncio.timeout(wait):
                async for m in ws:
                    if m.type != aiohttp.WSMsgType.TEXT:
                        continue
                    ev = json.loads(m.data)
                    if ev.get("event") == "ms.channel.connect":
                        tok = (ev.get("data") or {}).get("token")
                        if tok and str(tok) != t.get("token"):
                            t["token"] = str(tok)
                            store.save()
                        self.ws = ws
                        asyncio.create_task(self.drain(ws))
                        return
                    if ev.get("event") in ("ms.channel.unauthorized", "ms.channel.timeOut"):
                        break
        except TimeoutError:
            pass
        await ws.close()
        raise Err("Accepte « Ma Maison » sur l'écran de la télé, puis réessaie")

    @staticmethod
    async def drain(ws):
        async for _ in ws:      # lit les messages pour que la connexion reste saine
            pass

    async def key(self, k):
        async with self.lock:
            for attempt in (0, 1):
                await self.connect()
                try:
                    await self.ws.send_json({"method": "ms.remote.control", "params": {
                        "Cmd": "Click", "DataOfCmd": k, "Option": "false", "TypeOfRemote": "SendRemoteKey"}})
                    return
                except (ConnectionError, aiohttp.ClientError):
                    self.ws = None
                    if attempt:
                        raise Err("Connexion à la télé perdue")


tv = TV()


def wol(mac):
    raw = bytes.fromhex(re.sub(r"[^0-9a-fA-F]", "", mac or ""))
    if len(raw) != 6:
        raise Err("Adresse MAC inconnue")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(3):
            s.sendto(b"\xff" * 6 + raw * 16, ("255.255.255.255", 9))


# ---------------------------------------------------------------- Caméras (go2rtc)
async def cams():
    r = await req("GET", cfg["go2rtc"] + "/api/streams", timeout=4)
    return sorted((r or {}).keys())


# ---------------------------------------------------------------- Météo (Open-Meteo, sans compte)
WX = os.environ.get("WEATHER_URL", "https://api.open-meteo.com").rstrip("/")


async def weather():
    c = cfg["city"]
    # « best match » : modèles AROME et ARPEGE de Météo-France en France, puis modèles mondiaux pour la suite.
    r = await req("GET", WX + "/v1/forecast", timeout=10, params={
        "latitude": c["lat"], "longitude": c["lon"], "timezone": "auto", "forecast_days": 7,
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,wind_gusts_10m,weather_code,is_day",
        "hourly": "temperature_2m,precipitation_probability,weather_code,is_day",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,precipitation_sum,sunrise,sunset,uv_index_max"})
    if "current" not in r:
        raise Err("Météo indisponible")
    n, h, d = r["current"], r["hourly"], r["daily"]
    start = next((i for i, t in enumerate(h["time"]) if t[:13] > n["time"][:13]), 0)
    hours = [{"time": h["time"][i][11:13], "temp": h["temperature_2m"][i], "rain": h["precipitation_probability"][i],
              "code": h["weather_code"][i], "day": h["is_day"][i]} for i in range(start, min(start + 24, len(h["time"])))]
    days = [{"date": d["time"][i], "code": d["weather_code"][i], "max": d["temperature_2m_max"][i], "min": d["temperature_2m_min"][i],
             "rain": d["precipitation_probability_max"][i], "mm": d["precipitation_sum"][i]} for i in range(len(d["time"]))]
    return {"city": c["name"], "temp": n["temperature_2m"], "feels": n["apparent_temperature"], "humidity": n["relative_humidity_2m"],
            "wind": n["wind_speed_10m"], "gusts": n["wind_gusts_10m"], "code": n["weather_code"], "day": n["is_day"],
            "max": days[0]["max"], "min": days[0]["min"], "uv": d["uv_index_max"][0], "sunrise": d["sunrise"][0][11:16],
            "sunset": d["sunset"][0][11:16], "hours": hours, "days": days}


# ---------------------------------------------------------------- Aspirateur Dreame (cloud Dreamehome)
# Interface non officielle : routes et numéros de propriétés relevés par les projets libres (licence MIT)
# Tasshack/dreame-vacuum et consolesplayingconsoles/dreamehome-client.
DREAME = os.environ.get("DREAME_URL", "https://eu.iot.dreame.tech:13267").rstrip("/")
D_CLIENT = "Basic ZHJlYW1lX2FwcHYxOkFQXmR2QHpAU1FZVnhOODg="      # identifiant public de l'application, commun à tous
D_SALT = "RAylYC%fmSKp7%Tq"

R_INFO = {"state": (2, 1), "error": (2, 2), "battery": (3, 1), "charging": (3, 2), "time": (4, 2), "area": (4, 3),
          "task": (4, 7), "station": (4, 25), "progress": (4, 63), "shortcuts": (4, 48), "empty": (15, 5), "mode_raw": (4, 23),
          "first": (12, 1), "total_time": (12, 2), "count": (12, 3), "total_area": (12, 4)}
FAST = ("state", "error", "battery", "charging", "time", "area", "task", "station", "progress", "empty")
# clé : (siid, piid, groupe, nom, type, valeurs)
R_SET = {
    "suction": (4, 4, "Nettoyage", "Puissance d'aspiration", "select", {0: "Silencieux", 1: "Standard", 2: "Fort", 3: "Turbo"}),
    "water": (4, 5, "Nettoyage", "Humidité de la serpillière", "select", {1: "Faible", 2: "Moyenne", 3: "Élevée"}),
    "resume": (4, 11, "Nettoyage", "Reprendre après la recharge", "bool", None),
    "obstacle": (4, 21, "Nettoyage", "Éviter les obstacles", "bool", None),
    "boost": (4, 12, "Tapis", "Aspiration renforcée sur les tapis", "bool", None),
    "carpet": (4, 28, "Tapis", "Sensibilité aux tapis", "select", {1: "Faible", 2: "Moyenne", 3: "Élevée"}),
    "dust": (15, 1, "Station", "Vidage automatique", "bool", None),
    "quietdry": (28, 27, "Station", "Séchage silencieux", "bool", None),
    "volume": (7, 1, "Son et sécurité", "Volume de la voix", "range", (0, 100)),
    "dnd": (5, 1, "Son et sécurité", "Ne pas déranger", "bool", None),
    "lock": (4, 27, "Son et sécurité", "Verrouillage enfant", "bool", None),
}
R_PARTS = {"main": (9, 2, "Brosse principale"), "side": (10, 2, "Brosse latérale"), "filter": (11, 1, "Filtre"),
           "sensor": (16, 1, "Capteurs à nettoyer"), "mop": (18, 1, "Serpillière"), "soap": (20, 1, "Détergent")}
R_ACT = {"start": (2, 1), "pause": (2, 2), "stop": (4, 2), "home": (3, 1), "find": (7, 1), "empty": (15, 1), "clear": (4, 3)}
R_STATION = {"wash": "2,1", "dry": "3,1", "drystop": "3,0"}


class Robot:
    def __init__(self):
        self.key, self.exp, self.n = None, 0, secrets.randbelow(10000)
        self.lock = asyncio.Lock()
        self.vals = {}
        self.full = 0

    async def post(self, path, body, form=False):
        h = {"Authorization": D_CLIENT, "Tenant-Id": (cfg.get("dreame") or {}).get("tenant", "000000"), "User-Agent": "MaMaison/" + VERSION,
             "Content-Type": "application/x-www-form-urlencoded" if form else "application/json"}
        if self.key and not form:
            h["Dreame-Auth"] = self.key
        try:
            async with S["http"].post(DREAME + path, data=body if form else json.dumps(body), headers=h,
                                      timeout=aiohttp.ClientTimeout(total=12)) as r:
                try:
                    return r.status, json.loads(await r.text())
                except ValueError:
                    return r.status, {}
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise Err("Le service Dreamehome ne répond pas") from e

    async def token(self, grant):
        st, d = await self.post("/dreame-auth/oauth/token", "platform=IOS&scope=all&grant_type=" + grant, form=True)
        if st == 200 and d.get("access_token"):
            self.key, self.exp = d["access_token"], time.time() + int(d.get("expires_in") or 3600) - 300
            c = cfg.setdefault("dreame", {})
            c["refresh"] = d.get("refresh_token") or c.get("refresh")
            c["tenant"] = d.get("tenant_id") or c.get("tenant", "000000")
            store.save()
            return
        if st in (400, 401, 403) and d:
            raise Err("Dreamehome refuse la connexion : " + str(d.get("error_description") or d.get("msg") or st)[:150])
        raise Err(f"Dreamehome refuse la connexion (code {st})")

    async def login(self, user, password):
        # Le mot de passe sert une seule fois et n'est jamais enregistré : on garde un jeton renouvelable.
        pw = hashlib.md5((password + D_SALT).encode()).hexdigest()
        await self.token("password&username=" + quote(user, safe="") + "&password=" + pw + "&type=account")
        r = await self.call("/dreame-user-iot/iotuserbind/device/listV2", {})
        bots = [d for d in ((r or {}).get("page") or {}).get("records") or [] if ".vacuum." in str(d.get("model"))]
        if not bots:
            cfg.pop("dreame", None)
            store.save()
            raise Err("Aucun aspirateur sur ce compte Dreamehome (région Europe)")
        d = bots[0]
        cfg["dreame"].update(did=str(d["did"]), model=d.get("model"), host=str(d.get("bindDomain") or "").split(".")[0],
                             name=d.get("customName") or (d.get("deviceInfo") or {}).get("displayName") or "Aspirateur",
                             firmware=d.get("ver"), mac=d.get("mac"))
        store.save()

    async def call(self, path, body):
        for attempt in (0, 1):
            async with self.lock:
                if not self.key or time.time() > self.exp:
                    await self.token("refresh_token&refresh_token=" + quote(cfg["dreame"]["refresh"], safe=""))
            tok = self.key
            st, d = await self.post(path, body)
            if st == 401 and not attempt:
                if self.key == tok:
                    self.key = None
                continue
            if st == 200 and d.get("code") == 0:
                return d.get("data")
            raise Err("L'aspirateur ne répond pas" + (f" ({str(d.get('msg'))[:80]})" if d.get("msg") else ""))

    async def send(self, method, params):
        c = cfg["dreame"]
        self.n += 1
        host = "-" + c["host"] if c.get("host") else ""
        r = await self.call(f"/dreame-iot-com{host}/device/sendCommand", {"did": c["did"], "id": self.n, "data": {
            "did": c["did"], "id": self.n, "method": method, "params": params}})
        if not r or "result" not in r:
            raise Err("L'aspirateur ne répond pas. Est-il allumé et connecté ?")
        return r["result"]

    async def read(self, ids):
        did = cfg["dreame"]["did"]
        for i in range(0, len(ids), 15):
            for x in await self.send("get_properties", [{"did": did, "siid": a, "piid": b} for a, b in ids[i:i + 15]]) or []:
                if x.get("code", 0) == 0 and x.get("value") is not None:
                    self.vals[(x["siid"], x["piid"])] = x["value"]
                else:
                    self.vals.pop((x.get("siid"), x.get("piid")), None)

    async def state(self):
        if time.time() - self.full > 120:
            await self.read(list(R_INFO.values()) + [v[:2] for v in R_SET.values()] + [v[:2] for v in R_PARTS.values()])
            self.full = time.time()
        else:
            await self.read([R_INFO[k] for k in FAST if R_INFO[k] in self.vals])
        v, c = self.vals, cfg["dreame"]
        out = {k: v.get(i) for k, i in R_INFO.items()}
        cuts = []
        try:
            for x in json.loads(out.pop("shortcuts") or "[]"):
                cuts.append({"id": int(x["id"]), "name": base64.b64decode(x["name"]).decode("utf-8", "replace")})
        except (ValueError, KeyError, TypeError):
            pass
        sets = []
        for k, (a, b, group, label, kind, opt) in R_SET.items():
            val = v.get((a, b))
            if val is None or (kind == "select" and val not in opt) or (kind == "bool" and val not in (0, 1)):
                continue
            sets.append({"key": k, "group": group, "label": label, "kind": kind, "value": int(val),
                         "options": list(opt.items()) if kind == "select" else opt})
        out.update(name=c.get("name"), model=c.get("model"), firmware=c.get("firmware"), mac=c.get("mac"), shortcuts=cuts, settings=sets,
                   parts=[{"key": k, "label": x[2], "left": v[x[:2]]} for k, x in R_PARTS.items() if x[:2] in v],
                   can_empty=(15, 1) in v or (15, 5) in v, can_wash=(4, 25) in v)
        return out

    async def action(self, siid, aiid, args=()):
        r = await self.send("action", {"did": cfg["dreame"]["did"], "siid": siid, "aiid": aiid, "in": list(args)})
        if isinstance(r, dict) and r.get("code", 0) != 0:
            raise Err(f"L'aspirateur a refusé la commande (code {r.get('code')})")

    async def do(self, b):
        w = b["do"]
        if w in R_ACT:
            await self.action(*R_ACT[w])
        elif w in R_STATION:
            await self.action(4, 4, [{"piid": 10, "value": R_STATION[w]}])
        elif w == "shortcut":
            await self.action(4, 1, [{"piid": 1, "value": 25}, {"piid": 10, "value": str(int(b["id"]))}])
        elif w == "reset":
            await self.action(R_PARTS[b["key"]][0], 1)
            self.full = 0
        elif w == "set":
            a, p, _, _, kind, opt = R_SET[b["key"]]
            val, cur = int(b["value"]), self.vals.get((a, p))
            if cur is None or (kind == "select" and val not in opt) or (kind == "bool" and val not in (0, 1)) or (kind == "range" and not opt[0] <= val <= opt[1]):
                raise Err("Réglage non disponible sur cet aspirateur")
            val = bool(val) if isinstance(cur, bool) else val
            r = await self.send("set_properties", [{"did": cfg["dreame"]["did"], "siid": a, "piid": p, "value": val}])
            if isinstance(r, list) and r and r[0].get("code", 0) != 0:
                raise Err("L'aspirateur a refusé ce réglage")
            self.vals[(a, p)] = val
        else:
            raise Err("Action inconnue")


robot = Robot()


# ---------------------------------------------------------------- Activité du NAS (lecture de /proc et /sys)
def rd(path, default=""):
    try:
        return Path(path).read_text().strip()
    except (OSError, UnicodeDecodeError):
        return default


class Nas:
    def __init__(self):
        self.prev, self.now = None, {}
        self.hist = collections.deque(maxlen=100)       # 5 minutes, une mesure toutes les 3 secondes
        self.cpu = next((x.split(":", 1)[1].strip() for x in rd("/proc/cpuinfo").splitlines() if x.startswith("model name")), "")

    def raw(self):
        c = [int(x) for x in rd("/proc/stat").splitlines()[0].split()[1:9]]
        rx = tx = 0
        for line in rd("/proc/net/dev").splitlines()[2:]:
            n, v = line.split(":", 1)
            if Path("/sys/class/net", n.strip(), "device").exists():
                v = v.split()
                rx, tx = rx + int(v[0]), tx + int(v[8])
        d = {}
        for line in rd("/proc/diskstats").splitlines():
            f = line.split()
            if re.fullmatch(r"[sv]d[a-z]+|nvme\d+n\d+|mmcblk\d+", f[2]):
                d[f[2]] = (int(f[5]) * 512, int(f[9]) * 512, int(f[12]))
        return {"t": time.monotonic(), "cpu": (sum(c), c[3] + c[4]), "rx": rx, "tx": tx, "disks": d}

    def temps(self):
        out = {}
        for h in Path("/sys/class/hwmon").glob("hwmon*"):
            v = rd(h / "temp1_input")
            if v.lstrip("-").isdigit():
                out.setdefault(rd(h / "name"), []).append((round(int(v) / 1000), h))
        return out

    def spaces(self):
        out, seen = [], set()
        for line in rd("/proc/self/mountinfo").splitlines():
            a, b = line.split(" - ", 1)
            path, dev = a.split()[4].replace("\\040", " "), b.split()[1]
            if (path == str(DATA) or path.startswith("/host/srv/")) and dev.startswith("/dev/") and dev not in seen:
                try:
                    v = os.statvfs(path)
                except OSError:
                    continue
                seen.add(dev)
                total = v.f_blocks * v.f_frsize
                if total:
                    out.append({"name": "Système" if path == str(DATA) else dev[5:], "total": total, "used": total - v.f_bfree * v.f_frsize})
        return out

    def sample(self):
        r, p = self.raw(), self.prev
        self.prev = r
        if not p:
            return
        dt = max(r["t"] - p["t"], .1)
        mem = {k: int(v.split()[0]) * 1024 for k, v in (x.split(":", 1) for x in rd("/proc/meminfo").splitlines())}
        busy = 100 * (1 - (r["cpu"][1] - p["cpu"][1]) / max(r["cpu"][0] - p["cpu"][0], 1))
        t = self.temps()
        cpu_t = next((t[n][0][0] for n in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "acpitz") if n in t), None)
        disks = []
        for n, (a, b, ms) in r["disks"].items():
            q = p["disks"].get(n)
            if q:
                disks.append({"name": n, "model": rd(f"/sys/block/{n}/device/model"), "size": int(rd(f"/sys/block/{n}/size", "0") or 0) * 512,
                              "read": max(0, a - q[0]) / dt, "write": max(0, b - q[1]) / dt, "busy": min(100, max(0, ms - q[2]) / dt / 10)})
        self.now = {"on": True, "name": socket.gethostname(), "cpu_name": self.cpu, "cpu": round(max(0, min(100, busy)), 1), "cpu_temp": cpu_t,
                    "load": " ".join(rd("/proc/loadavg").split()[:3]), "cores": os.cpu_count(), "ram_used": mem["MemTotal"] - mem.get("MemAvailable", 0),
                    "ram_total": mem["MemTotal"], "down": max(0, r["rx"] - p["rx"]) / dt, "up": max(0, r["tx"] - p["tx"]) / dt, "disks": disks,
                    "uptime": int(float(rd("/proc/uptime", "0").split()[0]))}
        self.hist.append([self.now["cpu"], round(100 * self.now["ram_used"] / mem["MemTotal"], 1)])

    async def loop(self):
        while True:
            try:
                self.sample()
            except (ValueError, IndexError, KeyError, OSError) as e:
                print("Mesure du NAS :", repr(e), flush=True)
                await asyncio.sleep(60)
            await asyncio.sleep(3)

    def view(self):
        return {**self.now, "spaces": self.spaces(), "hist": list(self.hist)} if self.now else None


nas = Nas()


# ---------------------------------------------------------------- Activité du PC (LibreHardwareMonitor, serveur web sur le PC)
def num(n):
    """Valeur d'un capteur, en unité de base : « 12,5 KB/s » devient 12800."""
    v = n.get("RawValue")
    if isinstance(v, (int, float)):
        return float(v)
    m = re.match(r"\s*(-?[\d\s.,\u202f\xa0]+)\s*([KMG]?B/s)?", str(n.get("Value") or ""))
    if not m:
        return None
    try:
        x = float(re.sub(r"[\s\u202f\xa0]", "", m[1]).replace(",", "."))
    except ValueError:
        return None
    return x * {"KB/s": 1024, "MB/s": 1024 ** 2, "GB/s": 1024 ** 3}.get(m[2], 1)


class PC:
    def __init__(self):
        self.hist = collections.deque(maxlen=100)
        self.last, self.val, self.lock = 0, None, asyncio.Lock()

    async def get(self, ttl):
        async with self.lock:
            if time.monotonic() - self.last > ttl or not self.val:
                try:
                    self.val = self.parse(await req("GET", f"http://{cfg['pc']}/data.json", timeout=2))
                    if ttl < 5:        # la courbe ne garde que les mesures rapprochées
                        self.hist.append([self.val["cpu"] or 0, self.val["gpu"] or 0])
                except Err:
                    self.val = {"on": False}
                    self.hist.clear()
                self.last = time.monotonic()
        return self.val

    @staticmethod
    def parse(tree):
        if not isinstance(tree, dict) or "Children" not in tree:
            raise Err("Réponse inattendue du PC")
        sens = []

        def walk(n, path):
            if n.get("SensorId"):
                v = num(n)
                if v is not None:
                    sens.append((n["SensorId"].lower(), str(n.get("Type", "")), str(n.get("Text", "")), v, path[-2] if len(path) > 1 else ""))
            for c in n.get("Children") or []:
                walk(c, path + [str(n.get("Text", ""))])
        walk(tree, [])

        def find(idp, typ, *names, first=False):
            pool = [x for x in sens if re.search(idp, x[0]) and x[1] == typ]
            for n in names:
                for x in pool:
                    if n.lower() == x[2].lower():
                        return x[3]
            return pool[0][3] if first and pool else None
        cpu = r"^/(amdcpu|intelcpu)/"
        gpu = next((g for g in (r"^/gpu-nvidia/", r"^/gpu-amd/", r"^/gpu-intel") if any(re.search(g, x[0]) for x in sens)), r"^/gpu")
        name = lambda p: next((x[4] for x in sens if re.search(p, x[0])), None)
        rate = lambda n: sum(x[3] for x in sens if x[0].startswith("/nic/") and x[1] == "Throughput" and x[2] == n)
        used, free = find(r"ram|memory", "Data", "Memory Used"), find(r"ram|memory", "Data", "Memory Available")
        disks = {}
        for i, typ, txt, v, hw in sens:
            m = re.match(r"^/(nvme|ssd|hdd|storage|ata)[^/]*/[^/]+", i)
            if m:
                d = disks.setdefault(m[0], {"name": hw})
                if typ == "Load" and txt == "Used Space":
                    d["used"] = v
                elif typ == "Temperature" and "temp" not in d:
                    d["temp"] = round(v)
        return {"on": True, "name": str((tree["Children"] or [{}])[0].get("Text", "PC")), "cpu_name": name(cpu), "gpu_name": name(gpu),
                "cpu": find(cpu, "Load", "CPU Total"), "cpu_temp": find(cpu, "Temperature", "Core (Tctl/Tdie)", "CPU Package", "Core (Tctl)", first=True),
                "cpu_power": find(cpu, "Power", "Package", "CPU Package"), "gpu": find(gpu, "Load", "GPU Core"),
                "gpu_temp": find(gpu, "Temperature", "GPU Core", first=True), "gpu_hot": find(gpu, "Temperature", "GPU Hot Spot"),
                "gpu_power": find(gpu, "Power", "GPU Package", first=True), "gpu_clock": find(gpu, "Clock", "GPU Core"),
                "vram_used": find(gpu, "SmallData", "GPU Memory Used"), "vram_total": find(gpu, "SmallData", "GPU Memory Total"),
                "ram_used": used * 1024 ** 3 if used is not None else None, "ram_total": (used + free) * 1024 ** 3 if used is not None and free is not None else None,
                "down": rate("Download Speed"), "up": rate("Upload Speed"), "disks": list(disks.values()),
                "fans": [{"name": x[2], "rpm": round(x[3])} for x in sens if x[1] == "Fan" and x[3] > 0]}


pc = PC()


# ---------------------------------------------------------------- Vidéothèque locale
MROOT = Path(os.environ.get("MEDIA_ROOT", "/host/srv"))
MDIR = DATA / "media"
VIDEO = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm", ".mpg", ".mpeg", ".wmv", ".flv"}
MIME = {".mkv": "video/x-matroska", ".mp4": "video/mp4", ".m4v": "video/mp4", ".avi": "video/x-msvideo", ".ts": "video/mp2t", ".m2ts": "video/mp2t", ".webm": "video/webm"}
JUNK = re.compile(r"(?i)[\s.\-_\[(]+(2160p|1080[pi]|720p|480p|4k|uhd|x26[45]|h\.?26[45]|hevc|avc|blu-?ray|bdrip|brrip|web-?(dl|rip)?|hdtv|dvdrip|hdrip|remux|multi|vff|vfq|vf2|vfi|vostfr|truefrench|french|subfrench|hdr(10)?|10bits?|dts|ac3|aac|ddp?5|proper|repack|hdlight)\b.*$")
EP = re.compile(r"(?i)\bS(\d{1,2})[ ._-]?E(\d{1,3})\b|\b(\d{1,2})x(\d{2,3})\b")


def nice_title(raw):
    t = JUNK.sub("", " " + raw)
    y = re.search(r"[\s.(\[]((?:19|20)\d\d)(?=[\s.)\]]|$)", t)
    if y and y.start() > 1:
        t = t[:y.start()]
    return re.sub(r"\s+", " ", re.sub(r"[._]+", " ", t)).strip(" -([") or raw, int(y[1]) if y and y.start() > 1 else None


async def run(*args, timeout=60):
    pr = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(pr.communicate(), timeout)
        return pr.returncode, out
    except (asyncio.TimeoutError, asyncio.CancelledError):
        pr.kill()
        raise


class Media:
    def __init__(self):
        self.items, self.ses, self.subs = {}, {}, {}
        self.scanning, self.todo = False, 0
        self.key = secrets.token_bytes(32)
        self.pfile = MDIR / "progress.json"
        try:
            self.prog = json.loads(self.pfile.read_text())
        except (OSError, ValueError):
            self.prog = {}

    def ready(self):
        return bool(shutil.which("ffmpeg")) and MROOT.is_dir()

    def safe(self, rel):
        p = (MROOT / str(rel).lstrip("/")).resolve()
        if p != MROOT.resolve() and MROOT.resolve() not in p.parents:
            raise Err("Dossier interdit")
        return p

    def walk(self, folders):
        out = {}
        for rel in folders:
            top = self.safe(rel)
            for d, dirs, files in os.walk(top):
                dirs[:] = [x for x in dirs if not x.startswith((".", "#", "@", "lost+found", "$"))]
                low = {f.lower(): f for f in files}
                for f in files:
                    stem, ext = os.path.splitext(f)
                    if ext.lower() not in VIDEO or f.startswith(".") or re.search(r"(?i)\b(sample|trailer|bande-annonce)\b", stem):
                        continue
                    path = os.path.join(d, f)
                    try:
                        st = os.stat(path)
                    except OSError:
                        continue
                    it = {"path": path, "size": st.st_size, "added": int(st.st_mtime)}
                    e = EP.search(stem)
                    if e:
                        it["s"], it["e"] = int(e[1] or e[3]), int(e[2] or e[4])
                        show = nice_title(stem[:e.start()])[0] if stem[:e.start()].strip(" ._-") else ""
                        parent = Path(d)
                        if re.match(r"(?i)^(saison|season|s)[ ._-]*\d+", parent.name):
                            parent = parent.parent
                        if not show or parent != top:
                            show = nice_title(parent.name)[0] if parent != top else show or parent.name
                        rest = nice_title(stem[e.end():])[0] if stem[e.end():].strip(" ._-") else ""
                        it["show"], it["title"] = show, rest if not JUNK.match(" " + rest) else ""
                    else:
                        it["title"], it["year"] = nice_title(stem)
                    it["art"] = next((os.path.join(d, low[n]) for n in (stem.lower() + ".jpg", stem.lower() + "-poster.jpg", "poster.jpg", "folder.jpg", "cover.jpg") if n in low), None)
                    it["srt"] = [os.path.join(d, x) for x in files if x.lower().endswith((".srt", ".vtt")) and x.startswith(stem)]
                    out[hashlib.sha1(path.encode("utf-8", "surrogateescape")).hexdigest()[:16]] = it
        return out

    async def scan(self):
        if self.scanning or not cfg.get("media") or not self.ready():
            return
        self.scanning = True
        try:
            new = await asyncio.to_thread(self.walk, cfg["media"])
            for i, it in new.items():
                if i in self.items:
                    it["info"] = self.items[i].get("info")
            self.items = new
            (MDIR / "thumb").mkdir(parents=True, exist_ok=True)
            todo = [i for i in new if not (MDIR / "thumb" / (i + ".jpg")).exists()]
            self.todo = len(todo)
            for i in todo:      # une vignette à la fois et en priorité basse : le NAS reste disponible
                try:
                    dur = (await self.probe(i))["duration"]
                    out = MDIR / "thumb" / (i + ".jpg")
                    await run("nice", "-n", "19", "ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-ss", str(max(1, dur * .15) if dur > 8 else 0),
                              "-i", new[i]["path"], "-map", "0:V:0", "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "5", "-y", str(out))
                except (Err, asyncio.TimeoutError, OSError):
                    pass
                self.todo -= 1
        finally:
            self.scanning, self.todo = False, 0

    def get(self, i):
        it = self.items.get(str(i))
        if not it:
            raise Err("Vidéo introuvable")
        return it

    async def probe(self, i):
        it = self.get(i)
        if it.get("info"):
            return it["info"]
        try:
            code, out = await run("ffprobe", "-v", "error", "-show_entries", "format=duration,format_name:stream=index,codec_type,codec_name,pix_fmt,width,height,channels:stream_tags=language,title:stream_disposition=attached_pic,default,forced",
                                  "-of", "json", it["path"], timeout=40)
            d = json.loads(out or b"{}")
        except (asyncio.TimeoutError, ValueError) as e:
            raise Err("Vidéo illisible") from e
        st = d.get("streams") or []
        v = next((x for x in st if x["codec_type"] == "video" and not x.get("disposition", {}).get("attached_pic")), None)
        if code or not v:
            raise Err("Vidéo illisible")
        tag = lambda x: {"lang": (x.get("tags") or {}).get("language", ""), "title": (x.get("tags") or {}).get("title", "")}
        subs = [{"n": str(x["index"]), **tag(x), "forced": bool(x.get("disposition", {}).get("forced"))} for x in st
                if x["codec_type"] == "subtitle" and x.get("codec_name") in ("subrip", "ass", "ssa", "webvtt", "mov_text", "text")]
        subs += [{"n": f"x{k}", "lang": "", "title": Path(p).name[len(Path(it["path"]).stem):].strip(".") or "Fichier"} for k, p in enumerate(it["srt"])]
        it["info"] = {"duration": float(d.get("format", {}).get("duration") or 0), "format": d.get("format", {}).get("format_name", ""),
                      "v": {"i": v["index"], "codec": v.get("codec_name"), "pix": v.get("pix_fmt") or "", "w": v.get("width"), "h": v.get("height")},
                      "audio": [{"i": x["index"], "codec": x.get("codec_name"), "ch": x.get("channels"), **tag(x)} for x in st if x["codec_type"] == "audio"], "subs": subs}
        return it["info"]

    def listing(self):
        films, shows = [], {}
        for i, it in self.items.items():
            p = self.prog.get(i) or {}
            x = {"id": i, "title": it["title"], "added": it["added"], "pos": p.get("pos", 0), "dur": p.get("dur") or (it.get("info") or {}).get("duration") or 0, "seen": p.get("seen", False), "at": p.get("at", 0)}
            if "show" in it:
                x.update(s=it["s"], e=it["e"])
                shows.setdefault(it["show"].lower(), {"name": it["show"], "eps": []})["eps"].append(x)
            else:
                films.append({**x, "year": it.get("year")})
        for v in shows.values():
            v["eps"].sort(key=lambda x: (x["s"], x["e"]))
        return {"films": sorted(films, key=lambda x: x["title"].lower()), "shows": sorted(shows.values(), key=lambda x: x["name"].lower()),
                "scanning": self.scanning, "todo": self.todo, "ready": self.ready(), "folders": cfg.get("media") or [], "tv": bool(cfg.get("tv"))}

    def save(self, i, pos, dur):
        self.get(i)
        pos, dur = max(0.0, float(pos)), max(0.0, float(dur))
        seen = dur > 0 and pos > dur * .93
        self.prog[i] = {"pos": 0 if seen else round(pos), "dur": round(dur), "seen": seen or bool((self.prog.get(i) or {}).get("seen") and pos < 60), "at": int(time.time())}
        self.store()

    def store(self):
        MDIR.mkdir(parents=True, exist_ok=True)
        tmp = self.pfile.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.prog))
        os.replace(tmp, self.pfile)

    async def stop(self, sid):
        x = self.ses.pop(sid, None)
        if x:
            for sg in (signal.SIGCONT, signal.SIGKILL):
                try:
                    x["p"].send_signal(sg)
                except ProcessLookupError:
                    pass
            await x["p"].wait()
            shutil.rmtree(x["dir"], ignore_errors=True)

    async def play(self, b):
        """Lecture directe si l'appareil sait lire le fichier ; sinon simple changement d'emballage, et conversion en dernier recours."""
        i, inf, it = b["id"], await self.probe(b["id"]), self.get(b["id"])
        v, au = inf["v"], inf["audio"]
        ai = int(b.get("audio") if b.get("audio") is not None else (au[0]["i"] if au else -1))
        a = next((x for x in au if x["i"] == ai), None)
        okv = v["codec"] == "h264" and v["pix"] in ("yuv420p", "yuvj420p") or v["codec"] == "hevc" and bool(b.get("hevc"))
        common = {"info": inf, "audio": ai, "title": it["title"]}
        if b.get("old"):
            await self.stop(str(b["old"]))
        # La télé sait lire elle-même la plupart des fichiers, MKV et Dolby compris : aucun travail pour le NAS
        if b.get("tv") and not b.get("force") and v["codec"] in ("h264", "hevc", "vp9", "av1", "mpeg4", "mpeg2video") and re.search("mp4|matroska|mpegts|avi", inf["format"]) \
                and (not a or a is au[0] and a["codec"] in ("aac", "ac3", "eac3", "mp3", "mp2", "opus", "vorbis", "pcm_s16le")):
            return {**common, "mode": "direct", "url": "/api/media/file?id=" + i, "base": 0}
        if okv and "mp4" in inf["format"] and v["codec"] == "h264" and (not a or a["codec"] in ("aac", "mp3") and a is au[0]) and not b.get("force"):
            return {**common, "mode": "direct", "url": "/api/media/file?id=" + i, "base": 0}
        for sid in sorted(self.ses, key=lambda k: self.ses[k]["last"])[:-1]:
            await self.stop(sid)
        start = min(max(0.0, float(b.get("start") or 0)), max(0, inf["duration"] - 5))
        copy = okv and b.get("force") in (None, False, "copie")
        if copy and start:      # une copie démarre sur une image clé : on prend sa position exacte pour garder les sous-titres calés
            _, out = await run("ffprobe", "-v", "error", "-select_streams", str(v["i"]), "-show_entries", "packet=pts_time", "-of", "csv=p=0", "-read_intervals", f"{start}%+#1", it["path"], timeout=30)
            try:
                start = max(0.0, float(out.decode().split("\n")[0].strip(", ")))
            except ValueError:
                pass
        sid = secrets.token_hex(8)
        d = MDIR / "tmp" / sid
        d.mkdir(parents=True)
        cmd = ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{start:.3f}", "-i", it["path"], "-map", f"0:{v['i']}"]
        if copy:
            cmd += ["-c:v", "copy"] + (["-tag:v", "hvc1"] if v["codec"] == "hevc" else [])
        else:
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-maxrate", "6M", "-bufsize", "12M", "-pix_fmt", "yuv420p", "-vf", "scale=-2:'min(720,ih)'", "-force_key_frames", "expr:gte(t,n_forced*4)"]
        if a:
            cmd += ["-map", f"0:{ai}"] + (["-c:a", "copy"] if a["codec"] == "aac" and copy and not start else ["-c:a", "aac", "-ac", "2", "-b:a", "192k"])
        cmd += ["-sn", "-dn", "-map_chapters", "-1", "-max_muxing_queue_size", "4096", "-f", "hls", "-hls_time", "4", "-hls_list_size", "0", "-hls_playlist_type", "event",
                "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4", "-hls_segment_filename", str(d / "s%05d.m4s"), str(d / "index.m3u8")]
        p = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        self.ses[sid] = {"p": p, "dir": d, "last": time.monotonic(), "pos": 0.0, "halt": False, "cut": 0}
        for _ in range(150):
            if (d / "index.m3u8").exists():
                return {**common, "mode": "copie" if copy else "conversion", "sid": sid, "url": f"/api/media/hls/{sid}/index.m3u8", "base": start}
            if p.returncode not in (None, 0):
                break
            await asyncio.sleep(.2)
        await self.stop(sid)
        raise Err("Cette vidéo ne peut pas être lue")

    def throttle(self, x):
        """Garde environ 2 minutes d'avance, et efface ce qui est déjà vu : le disque ne se remplit pas."""
        try:
            durs = [float(l[8:].split(",")[0]) for l in (x["dir"] / "index.m3u8").read_text().splitlines() if l.startswith("#EXTINF:")]
        except (OSError, ValueError):
            return
        ahead, t = sum(durs) - x["pos"], 0.0
        for n, d in enumerate(durs):
            t += d
            if t > x["pos"] - 60:
                break
            if n >= x["cut"]:
                (x["dir"] / f"s{n:05d}.m4s").unlink(missing_ok=True)
                x["cut"] = n + 1
        if x["p"].returncode is None:
            want = ahead > 120 if not x["halt"] else ahead > 80
            if want != x["halt"]:
                try:
                    x["p"].send_signal(signal.SIGSTOP if want else signal.SIGCONT)
                    x["halt"] = want
                except ProcessLookupError:
                    pass

    async def loop(self):
        shutil.rmtree(MDIR / "tmp", ignore_errors=True)
        nxt = 0
        while True:
            try:
                for sid, x in list(self.ses.items()):
                    if time.monotonic() - x["last"] > 60:
                        await self.stop(sid)
                    else:
                        self.throttle(x)
                if time.monotonic() >= nxt and not self.scanning:
                    nxt = time.monotonic() + 1800
                    self.task = asyncio.create_task(self.scan())
            except Exception as e:      # la vidéothèque ne doit jamais arrêter le reste
                print("Vidéothèque :", repr(e), flush=True)
            await asyncio.sleep(2)

    async def sub(self, i, n, base):
        it, out = self.get(i), MDIR / "subs" / f"{i}-{re.sub('[^0-9x]', '', n)}.vtt"
        k = out.name
        if not out.exists():
            if k not in self.subs:
                if n.startswith("x"):
                    src = ["-i", it["srt"][int(n[1:])]]
                    raw = Path(src[1]).read_bytes()
                    try:
                        raw.decode("utf-8")
                    except UnicodeDecodeError:
                        src = ["-sub_charenc", "CP1252"] + src
                    mp = []
                else:
                    src, mp = ["-i", it["path"]], ["-map", f"0:{int(n)}"]
                out.parent.mkdir(parents=True, exist_ok=True)

                async def job():
                    tmp = out.with_suffix(".part")
                    try:
                        code, _ = await run("nice", "ffmpeg", "-nostdin", "-v", "error", *src, *mp, "-f", "webvtt", "-y", str(tmp), timeout=1200)
                        if not code:
                            tmp.rename(out)
                        return code
                    except (asyncio.TimeoutError, OSError):
                        return 1
                self.subs[k] = asyncio.create_task(job())
            t = self.subs[k]
            await asyncio.wait([t], timeout=3)
            if not t.done():
                return None
            self.subs.pop(k, None)
            if t.result():
                raise Err("Sous-titres illisibles")
        txt = out.read_text("utf-8", "replace")
        if not base:
            return txt

        def sec(x):
            q = [float(y) for y in x.split(":")]
            return sum(y * 60 ** k for k, y in enumerate(reversed(q)))

        def fmt(x):
            return f"{int(x // 3600):02d}:{int(x // 60 % 60):02d}:{x % 60:06.3f}"
        res = ["WEBVTT"]
        for bl in re.split(r"\n\s*\n", txt.replace("\r", ""))[1:]:
            g = re.search(r"([\d:.]+) --> ([\d:.]+)(.*)", bl)
            if g and sec(g[2]) > base:
                res.append(bl[:g.start()] + f"{fmt(max(0, sec(g[1]) - base))} --> {fmt(sec(g[2]) - base)}{g[3]}" + bl[g.end():])
        return "\n\n".join(res) + "\n"

    # Envoi vers la télé : la télé lit le fichier elle-même, par une adresse signée et limitée dans le temps
    def sign(self, i):
        t = int(time.time()) + 43200
        return f"{i}.{t}.{hmac.new(self.key, f'{i}.{t}'.encode(), hashlib.sha256).hexdigest()[:40]}"

    def check(self, tok):
        i, t, sg = tok.split(".")
        if int(t) < time.time() or not hmac.compare_digest(sg, hmac.new(self.key, f"{i}.{t}".encode(), hashlib.sha256).hexdigest()[:40]):
            raise Err("Lien expiré")
        return self.get(i)

    async def dlna(self, action, **args):
        ip = cfg["tv"]["ip"]
        base = f"http://{ip}:9197"
        url = S.get("dmr")
        try:
            if not url or not url.startswith(base):
                async with S["http"].get(base + "/dmr", timeout=aiohttp.ClientTimeout(total=5)) as r:
                    x = await r.text()
                g = re.search(r"<serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>.*?<controlURL>([^<]+)</controlURL>", x, re.S)
                if not g:
                    raise Err("La télé n'accepte pas la lecture à distance")
                url = S["dmr"] = base + "/" + unescape(g[1]).lstrip("/")
            body = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in {"InstanceID": 0, **args}.items())
            async with S["http"].post(url, data=f'<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><u:{action} xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">{body}</u:{action}></s:Body></s:Envelope>'.encode(),
                                      headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"urn:schemas-upnp-org:service:AVTransport:1#{action}"'}, timeout=aiohttp.ClientTimeout(total=12)) as r:
                t = await r.text()
                if r.status != 200:
                    g = re.search(r"<errorDescription>([^<]*)", t)
                    raise Err("La télé a refusé la vidéo" + (f" ({g[1][:80]})" if g else ""))
                return t
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise Err("La télé ne répond pas. Est-elle allumée ?") from e

    async def cast(self, i, start, host):
        it = self.get(i)
        ext = Path(it["path"]).suffix.lower()
        mime = MIME.get(ext, "video/mpeg")
        url = f"http://{host}/m/{self.sign(i)}/video{ext}"
        meta = (f'<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/"><item id="0" parentID="-1" restricted="1">'
                f'<dc:title>{escape(it["title"] or it.get("show", "Vidéo"))}</dc:title><upnp:class>object.item.videoItem</upnp:class><res protocolInfo="http-get:*:{mime}:DLNA.ORG_OP=01;DLNA.ORG_FLAGS=01700000000000000000000000000000" size="{it["size"]}">{escape(url)}</res></item></DIDL-Lite>')
        try:
            await self.dlna("Stop")
        except Err:
            pass
        await self.dlna("SetAVTransportURI", CurrentURI=url, CurrentURIMetaData=meta)
        await self.dlna("Play", Speed=1)
        if start and float(start) > 30:
            await asyncio.sleep(4)
            await self.dlna("Seek", Unit="REL_TIME", Target=time.strftime("%H:%M:%S", time.gmtime(float(start))))


media = Media()


# ---------------------------------------------------------------- Présence (téléphones vus par la Freebox)
class Home:
    """Arrivée : dès que le téléphone est vu. Départ : seulement après un délai, car un téléphone en veille quitte parfois le Wi-Fi."""

    def __init__(self):
        self.seen, self.start = {}, time.time()

    def conf(self):
        return cfg.get("home") or {}

    def view(self):
        st, c = cfg.get("home_state") or {}, self.conf()
        if not c.get("people"):
            return None
        return {"people": [{"name": p["name"], "home": bool((st.get(p["name"]) or {}).get("home")), "since": (st.get(p["name"]) or {}).get("since")} for p in c["people"]]}

    @staticmethod
    def dark(w):
        now = time.strftime("%H:%M")
        return now >= w["sunset"] or now < w["sunrise"] if w else now >= "17:30" or now < "08:00"

    async def step(self):
        c = self.conf()
        active = {h["id"] for h in await cached("hosts", 20, fbx.hosts) if h["active"]}
        st, now, delay = cfg.setdefault("home_state", {}), time.time(), 60 * int(c.get("delay", 15))
        names = [p["name"] for p in c["people"]]
        for n in [n for n in st if n not in names]:
            del st[n]
        before = any(st.get(n, {}).get("home") for n in names)
        known = all(n in st for n in names)
        moved = []
        for p in c["people"]:
            x = st.get(p["name"])
            if active & set(p["ids"]):
                self.seen[p["name"]] = now
                if not x or not x["home"]:
                    st[p["name"]] = {"home": True, "since": round(now)}
                    moved.append((p["name"], True)) if x else None
            elif not x:
                st[p["name"]] = {"home": False, "since": round(now)}
            elif x["home"] and now - self.seen.get(p["name"], self.start) > delay:
                last = len([n for n in names if st[n]["home"]]) == 1
                if last and cfg.get("tv") and (await cached("tv", 20, tv.info)).get("on"):
                    continue            # télé allumée : il y a sûrement quelqu'un
                st[p["name"]] = {"home": False, "since": round(self.seen.get(p["name"], now - delay))}
                moved.append((p["name"], False))
        if not moved:
            if not known:
                store.save()
            return
        store.save()
        after = any(st[n]["home"] for n in names)
        done = []
        if before and not after:
            if c.get("off", True) and cfg.get("hue"):
                await self.safe(hue_req("PUT", f"/{cfg['hue']['user']}/groups/0/action", {"on": False}))
                done.append("lampes éteintes")
            today = time.strftime("%Y-%m-%d")
            if c.get("robot") and (cfg.get("dreame") or {}).get("did") and 9 <= time.localtime().tm_hour < 19 and c.get("ran") != today:
                r = await self.safe(robot.state())
                if r and (r.get("battery") or 0) >= 50 and r.get("state") in (2, 6, 13) and await self.safe(robot.do({"do": "start"}), True):
                    c["ran"] = today
                    done.append("aspirateur lancé")
        if after and not before and c.get("on", True) and c.get("room") and cfg.get("hue"):
            w = await self.safe(cached("weather", 900, weather)) if cfg.get("city") else None
            if self.dark(w):
                await self.safe(hue_req("PUT", f"/{cfg['hue']['user']}/groups/{int(c['room'])}/action", {"on": True}))
                done.append("lumière allumée")
        cache.pop("hue", None)
        store.save()
        if alerts.on("home"):
            for n, here in moved:
                await self.safe(alerts.send(f"{n} est à la maison" if here else f"{n} est parti", (", ".join(done).capitalize() + ".") if done else ("Bienvenue !" if here else "La maison est vide." if not after else "Il reste quelqu'un."), "house" if here else "wave"))

    @staticmethod
    async def safe(job, flag=False):
        try:
            x = await job
            return True if flag else x
        except Err as e:
            print("Présence :", e, flush=True)

    async def loop(self):
        every = float(os.environ.get("HOME_EVERY", "30"))
        while True:
            await asyncio.sleep(every)
            if cfg.get("fbx_token") and self.conf().get("people"):
                try:
                    await self.step()
                except Err:
                    self.start = time.time()        # box injoignable : on n'en déduit aucun départ
                    self.seen = {}
                except Exception as e:
                    print("Présence :", repr(e), flush=True)


home = Home()


# ---------------------------------------------------------------- Mode film et réveil en douceur
async def hue_put(path, body):
    await hue_req("PUT", f"/{cfg['hue']['user']}/{path}", body)
    cache.pop("hue", None)


class Film:
    """Baisse les lampes allumées de la pièce pendant le film, et remet exactement les mêmes réglages ensuite."""

    def __init__(self):
        self.state, self.last, self.saved, self.put = "stop", 0, {}, {}
        self.lock, self.cast = asyncio.Lock(), False

    def conf(self):
        return {"on": False, "room": None, "level": 10, "night": True, "pause": True, **(cfg.get("film") or {})}

    async def lights(self):
        h = await hue_state()
        ids = next((x["lights"] for x in h["rooms"] if x["id"] == str(self.conf()["room"])), [])
        return {x["id"]: x for x in h["lights"] if x["id"] in ids and x["reachable"]}

    async def dim(self):
        lv = self.conf()["level"]
        for i, l in (await self.lights()).items():
            if i in self.put or not l["on"]:
                continue
            self.saved[i] = l
            if lv and l["bri"] is not None:
                b = max(1, min(l["bri"], round(lv * 2.54)))
                self.put[i] = {"on": True, "bri": b}
            else:
                self.put[i] = {"on": False}
            await hue_put(f"lights/{i}/state", {**self.put[i], "transitiontime": 20})

    async def back(self):
        now = await self.lights()
        for i, l in list(self.saved.items()):
            n, p = now.get(i), self.put.get(i, {})
            if n and n["on"] == p.get("on") and (not p.get("bri") or abs((n["bri"] or 0) - p["bri"]) <= 4):      # changée à la main entre-temps : on n'y touche pas
                b = {"on": True, "transitiontime": 20}
                if l["bri"] is not None:
                    b["bri"] = l["bri"]
                if l["mode"] == "xy" and l["xy"]:
                    b["xy"] = l["xy"]
                elif l["mode"] == "ct" and l["ct"]:
                    b["ct"] = l["ct"]
                await hue_put(f"lights/{i}/state", b)
        self.saved, self.put = {}, {}

    async def set(self, state, test=False):
        c = self.conf()
        self.last = time.monotonic()
        if not cfg.get("hue") or not c["room"] or not (c["on"] or test):
            return
        async with self.lock:
            if state == self.state:
                return
            old, self.state = self.state, state
            if state == "play":
                if old == "stop" and c["night"] and not test and not Home.dark(await Home.safe(cached("weather", 900, weather)) if cfg.get("city") else None):
                    self.state = "jour"         # en plein jour, on laisse les lampes tranquilles jusqu'à la fin
                    return
                await self.dim()
            elif state == "stop" or c["pause"]:
                await self.back()

    async def beat(self, state):
        self.last = time.monotonic()
        if self.state == "jour":
            if state == "stop":
                self.state = "stop"
            return
        await self.set(state)

    async def loop(self):
        while True:
            await asyncio.sleep(5)
            try:
                if self.cast and time.monotonic() - self.last > 8:
                    g = re.search(r"<CurrentTransportState>([A-Z_]+)", await media.dlna("GetTransportInfo"))
                    t = g[1] if g else "STOPPED"
                    if t in ("STOPPED", "NO_MEDIA_PRESENT"):
                        self.cast = False
                    await self.beat("play" if t in ("PLAYING", "TRANSITIONING") else "pause" if "PAUSED" in t else "stop")
                elif self.state != "stop" and time.monotonic() - self.last > 45:     # appli fermée ou télé éteinte en plein film
                    self.cast = False
                    await self.beat("stop")
            except Err:
                if self.cast and time.monotonic() - self.last > 45:
                    self.cast = False
            except Exception as e:
                print("Mode film :", repr(e), flush=True)


film = Film()


class Wake:
    """Lumière qui monte peu à peu avant l'heure choisie."""

    def __init__(self):
        self.lit, self.trial = {}, None

    def list(self):
        return cfg.get("wake") or []

    def next(self, a, now=None):
        now = now or dt.datetime.now()
        h, m = map(int, a["time"].split(":"))
        for k in range(8):
            d = now.date() + dt.timedelta(days=k)
            t = dt.datetime.combine(d, dt.time(h, m))
            if t > now and d.weekday() in a["days"] and str(d) != a.get("skip"):
                return t
        return None

    def view(self):
        t = sorted(x for x in (self.next(a) for a in self.list() if a["on"]) if x)
        return t[0].strftime("%Y-%m-%dT%H:%M") if t else None

    async def light(self, a, f, key, slow=30):
        """f va de 0 à 1 ; renvoie False si quelqu'un a éteint ou si la pièce était déjà allumée."""
        g = (await hue_req("GET", f"/{cfg['hue']['user']}/groups/{a['room']}"))
        on = bool((g.get("state") or {}).get("any_on"))
        if key not in self.lit:
            if on:
                return False
            self.lit[key] = True
            await hue_put(f"groups/{a['room']}/action", {"on": True, "bri": 1, "ct": 500, "transitiontime": 0})
            return True
        if not on:
            return False
        # l'œil perçoit la lumière de façon non linéaire : montée douce au début
        await hue_put(f"groups/{a['room']}/action", {"bri": max(1, round(2.54 * a["level"] * f ** 1.8)), "ct": round(500 - 200 * f), "transitiontime": slow * 10})
        return True

    async def hello(self, a):
        text = "Il est " + a["time"].replace(":", " h ") + "."
        if cfg.get("city"):
            w = await Home.safe(cached("weather", 900, weather))
            if w:
                rain = max((h["rain"] or 0 for h in w["hours"][:12]), default=0)
                text += f" {round(w['temp'])}° à {w['city']}, de {round(w['min'])}° à {round(w['max'])}° aujourd'hui" + (f", risque de pluie {rain} %." if rain >= 30 else ", pas de pluie prévue.")
        if (cfg.get("notif") or {}).get("topic"):
            await Home.safe(alerts.send("Bonjour !", text, "sunny", force=True))

    async def step(self):
        now, save = dt.datetime.now(), False
        v = home.view()
        empty = bool(v) and not any(p["home"] for p in v["people"])
        for a in self.list():
            if not a["on"]:
                continue
            t = self.next(a, now - dt.timedelta(seconds=90))
            if not t or a.get("done") == str(t):
                continue
            left = (t - now).total_seconds()
            if left > a["minutes"] * 60:
                continue
            if empty:
                a["done"], save = str(t), True
                continue
            if left <= 0:
                if a.get("weather", True):
                    await self.hello(a)
                a["done"], save = str(t), True
                self.lit.pop(a["id"], None)
            elif a.get("off") != str(t) and cfg.get("hue") and a.get("room"):
                if not await self.light(a, 1 - left / (a["minutes"] * 60), a["id"]):
                    a["off"], save = str(t), True       # éteinte à la main, ou déjà allumée : on n'insiste pas
        if save:
            store.save()

    async def demo(self, a):
        try:
            for k in range(13):
                if not await self.light(a, k / 12, "essai", 5):
                    break
                await asyncio.sleep(5 if k else 1)
        except Err as e:
            print("Essai du réveil :", e, flush=True)
        finally:
            self.lit.pop("essai", None)

    async def loop(self):
        while True:
            await asyncio.sleep(30)
            try:
                await self.step()
            except Err as e:
                print("Réveil :", e, flush=True)
            except Exception as e:
                print("Réveil :", repr(e), flush=True)


wake = Wake()


# ---------------------------------------------------------------- Notifications (ntfy)
NTFY = os.environ.get("NTFY_URL", "https://ntfy.sh").rstrip("/")
ALERTS = {"device": "Appareil inconnu sur le Wi-Fi", "robot": "Aspirateur : problème ou nettoyage fini", "disk": "Disque du NAS presque plein",
          "heat": "NAS trop chaud", "camera": "Caméra qui ne répond plus", "elec": "Grosse consommation électrique la veille", "update": "Ma Maison mise à jour", "home": "Arrivées et départs"}
QUIET = {"home"}        # coupées tant qu'on ne les demande pas
CLEANING = {1, 7, 9, 10, 11, 12, 20, 25, 27, 28, 37, 38, 97}


class Alerts:
    def __init__(self):
        self.hot, self.miss = 0, {}
        self.was, self.err, self.t = None, 0, {}

    def due(self, k, sec):
        if time.monotonic() - self.t.get(k, -1e9) < sec:
            return False
        self.t[k] = time.monotonic()
        return True

    def on(self, k):
        n = cfg.get("notif") or {}
        return bool(n.get("topic")) and n.get("on", {}).get(k, k not in QUIET)

    async def send(self, title, text, tag="house", urgent=False, force=False):
        n = cfg["notif"]
        h = time.localtime().tm_hour
        night = n.get("night", True) and (h >= 23 or h < 7) and not urgent and not force
        try:
            async with S["http"].post(NTFY, json={"topic": n["topic"], "title": title, "message": text, "tags": [tag], "priority": 2 if night else 4 if urgent else 3},
                                      timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status != 200:
                    raise Err(f"ntfy a refusé le message (code {r.status})")
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise Err("Le service ntfy ne répond pas") from e

    async def edge(self, key, bad, title, text, tag, back=None, urgent=False):
        """Prévient une seule fois quand le problème arrive, et une fois quand il disparaît si « back » est donné."""
        f = self.flags
        if bad and not f.get(key):
            await self.send(title, text, tag, urgent)
            f[key] = True
            store.save()
        elif not bad and f.get(key):
            if back:
                await self.send(back, "Tout est revenu à la normale.", "white_check_mark")
            f.pop(key)
            store.save()

    @property
    def flags(self):        # gardé sur le disque : un redémarrage ne répète pas les alertes
        return cfg["notif"].setdefault("flags", {})

    async def devices(self):
        hosts, n = await cached("hosts", 30, fbx.hosts), cfg["notif"]
        if not hosts:
            return
        if "known" not in n:        # première fois : tout ce qui est déjà passé sur la box est considéré comme connu
            n["known"] = [h["id"] for h in hosts]
            store.save()
            return
        known = set(n["known"])
        new = [h for h in hosts if h["id"] not in known]
        for h in [x for x in new if x["active"]][:5]:
            mac = re.sub(r"[^0-9a-fA-F]", "", h["mac"] or "00")
            private = len(mac) == 12 and int(mac[:2], 16) & 2
            about = ", ".join(x for x in (h["vendor"], h["ipv4"]) if x)
            await self.send("Nouvel appareil sur ton réseau", h["name"] + (f" ({about})" if about else "") + (
                ". Son adresse est privée : c'est peut-être un de tes téléphones qui en a changé." if private else "."), "eyes")
            n["known"].append(h["id"])
            store.save()

    async def robot(self):
        r = await cached("robot", 50, robot.state)
        err, st = r.get("error") or 0, r.get("state")
        if err > 0 and err != self.err:
            await self.send("L'aspirateur a besoin de toi", f"{r['name']} signale un problème (code {err}). Détails dans Ma Maison, écran Robot.", "warning", True)
        self.err = err
        if st in CLEANING:
            self.was = (r.get("area"), r.get("time"))
        elif self.was and st in (2, 6, 8, 13, 24) and not r.get("task") and err <= 0:
            a, t = r.get("area") or self.was[0], r.get("time") or self.was[1]
            self.was = None
            await self.send("Nettoyage terminé", f"{r['name']} a fini" + (f" : {a} m² en {t} min." if a and t else "."), "sparkles")

    async def cameras(self):
        for c in await cached("cams", 30, cams):
            try:
                async with S["http"].get(cfg["go2rtc"] + "/api/frame.jpeg", params={"src": c}, timeout=aiohttp.ClientTimeout(total=25)) as r:
                    ok = r.status == 200 and len(await r.read()) > 500
            except (aiohttp.ClientError, asyncio.TimeoutError):
                ok = False
            first = c not in self.miss
            self.miss[c] = 0 if ok else self.miss.get(c, 0) + 1
            if first and not ok:            # déjà muette au démarrage : on n'alerte que si elle a fonctionné une fois
                self.miss[c] = -10 ** 9
            await self.edge("cam:" + c, self.miss[c] >= 2, "Caméra muette", f"La caméra « {c} » ne répond plus depuis environ 10 minutes.", "movie_camera", f"La caméra « {c} » est revenue")

    async def step(self):
        n = cfg["notif"]
        if n.get("version") != VERSION:
            old, n["version"] = n.get("version"), VERSION
            store.save()
            if old and self.on("update"):
                await self.send("Ma Maison est à jour", f"Version {VERSION} installée.", "arrow_up")
        jobs = []
        if cfg.get("fbx_token") and self.on("device"):
            jobs.append(self.devices())
        if (cfg.get("dreame") or {}).get("did") and self.on("robot") and self.due("robot", 55 if self.was else 175):
            jobs.append(self.robot())
        if cfg.get("go2rtc") and self.on("camera") and self.due("cam", 300):
            jobs.append(self.cameras())
        if self.on("disk") and self.due("disk", 600):
            for d in nas.spaces():
                u = 100 * d["used"] / d["total"]
                lim = 88 if self.flags.get("disk:" + d["name"]) else 90
                jobs.append(self.edge("disk:" + d["name"], u >= lim, "Disque presque plein", f"{d['name']} est rempli à {u:.0f} %, il reste {(d['total'] - d['used']) / 1e9:.0f} Go.", "floppy_disk"))
        if self.on("heat") and nas.now.get("cpu_temp") is not None:
            t = nas.now["cpu_temp"]
            self.hot = self.hot + 1 if t >= 85 else 0
            jobs.append(self.edge("heat", self.hot >= 3 or bool(self.flags.get("heat")) and t > 75, "Le NAS chauffe", f"Son processeur est à {t} °C depuis plusieurs minutes.", "fire", "Le NAS a refroidi", True))
        for x in await asyncio.gather(*jobs, return_exceptions=True):
            if isinstance(x, Exception) and not isinstance(x, Err):
                print("Alerte :", repr(x), flush=True)

    async def loop(self):
        every = float(os.environ.get("ALERT_EVERY", "60"))
        while True:
            await asyncio.sleep(every)
            if (cfg.get("notif") or {}).get("topic"):
                try:
                    await self.step()
                except Exception as e:      # une alerte ratée ne doit rien bloquer
                    print("Alertes :", repr(e), flush=True)

    def view(self):
        n = cfg.get("notif") or {}
        return {"topic": n.get("topic"), "night": n.get("night", True), "list": [{"key": k, "label": v, "on": n.get("on", {}).get(k, k not in QUIET)} for k, v in ALERTS.items()]}


alerts = Alerts()


# ---------------------------------------------------------------- Électricité (Linky, par Conso API et l'accord donné à Enedis)
# Service gratuit tenu par une seule personne, qui demande 2 à 3 appels par jour au plus : on s'y tient, sans exception.
LINKY = os.environ.get("LINKY_URL", "https://conso.boris.sh").rstrip("/")


class Elec:
    def __init__(self):
        self.file = DATA / "linky.json"
        try:
            self.d = json.loads(self.file.read_text())
        except (OSError, ValueError):
            self.d = {"days": {}, "curve": {}}
        self.lock = asyncio.Lock()

    def write(self):
        tmp = self.file.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.d, f)
        os.replace(tmp, self.file)

    @staticmethod
    def prm(token):
        try:
            x = token.split(".")[1]
            sub = json.loads(base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))).get("sub")
            p = sub[0] if isinstance(sub, list) else sub
        except (IndexError, ValueError, AttributeError, TypeError):
            p = None
        if not re.fullmatch(r"\d{14}", str(p or "")):
            raise Err("Ce jeton n'est pas valide. Copie-le en entier depuis conso.boris.sh")
        return p

    async def call(self, kind, start, end):
        c, today = cfg["linky"], dt.date.today().isoformat()
        q = self.d
        if q.get("day") != today:
            q["day"], q["calls"] = today, 0
        if q["calls"] >= 3:
            raise Err("Les 3 demandes autorisées aujourd'hui sont faites. La suite arrive demain.")
        q["calls"] += 1
        q["last"] = int(time.time())
        self.write()
        try:
            async with S["http"].get(f"{LINKY}/api/{kind}", params={"pointId": c["prm"], "dateDebut": str(start), "dateFin": str(end)}, timeout=aiohttp.ClientTimeout(total=40),
                                     headers={"Authorization": "Bearer " + c["token"], "Accept": "application/json", "User-Agent": f"MaMaison/{VERSION} (github.com/{REPO})"}) as r:
                if r.status == 404:
                    return []
                if r.status == 401:
                    c["stop"] = "Enedis ou Conso API refuse ce jeton. Refais l'accord sur conso.boris.sh, puis reconnecte."
                elif r.status in (403, 429):
                    c["stop"] = "Conso API a mis ta connexion en pause. Ma Maison n'insiste pas : réessaie dans quelques jours."
                if r.status != 200:
                    store.save()
                    raise Err(c.get("stop") or f"Le service Linky a un souci (code {r.status}), nouvel essai plus tard")
                j = await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            raise Err("Le service Linky ne répond pas, nouvel essai plus tard") from e
        step = j.get("pas")
        return [(str(p["d"]), float(p["v"]), p.get("p") or step) for g in j.get("grandeur") or [] for p in g.get("points") or [] if p.get("v") not in (None, "")]

    async def fetch(self):
        async with self.lock:
            today, days = dt.date.today(), self.d["days"]
            first = not days
            got = await self.call("consommation_quotidienne", today - dt.timedelta(days=365 if first or max(days) < str(today - dt.timedelta(days=20)) else 21), today)
            fresh = {d[:10]: round(v) for d, v, _ in got}
            new = [d for d in fresh if d not in days]
            days.update(fresh)
            self.write()
            if new:
                try:
                    pts = await self.call("courbe_de_charge_consommation", today - dt.timedelta(days=7), today)
                except Err:
                    pts = []
                cv = {}
                for d, v, step in pts:          # l'heure donnée par Enedis est la fin de la demi-heure ; la valeur, des watts moyens
                    n = int(re.sub(r"\D", "", step or "30") or 30)
                    t = dt.datetime.fromisoformat(d.replace("T", " ")[:19]) - dt.timedelta(minutes=n)
                    cv.setdefault(str(t.date()), {}).setdefault(t.hour * 2 + t.minute // 30, []).append(v)
                for d, x in cv.items():
                    self.d["curve"][d] = [round(sum(x[i]) / len(x[i])) if i in x else None for i in range(48)]
                for d in sorted(self.d["curve"])[:-62]:
                    del self.d["curve"][d]
                self.write()
            return new

    def off(self):
        """Demi-heures creuses, d'après les plages saisies : « 22:00-06:00, 12:30-14:30 »."""
        out = set()
        for a, b, c, d in re.findall(r"(\d{1,2})[h:](\d{2})\s*-\s*(\d{1,2})[h:](\d{2})", cfg["linky"].get("hours") or ""):
            i, j = (int(a) * 2 + int(b) // 30) % 48, (int(c) * 2 + int(d) // 30) % 48
            while i != j:
                out.add(i)
                i = (i + 1) % 48
        return out

    def view(self):
        c, days, curve = cfg.get("linky") or {}, self.d["days"], self.d["curve"]
        off, pf, po = self.off() if c else set(), c.get("price"), c.get("price_off")
        two = bool(off and po)
        share = [sum(v or 0 for i, v in enumerate(x) if i in off) / (sum(v or 0 for v in x) or 1) for x in list(curve.values())[-30:]] if two else []
        avg = sum(share) / len(share) if share else 0
        out = []
        for d in sorted(days)[-400:]:
            k = days[d] / 1000
            x = curve.get(d)
            part = (sum(v or 0 for i, v in enumerate(x) if i in off) / (sum(v or 0 for v in x) or 1)) if two and x else avg
            out.append({"d": d, "k": round(k, 2), "o": round(k * part, 2) if two else None,
                        "e": round(k * ((1 - part) * pf + part * po), 2) if two and pf else round(k * pf, 2) if pf else None})
        return {"on": bool(c), "days": out, "curve": curve, "off": sorted(off), "two": two, "price": pf, "price_off": po, "hours": c.get("hours", ""), "sub": c.get("sub"),
                "stop": c.get("stop"), "left": 3 - (self.d.get("calls", 0) if self.d.get("day") == dt.date.today().isoformat() else 0), "last": self.d.get("last")}

    def brief(self):
        if not cfg.get("linky"):
            return None
        v = self.view()["days"]
        return v[-1] if v else {}

    async def loop(self):
        await asyncio.sleep(60)
        wait = secrets.randbelow(5400)          # chaque maison appelle à un autre moment
        while True:
            c = cfg.get("linky")
            now = dt.datetime.now()
            if c and not c.get("stop") and (now.hour * 3600 + now.minute * 60) > 8 * 3600 + wait and str(now.date() - dt.timedelta(days=1)) not in self.d["days"] \
                    and time.time() - self.d.get("last", 0) > 5 * 3600 and (self.d.get("day") != str(now.date()) or self.d.get("calls", 0) < 3):
                try:
                    if await self.fetch():
                        v = self.view()["days"]
                        base = [x["k"] for x in v[-31:-1]]
                        if len(base) > 9 and alerts.on("elec") and v[-1]["k"] > 1.5 * sum(base) / len(base) and v[-1]["k"] > 3:
                            x = v[-1]
                            await alerts.send("Grosse consommation électrique", f"{x['k']:.1f} kWh le {x['d'][8:]}/{x['d'][5:7]}, contre {sum(base) / len(base):.1f} d'habitude.".replace(".", ",", 1), "zap")
                except Err as e:
                    print("Linky :", e, flush=True)
                except Exception as e:
                    print("Linky :", repr(e), flush=True)
            await asyncio.sleep(600)


elec = Elec()


# ---------------------------------------------------------------- Mises à jour
def vt(v):
    if not re.fullmatch(r"\d{1,4}\.\d{1,4}\.\d{1,4}", str(v)):
        raise Err("Numéro de version invalide")
    return tuple(map(int, v.split(".")))


def install(blob):
    """Vérifie l'archive avant de toucher à quoi que ce soit, puis la met en place."""
    try:
        z = zipfile.ZipFile(io.BytesIO(blob))
        names = [i for i in z.infolist() if not i.is_dir()]
        if len(names) > 50 or sum(i.file_size for i in names) > 15_000_000:
            raise Err("Archive trop grosse")
        files = {}
        for i in names:
            m = re.fullmatch(r"ma-maison/([a-z_]+\.py|VERSION|static/[A-Za-z0-9_\-]+\.[a-z0-9]+)", i.filename)
            if m:
                files[m[1]] = z.read(i)
        ver = files["VERSION"].decode().strip()
        compile(files["server.py"], "server.py", "exec")
        files["static/index.html"]
    except (zipfile.BadZipFile, KeyError, SyntaxError, UnicodeDecodeError) as e:
        raise Err("Ce fichier n'est pas une mise à jour de Ma Maison") from e
    if vt(ver) <= vt(VERSION):
        raise Err(f"Cette version ({ver}) n'est pas plus récente que la tienne ({VERSION})")
    tmp, cur, old = DATA / "app.tmp", DATA / "app", DATA / "app.old"
    shutil.rmtree(tmp, ignore_errors=True)
    (tmp / "static").mkdir(parents=True)
    for n, c in files.items():
        (tmp / n).write_bytes(c)
    shutil.rmtree(old, ignore_errors=True)
    if cur.exists():
        cur.rename(old)
    tmp.rename(cur)
    asyncio.get_running_loop().call_later(1, os._exit, 42)     # le lanceur redémarre sur la nouvelle version
    return ver


UPD_URL = os.environ.get("UPDATE_URL", f"https://raw.githubusercontent.com/{REPO}/main").rstrip("/")


async def update_get(name):
    try:
        async with S["http"].get(f"{UPD_URL}/{name}", timeout=aiohttp.ClientTimeout(total=30)) as r:
            if r.status == 404:
                raise Err("Aucune mise à jour publiée pour l'instant")
            if r.status != 200:
                raise Err(f"Serveur de mises à jour indisponible ({r.status})")
            data = b""
            async for chunk in r.content.iter_chunked(65536):
                data += chunk
                if len(data) > 10_000_000:
                    raise Err("Fichier de mise à jour trop gros")
            return data
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        raise Err("Serveur de mises à jour injoignable") from e


async def update_check():
    d = json.loads(await update_get("version.json"))
    return {"version": d["version"], "notes": str(d.get("notes", ""))[:500], "sha256": d["sha256"], "new": vt(d["version"]) > vt(VERSION)}


async def update_apply():
    d = await update_check()
    if not d["new"]:
        raise Err("Tu as déjà la dernière version")
    blob = await update_get("ma-maison.zip")
    if not hmac.compare_digest(hashlib.sha256(blob).hexdigest(), d["sha256"]):
        raise Err("Fichier de mise à jour abîmé, rien n'a été changé")
    return install(blob)


async def update_loop():
    while True:
        await asyncio.sleep(1800)
        t = time.localtime()
        if cfg.get("auto_update", True) and t.tm_hour == 4 and cfg.get("last_auto") != t.tm_yday:
            cfg["last_auto"] = t.tm_yday
            store.save()
            try:
                print("Mise à jour installée :", await update_apply(), flush=True)
            except Exception as e:      # une panne ici ne doit jamais arrêter l'application
                print("Mise à jour :", e, flush=True)


# ---------------------------------------------------------------- Accès protégé par code
fails = {"n": 0, "until": 0.0}


def pin_hash(pin, salt):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 200_000).hex()


def sha(t):
    return hashlib.sha256(t.encode()).hexdigest()


def tv_token(request):
    """Jeton de l'appli télé : propre à elle, glissé dans le fichier installé, et jamais le code d'accès."""
    t = request.headers.get("X-MM") or (request.query.get("k") if request.method == "GET" else "") or ""
    return bool(t) and sha(t) in cfg.get("tvtokens", [])


def logged(request):
    t = request.cookies.get("mm", "")
    return bool(t) and sha(t) in cfg.get("sessions", []) or tv_token(request)


@web.middleware
async def guard(request, handler):
    p = request.path
    try:
        if p.startswith("/api/"):
            if request.method == "OPTIONS":
                return web.Response(status=204, headers={"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "content-type, x-mm",
                                                         "Access-Control-Allow-Methods": "GET, POST", "Access-Control-Max-Age": "86400"} if p != "/api/login" else {})
            # les adresses de lecture contiennent un identifiant aléatoire de 64 bits, valable le temps du film
            if p not in ("/api/hello", "/api/login") and not p.startswith("/api/media/hls/") and not logged(request):
                return web.json_response({"error": "login"}, status=401, headers={"Access-Control-Allow-Origin": "*"})
            if request.method == "POST" and request.content_type != "application/json":
                return web.json_response({"error": "format"}, status=415)
        resp = await handler(request)
    except Err as e:
        return web.json_response({"error": str(e)}, status=502, headers={"Access-Control-Allow-Origin": "*"} if tv_token(request) else {})
    except (KeyError, TypeError, ValueError, IndexError):
        return web.json_response({"error": "Demande ou réponse inattendue"}, status=400)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    if tv_token(request) or p in ("/tv", "/tv-rtc.js") or p.startswith(("/s/", "/api/media/hls/")):
        resp.headers.setdefault("Access-Control-Allow-Origin", "*")
    return resp


def check_pin(pin):
    if time.time() < fails["until"]:
        raise Err("Trop d'essais. Attends une minute.")
    if not hmac.compare_digest(pin_hash(str(pin), cfg["pin"]["salt"]), cfg["pin"]["hash"]):
        fails["n"] += 1
        if fails["n"] >= 5:
            fails.update(n=0, until=time.time() + 60)
        raise Err("Code incorrect")
    fails["n"] = 0


R = web.RouteTableDef()


@R.get("/api/hello")
async def hello(request):
    return web.json_response({"first": "pin" not in cfg, "logged": logged(request)})


@R.post("/api/login")
async def login(request):
    pin = str((await request.json())["pin"])
    if "pin" not in cfg:
        if not re.fullmatch(r"\d{4,8}", pin):
            raise Err("Choisis un code de 4 à 8 chiffres")
        salt = secrets.token_hex(16)
        cfg["pin"] = {"salt": salt, "hash": pin_hash(pin, salt)}
    else:
        check_pin(pin)
    tok = secrets.token_urlsafe(32)
    cfg["sessions"] = (cfg.get("sessions", []) + [sha(tok)])[-20:]
    store.save()
    resp = web.json_response({"ok": True})
    resp.set_cookie("mm", tok, max_age=31536000, httponly=True, samesite="Strict")
    return resp


@R.get("/api/state")
async def state(request):
    jobs = {}
    if cfg.get("fbx_token"):
        jobs["freebox"] = cached("fbx", 3, fbx.info)
        jobs["hosts"] = cached("hosts", 10, fbx.hosts)
    if cfg.get("hue"):
        jobs["hue"] = cached("hue", 2, hue_state)
    if cfg.get("tv"):
        jobs["tv"] = cached("tv", 4, tv.info)
    if cfg.get("go2rtc"):
        jobs["cams"] = cached("cams", 30, cams)
    if (cfg.get("dreame") or {}).get("did"):
        jobs["robot"] = cached("robot", 8 if "robot" in request.query else 45, robot.state)
    if cfg.get("city"):
        jobs["weather"] = cached("weather", 900, weather)
    if cfg.get("pc"):
        jobs["pc"] = pc.get(15)
    res = await asyncio.gather(*jobs.values(), return_exceptions=True)
    out = {"errors": {}, "go2rtc": cfg.get("go2rtc"), "version": VERSION, "nas": nas.now or None, "films": len(media.items), "elec": elec.brief(), "home": home.view(), "film": film.conf()["on"], "wake": wake.view(), "notif": bool((cfg.get("notif") or {}).get("topic")), "me": request.remote, "auto_update": cfg.get("auto_update", True), "setup": {
        "freebox": bool(cfg.get("fbx_token")), "hue": (cfg.get("hue") or {}).get("ip"), "tv": (cfg.get("tv") or {}).get("ip"),
        "dreame": (cfg.get("dreame") or {}).get("name"), "go2rtc": cfg.get("go2rtc"), "pc": cfg.get("pc"), "city": (cfg.get("city") or {}).get("name")}}
    for k, v in zip(jobs, res):
        if isinstance(v, Exception):
            out["errors"][k] = str(v) if isinstance(v, Err) else "Réponse inattendue"
        else:
            out[k] = v
    return web.json_response(out)


@R.get("/api/auto")
async def auto_view(request):
    rooms = (await cached("hue", 10, hue_state))["rooms"] if cfg.get("hue") else []
    return web.json_response({"film": film.conf(), "wake": wake.list(), "rooms": [{"id": x["id"], "name": x["name"]} for x in rooms], "notif": bool((cfg.get("notif") or {}).get("topic"))})


@R.post("/api/auto")
async def auto_do(request):
    b = await request.json()
    a = b["a"]
    if a == "film":
        if film.state != "stop":                # réglage changé en plein film : on remet d'abord les lampes
            await Home.safe(film.set("stop", True))
        cfg["film"] = {"on": bool(b["on"]), "room": str(int(b["room"])), "level": min(60, max(0, int(b["level"]))), "night": bool(b["night"]), "pause": bool(b["pause"])}
    elif a == "filmtry":
        if film.state != "stop":
            raise Err("Un film est en cours")
        await film.set("play", True)
        if not film.saved:
            await film.set("stop", True)
            raise Err("Allume d'abord une lampe dans cette pièce")

        async def end():
            await asyncio.sleep(6)
            await Home.safe(film.set("stop", True))
        wake.trial = asyncio.create_task(end())
    elif a == "wake":
        out = []
        for x in b["list"][:6]:
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(x["time"])):
                raise Err("Heure invalide")
            old = next((o for o in wake.list() if o["id"] == x.get("id")), {})
            keep = {k: old[k] for k in ("done", "off") if k in old} if old.get("time") == x["time"] else {}
            out.append({**keep, "id": str(x.get("id") or secrets.token_hex(4))[:16], "time": x["time"], "days": sorted({int(d) for d in x["days"] if 0 <= int(d) < 7}), "on": bool(x["on"]), "room": str(int(x["room"])),
                        "minutes": min(60, max(5, int(x["minutes"]))), "level": min(100, max(10, int(x["level"]))), "weather": bool(x.get("weather", True)), **({"skip": str(x["skip"])[:10]} if x.get("skip") else {})})
        cfg["wake"] = out
    elif a == "waketry":
        if wake.trial and not wake.trial.done():
            raise Err("Un essai est déjà en cours")
        if any(x["on"] for x in (await film_room(b["room"]))):
            raise Err("Éteins d'abord les lampes de cette pièce")
        wake.trial = asyncio.create_task(wake.demo({"room": str(int(b["room"])), "level": min(100, max(10, int(b["level"])))}))
    else:
        raise Err("Action inconnue")
    store.save()
    return web.json_response({"ok": True})


async def film_room(room):
    h = await hue_state()
    ids = next((x["lights"] for x in h["rooms"] if x["id"] == str(room)), [])
    return [x for x in h["lights"] if x["id"] in ids]


@R.get("/api/home")
async def home_view(request):
    c = home.conf()
    hosts = await cached("hosts", 10, fbx.hosts) if cfg.get("fbx_token") else []
    rooms = (await cached("hue", 10, hue_state))["rooms"] if cfg.get("hue") else []
    return web.json_response({"people": c.get("people", []), "off": c.get("off", True), "on": c.get("on", True), "room": c.get("room"), "robot": bool(c.get("robot")), "delay": c.get("delay", 15),
                              "rooms": [{"id": x["id"], "name": x["name"]} for x in rooms], "has_robot": bool((cfg.get("dreame") or {}).get("did")), "box": bool(cfg.get("fbx_token")),
                              "hosts": [{"id": h["id"], "name": h["name"], "ip": h["ipv4"], "vendor": h["vendor"], "active": h["active"], "me": h["ipv4"] == request.remote, "phone": h["type"] == "smartphone",
                                         "private": bool(int((h["mac"] or "00")[:2], 16) & 2)} for h in hosts]})


@R.post("/api/home")
async def home_do(request):
    b = await request.json()
    people = []
    for p in b["people"][:10]:
        n = re.sub(r"\s+", " ", str(p["name"])).strip()[:30]
        if not n or not p["ids"] or n in [x["name"] for x in people]:
            raise Err("Chaque personne a besoin d'un prénom différent et d'un téléphone")
        people.append({"name": n, "ids": [str(x)[:60] for x in p["ids"][:5]]})
    cfg["home"] = {**home.conf(), "people": people, "off": bool(b["off"]), "on": bool(b["on"]), "robot": bool(b["robot"]), "room": str(int(b["room"])) if b.get("room") else None,
                   "delay": min(60, max(5, int(b["delay"])))}
    store.save()
    home.start = time.time()
    if people and cfg.get("fbx_token"):
        await home.step()
    return web.json_response({"ok": True})


@R.get("/api/elec")
async def elec_view(request):
    return web.json_response(elec.view())


@R.post("/api/elec")
async def elec_do(request):
    b = await request.json()
    num = lambda x: round(float(str(x).replace(",", ".")), 5) if str(x or "").strip() else None
    if b["a"] == "connect":
        tok = re.sub(r"^Bearer\s+", "", re.sub(r"\s+", " ", str(b["token"])).strip())
        old, prm = cfg.get("linky") or {}, elec.prm(tok)
        cfg["linky"] = {**{k: old[k] for k in ("price", "price_off", "hours", "sub") if k in old}, "token": tok, "prm": prm}
        store.save()
        try:
            await elec.fetch()
        except Err:
            if cfg["linky"].get("stop"):
                msg = cfg["linky"]["stop"]
                cfg.pop("linky")
                store.save()
                raise Err(msg)
            raise
    elif b["a"] == "price":
        try:
            p = {"price": num(b.get("price")), "price_off": num(b.get("price_off")), "sub": num(b.get("sub")), "hours": str(b.get("hours") or "")[:80]}
        except ValueError as e:
            raise Err("Prix illisible, exemple : 0,2016") from e
        if p["price"] and p["price"] > 2 or p["price_off"] and p["price_off"] > 2:
            raise Err("Entre le prix d'un kWh en euros, par exemple 0,2016")
        if p["hours"].strip() and not re.search(r"\d{1,2}[h:]\d{2}\s*-\s*\d{1,2}[h:]\d{2}", p["hours"]):
            raise Err("Écris les heures creuses comme ceci : 22:00-06:00")
        cfg["linky"].update(p)
        store.save()
    elif b["a"] == "forget":
        cfg.pop("linky", None)
        store.save()
        elec.d = {**{k: v for k, v in elec.d.items() if k in ("day", "calls", "last")}, "days": {}, "curve": {}}
        elec.write()
    else:
        raise Err("Action inconnue")
    return web.json_response(elec.view())


@R.get("/api/notif")
async def notif_view(request):
    return web.json_response(alerts.view())


@R.post("/api/notif")
async def notif_do(request):
    b = await request.json()
    a = b["a"]
    if a == "start":
        if not (cfg.get("notif") or {}).get("topic"):
            # Ce nom sert de clé : il est donc long et tiré au hasard
            cfg["notif"] = {"topic": "ma-maison-" + "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(18)), "on": {}, "night": True, "version": VERSION}
    elif a == "stop":
        cfg.pop("notif", None)
    elif a == "test":
        await alerts.send("Ma Maison", "Les notifications fonctionnent !", "tada", force=True)
    elif a == "night":
        cfg["notif"]["night"] = bool(b["on"])
    elif a == "set" and b["key"] in ALERTS:
        cfg["notif"].setdefault("on", {})[b["key"]] = bool(b["on"])
    else:
        raise Err("Action inconnue")
    store.save()
    return web.json_response(alerts.view())


@R.post("/api/refresh")
async def refresh(request):
    """Oublie les valeurs gardées en mémoire : la prochaine lecture interroge vraiment les appareils."""
    b = await request.json()
    cache.clear()
    robot.full, pc.last = 0, 0
    if b.get("media") and cfg.get("media"):
        media.task = asyncio.create_task(media.scan())
    return web.json_response({"version": VERSION})


@R.get("/api/sys")
async def sysinfo(request):
    return web.json_response({"nas": nas.view(), "pc": {**await pc.get(2), "hist": list(pc.hist)} if cfg.get("pc") else None})


@R.get("/api/media")
async def media_list(request):
    return web.json_response(media.listing())


@R.get("/api/media/dirs")
async def media_dirs(request):
    if not MROOT.is_dir():
        raise Err("Le dossier des disques n'est pas accessible")
    p = media.safe(request.query.get("path", ""))

    def ls():
        return sorted(x.name for x in p.iterdir() if x.is_dir() and not x.name.startswith((".", "$", "@", "#")) and x.name not in ("lost+found", "ftp", "pillar", "salt"))
    try:
        return web.json_response({"path": str(p.relative_to(MROOT.resolve())).replace(".", "", 1) if p == MROOT.resolve() else str(p.relative_to(MROOT.resolve())), "dirs": await asyncio.to_thread(ls)})
    except OSError as e:
        raise Err("Dossier illisible") from e


@R.get("/api/media/img")
async def media_img(request):
    it = media.get(request.query["id"])
    f = it["art"] if request.query.get("art") and it.get("art") else MDIR / "thumb" / (request.query["id"] + ".jpg")
    if not os.path.exists(f):
        raise web.HTTPNotFound()
    return web.FileResponse(f, headers={"Cache-Control": "private, max-age=86400"})


@R.get("/api/media/file")
async def media_file(request):
    p = media.get(request.query["id"])["path"]
    return web.FileResponse(p, headers={"Content-Type": MIME.get(Path(p).suffix.lower(), "video/mp4")})


@R.get("/api/media/info")
async def media_info(request):
    it = media.get(request.query["id"])
    return web.json_response({**await media.probe(request.query["id"]), "size": it["size"], "art": bool(it.get("art")), "file": Path(it["path"]).name})


@R.get(r"/api/media/hls/{sid:[0-9a-f]{16}}/{f:(?:index\.m3u8|init\.mp4|s\d{5}\.m4s)}")
async def media_hls(request):
    x = media.ses.get(request.match_info["sid"])
    f = x and x["dir"] / request.match_info["f"]
    if not f or not f.exists():
        raise web.HTTPNotFound()
    x["last"] = time.monotonic()
    if f.suffix == ".m3u8":
        return web.Response(text=f.read_text().replace("#EXTM3U", "#EXTM3U\n#EXT-X-START:TIME-OFFSET=0,PRECISE=YES", 1), content_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})
    return web.FileResponse(f, headers={"Content-Type": "video/mp4"})


@R.get("/api/media/sub")
async def media_sub(request):
    t = await media.sub(request.query["id"], request.query["n"], float(request.query.get("base", 0)))
    return web.json_response({"wait": True}, status=202) if t is None else web.Response(text=t, content_type="text/vtt")


@R.post("/api/media")
async def media_do(request):
    b = await request.json()
    a = b["a"]
    if a == "folders":
        cfg["media"] = sorted({str(media.safe(x).relative_to(MROOT.resolve())) for x in b["list"] if str(x).strip("/. ")})
        store.save()
        if not cfg["media"]:
            media.items = {}
        media.task = asyncio.create_task(media.scan())
    elif a == "scan":
        media.task = asyncio.create_task(media.scan())
    elif a == "play":
        if not media.ready():
            raise Err("La vidéothèque n'est pas encore installée sur le NAS")
        return web.json_response(await media.play(b))
    elif a == "beat":
        x = media.ses.get(b.get("sid") or "")
        if x:
            x["last"], x["pos"] = time.monotonic(), max(0.0, float(b["pos"]) - float(b.get("base") or 0))
        media.save(b["id"], b["pos"], b["dur"])
        if b.get("film") in ("play", "pause", "stop"):
            await Home.safe(film.beat(b["film"]))
        return web.json_response({"ok": True, "lost": bool(b.get("sid")) and not x})
    elif a == "stop":
        await media.stop(str(b.get("sid") or ""))
    elif a == "seen":
        media.get(b["id"])
        media.prog[b["id"]] = {"pos": 0, "dur": 0, "seen": bool(b["on"]), "at": 0}
        media.store()
    elif a == "film" and b["state"] in ("play", "pause", "stop"):
        await Home.safe(film.beat(b["state"]))
    elif a == "cast":
        await media.cast(b["id"], b.get("start"), request.host)
        film.cast = True
        await Home.safe(film.beat("play"))
    elif a == "castctl":
        await media.dlna({"pause": "Pause", "play": "Play", "stop": "Stop"}[b["do"]], **({"Speed": 1} if b["do"] == "play" else {}))
    else:
        raise Err("Action inconnue")
    return web.json_response({"ok": True})


@R.route("*", r"/m/{tok}/{n}")
async def media_signed(request):
    it = media.check(request.match_info["tok"])
    return web.FileResponse(it["path"], headers={"transferMode.dlna.org": "Streaming", "contentFeatures.dlna.org": "DLNA.ORG_OP=01;DLNA.ORG_FLAGS=01700000000000000000000000000000", "Accept-Ranges": "bytes"})


@R.post("/api/do")
async def do(request):
    b = await request.json()
    a = b["a"]
    if a == "light":
        allowed = {"on": bool, "bri": int, "ct": int, "hue": int, "sat": int}
        body = {k: allowed[k](v) for k, v in b["set"].items() if k in allowed}
        if "xy" in b["set"]:
            body["xy"] = [round(min(max(float(x), 0.0), 1.0), 4) for x in b["set"]["xy"][:2]]
        if b.get("group") and re.fullmatch(r"[A-Za-z0-9\-]{1,40}", str(b["set"].get("scene", ""))):
            body = {"scene": b["set"]["scene"]}
        kind, sub = ("groups", "action") if b.get("group") else ("lights", "state")
        await hue_req("PUT", f"/{cfg['hue']['user']}/{kind}/{int(b['id'])}/{sub}", body)
        cache.pop("hue", None)
    elif a == "key":
        if b["key"] not in KEYS:
            raise Err("Touche inconnue")
        await tv.key(b["key"])
    elif a == "tvpower":
        info = await tv.info()
        if info["on"]:
            await tv.key("KEY_POWER")
        else:
            wol(cfg["tv"].get("mac"))
        cache.pop("tv", None)
    elif a == "app":
        await req("POST", f"http://{cfg['tv']['ip']}:8001/api/v2/applications/{APPS[b['app']]}")
    elif a == "robot":
        await robot.do(b)
        cache.pop("robot", None)
    elif a == "wifi":
        await fbx.call("PUT", "wifi/config/", {"enabled": bool(b["on"])})
        cache.pop("fbx", None)
    elif a == "reboot":
        await fbx.call("POST", "system/reboot/")
    elif a in ("rename", "wake"):
        host = next((h for h in await fbx.hosts() if h["id"] == b["id"]), None)
        if not host:
            raise Err("Appareil introuvable")
        if a == "wake":
            wol(host["mac"])
        else:
            await fbx.call("PUT", "lan/browser/pub/" + quote(host["id"]) + "/", {"id": host["id"], "primary_name": str(b["name"])[:60]})
            cache.pop("hosts", None)
    else:
        raise Err("Action inconnue")
    return web.json_response({"ok": True})


@R.post("/api/setup")
async def setup(request):
    b = await request.json()
    w = b["what"]
    out = {"ok": True}
    if w == "freebox":
        await fbx.pair()
    elif w == "freebox_status":
        out["status"] = await fbx.pair_status()
    elif w == "hue":
        await hue_pair(check_host(b["ip"]))
    elif w == "tv":
        ip = check_host(b["ip"])
        if (cfg.get("tv") or {}).get("ip") != ip:
            cfg["tv"] = {"ip": ip}
            tv.ws = None
        await tv.info()
        await tv.connect(wait=30)
        store.save()
    elif w == "pc":
        h = check_host(b["ip"])
        h = h if ":" in h else h + ":8085"
        try:
            pc.parse(await req("GET", f"http://{h}/data.json", timeout=4))
        except Err as e:
            raise Err("Le PC ne répond pas. Vérifie que LibreHardwareMonitor tourne avec « Remote Web Server > Run », et la règle du pare-feu.") from e
        cfg["pc"] = h
        pc.val = None
        store.save()
    elif w == "dreame":
        await robot.login(str(b["user"]).strip(), str(b["password"]))
        robot.full = 0
    elif w == "go2rtc":
        u = str(b["url"]).strip().rstrip("/")
        if not re.fullmatch(r"https?://[A-Za-z0-9.\-]+(:\d+)?", u):
            raise Err("Adresse invalide, exemple : http://192.168.1.10:1984")
        r = await req("GET", u + "/api/streams")
        cfg["go2rtc"] = u
        store.save()
        out["count"] = len(r or {})
    elif w == "city":
        r = await req("GET", "https://geocoding-api.open-meteo.com/v1/search", timeout=8,
                      params={"name": str(b["city"])[:60], "count": 1, "language": "fr", "countryCode": "FR"})
        if not r.get("results"):
            raise Err("Ville introuvable")
        c = r["results"][0]
        cfg["city"] = {"name": c["name"], "lat": c["latitude"], "lon": c["longitude"]}
        store.save()
    elif w == "forget":
        for k in {"freebox": ["fbx_token"], "hue": ["hue"], "tv": ["tv"], "go2rtc": ["go2rtc"], "city": ["city"], "dreame": ["dreame"], "pc": ["pc"]}[b["name"]]:
            cfg.pop(k, None)
        fbx.token = None
        robot.key, robot.full, robot.vals = None, 0, {}
        store.save()
    else:
        raise Err("Réglage inconnu")
    cache.clear()
    return web.json_response(out)


@R.post("/api/update")
async def update(request):
    b = await request.json()
    w = b["what"]
    if w == "check":
        return web.json_response(await update_check())
    if w == "auto":
        cfg["auto_update"] = bool(b["on"])
        store.save()
        return web.json_response({"ok": True})
    if w == "apply":
        return web.json_response({"version": await update_apply()})
    if w == "file":     # remplacer le programme est sensible : on redemande le code
        check_pin(b["pin"])
        return web.json_response({"version": install(base64.b64decode(b["zip"]))})
    raise Err("Action inconnue")


@R.get("/api/cam")
async def cam(request):
    if not cfg.get("go2rtc"):
        raise Err("Caméras non configurées")
    name = request.query["src"]

    async def grab():
        try:
            async with S["http"].get(cfg["go2rtc"] + "/api/frame.jpeg", params={"src": name},
                                     timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status != 200:
                    raise Err("Pas d'image")
                return await r.read()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise Err("Caméra injoignable") from e
    if name not in await cached("cams", 30, cams):
        raise Err("Caméra inconnue")
    return web.Response(body=await cached("img:" + name, 5, grab), content_type="image/jpeg", headers={"Cache-Control": "no-store"})


@R.get("/api/live")
async def live(request):
    """Relaie la vidéo en direct de go2rtc : même adresse, même code d'accès que le reste."""
    if not cfg.get("go2rtc") or request.query["src"] not in await cached("cams", 30, cams):
        raise Err("Caméra inconnue")
    try:
        far = await S["http"].ws_connect("ws" + cfg["go2rtc"][4:] + "/api/ws?src=" + quote(request.query["src"], safe=""), max_msg_size=0, heartbeat=20)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        raise Err("Caméra injoignable") from e
    near = web.WebSocketResponse(heartbeat=20, max_msg_size=1_000_000)
    await near.prepare(request)

    async def pump(a, b):
        async for m in a:
            if m.type == aiohttp.WSMsgType.TEXT:
                await b.send_str(m.data)
            elif m.type == aiohttp.WSMsgType.BINARY:
                await b.send_bytes(m.data)
    tasks = [asyncio.create_task(pump(near, far)), asyncio.create_task(pump(far, near))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await far.close()
        await near.close()
    return near


@R.get("/tv")
async def tv_page(request):
    return web.FileResponse(HERE / "static" / "tv.html", headers={"Cache-Control": "no-cache"})


@R.get("/tv-rtc.js")
async def tv_rtc(request):
    return web.Response(text=(HERE / "static" / "video-rtc.js").read_text().replace("export class", "class"), content_type="text/javascript")


@R.get("/tv.wgt")
async def tv_wgt(request):
    """Appli pour la télé Samsung. Elle garde sa propre page et y charge l'écran à jour depuis ce NAS."""
    if not logged(request):
        raise web.HTTPFound("/")
    host = check_host(request.host)
    base, tok = f"http://{host}", secrets.token_urlsafe(32)
    cfg["tvtokens"] = (cfg.get("tvtokens", []) + [sha(tok)])[-5:]
    store.save()
    conf = f"""<?xml version="1.0" encoding="UTF-8"?>
<widget xmlns="http://www.w3.org/ns/widgets" xmlns:tizen="http://tizen.org/ns/widgets" id="{base}/tv" version="{VERSION}" viewmodes="fullscreen">
  <access origin="*" subdomains="true"></access>
  <tizen:application id="MaMaison01.MaMaison" package="MaMaison01" required_version="5.0"/>
  <content src="index.html"/>
  <feature name="http://tizen.org/feature/screen.size.all"/>
  <icon src="icon.png"/>
  <tizen:metadata key="http://tizen.org/metadata/app_ui_type/base_screen_resolution" value="fullscreen"/>
  <name>Ma Maison</name>
  <tizen:privilege name="http://tizen.org/privilege/internet"/>
  <tizen:privilege name="http://tizen.org/privilege/tv.inputdevice"/>
  <tizen:profile name="tv"/>
  <tizen:setting screen-orientation="auto-rotation" context-menu="enable" background-support="disable" encryption="disable" install-location="auto" hwkey-event="enable"/>
</widget>
"""
    # Style et code dans des fichiers séparés : certains réglages de sécurité de Tizen refusent ce qui est écrit dans la page
    page = """<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=1920"><title>Ma Maison</title><link rel="stylesheet" href="app.css"></head>
<body bgcolor="#2a3038" text="#ffffff"><center><br><br><br><br><img src="icon.png" width="200" height="200" alt=""><h1>Ma Maison</h1><p id="m">D&eacute;marrage...</p><p id="d"></p></center><script src="app.js"></script></body></html>"""
    css = "body{margin:0;background:#2a3038;color:#fff;font:36px sans-serif;text-align:center}#d{font-size:24px;color:#bbb}"
    js = """var MM_BASE="@BASE@",MM_TOKEN="@TOK@",tries=0;
function info(a,b){document.getElementById("m").textContent=a;document.getElementById("d").textContent=b||""}
window.onerror=function(m,u,l){try{info("Erreur dans l'appli",m+" (ligne "+l+")")}catch(e){}};
document.addEventListener("keydown",function(v){if(v.keyCode===10009){try{tizen.application.getCurrentApplication().exit()}catch(e){}}});
function bad(w){info("Le NAS ne r\u00e9pond pas, nouvel essai...",MM_BASE+" : "+w+", essai "+tries);setTimeout(go,4000)}
function go(){tries++;var x=new XMLHttpRequest();x.open("GET",MM_BASE+"/tv?t="+Date.now(),true);x.timeout=8000;
x.onload=function(){if(x.status!==200){return bad("code "+x.status)}var h=x.responseText.split('src="/').join('src="'+MM_BASE+'/');document.open();document.write(h);document.close()};
x.onerror=function(){bad("connexion refus\u00e9e")};x.ontimeout=function(){bad("pas de r\u00e9ponse")};x.send()}
info("Connexion au NAS...",MM_BASE);setTimeout(go,300);
""".replace("@BASE@", base).replace("@TOK@", tok)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("config.xml", conf)
        z.writestr("index.html", page)
        z.writestr("app.css", css)
        z.writestr("app.js", js)
        z.write(HERE / "static" / "icon-512.png", "icon.png")
    return web.Response(body=buf.getvalue(), content_type="application/widget", headers={"Content-Disposition": 'attachment; filename="MaMaison.wgt"', "Cache-Control": "no-store"})


@R.get("/")
async def index(request):
    return web.FileResponse(HERE / "static" / "index.html", headers={"Cache-Control": "no-cache"})


async def life(app):
    S["http"] = aiohttp.ClientSession()
    tasks = [asyncio.create_task(update_loop()), asyncio.create_task(nas.loop()), asyncio.create_task(media.loop()), asyncio.create_task(alerts.loop()), asyncio.create_task(elec.loop()), asyncio.create_task(home.loop()), asyncio.create_task(film.loop()), asyncio.create_task(wake.loop())]
    yield
    for t in tasks:
        t.cancel()
    for sid in list(media.ses):
        await media.stop(sid)
    await S["http"].close()


def make():
    app = web.Application(middlewares=[guard], client_max_size=8 * 1024 * 1024)
    app.cleanup_ctx.append(life)
    app.add_routes(R)
    app.router.add_static("/s/", HERE / "static")
    return app


if __name__ == "__main__":
    web.run_app(make(), host="0.0.0.0", port=PORT, access_log=None)
