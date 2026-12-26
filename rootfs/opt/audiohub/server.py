#!/usr/bin/env python3
"""AudioHub: веб-сервер интерфейса. Только стандартная библиотека Python.

Работает без прав root. Всё привилегированное делает audiohub-ctl через unix-сокет.
"""
import itertools, array, collections, difflib, glob, hashlib, hmac, http.client, json, math, os, re, secrets
import signal, socket, subprocess, sys, threading, time, unicodedata, urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

E = os.environ.get
STATE = E("AUDIOHUB_STATE", "/var/lib/audiohub")
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
MUSIC = E("AUDIOHUB_MUSIC", "/srv/music")
VINYL = E("AUDIOHUB_VINYL", "/srv/vinyl/incoming")
RUN = E("AUDIOHUB_RUN", "/run/audiohub")
CTL = E("AUDIOHUB_CTL", "/run/audiohub-ctl.sock")
ETC = E("AUDIOHUB_ETC", "/etc/audiohub")
PORT = int(E("AUDIOHUB_PORT", "80"))
VF_PORT = int(E("AUDIOHUB_VF_PORT", "8090"))
MA = ("127.0.0.1", int(E("AUDIOHUB_MA_PORT", "8095")))
VF = ("127.0.0.1", 8000)
SCREEN = ("127.0.0.1", 6080)
SCREEN_PORT = int(E("AUDIOHUB_SCREEN_PORT", "8091"))
CFG = os.path.join(STATE, "config.json")
LOCK = threading.RLock()
MA_OK = re.compile(r"^(players/(all|get|cmd/[a-z_]+)|player_queues/[a-z_]+|music/[a-z_/]+|"
                   r"config/(providers|providers/(setup|remove|reload|reconfigure)|flows/(get|submit|abort))|"
                   r"providers|providers/manifests)$")


def load():
    try:
        with open(CFG) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save(**kw):
    with LOCK:
        CONF.update(kw)
        tmp = CFG + ".tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(CONF, f)
        os.replace(tmp, CFG)


CONF = load()
SESSIONS = {}          # sha256(token) -> {"exp": , "local": }
FAILS = collections.deque(maxlen=50)
SESSION_TTL = 30 * 86400


def pw_hash(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    return salt.hex() + ":" + hashlib.scrypt(pw.encode(), salt=salt, n=16384, r=8, p=1).hex()


def pw_ok(pw):
    stored = CONF.get("password")
    if not stored:
        return False
    return hmac.compare_digest(stored, pw_hash(pw, bytes.fromhex(stored.split(":")[0])))


def screen_token():
    """Сеанс самого экрана: зависит только от ключа, поэтому переживает перезапуск службы при обновлении."""
    key = first(os.path.join(RUN, "kiosk.key"))
    return hmac.new(key.encode(), b"screen", "sha256").hexdigest() if key else ""


def new_session(local=False):
    if local and screen_token():
        return screen_token()
    tok = secrets.token_urlsafe(32)
    with LOCK:
        now = time.time()
        for k in [k for k, v in SESSIONS.items() if v["exp"] < now]:
            del SESSIONS[k]
        SESSIONS[hashlib.sha256(tok.encode()).hexdigest()] = {"exp": now + SESSION_TTL, "local": local}
    return tok


def ctl(action, **args):
    """Запрос к привилегированному помощнику."""
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(900)
    try:
        s.connect(CTL)
        s.sendall(json.dumps({"action": action, **args}).encode() + b"\n")
        s.shutdown(socket.SHUT_WR)
        data = b""
        while chunk := s.recv(65536):
            data += chunk
        return json.loads(data)
    except (OSError, ValueError) as e:
        return {"ok": False, "error": f"Системный помощник недоступен: {e}"}
    finally:
        s.close()


# ---------- движок (Music Assistant) ----------
class MAError(Exception):
    pass


def ma_http(method, path, body=None, token=None, timeout=60):
    c = http.client.HTTPConnection(*MA, timeout=timeout)
    h = {"Accept-Language": "ru"}
    if body is not None:
        h["Content-Type"] = "application/json"
    if token:
        h["Authorization"] = "Bearer " + token
    try:
        c.request(method, path, json.dumps(body) if body is not None else None, h)
        r = c.getresponse()
        return r.status, r.read(), r.getheader("Content-Type", "")
    finally:
        c.close()


def ma(command, **args):
    try:
        st, data, _ = ma_http("POST", "/api", {"message_id": "1", "command": command, "args": args}, CONF.get("ma_token"))
    except OSError:
        raise MAError("Музыкальный движок ещё запускается")
    if st == 401:
        ma_login()
        raise MAError("Повторное подключение к движку, попробуйте ещё раз")
    if st != 200:
        try:
            d = json.loads(data)
            msg = d.get("details") or d.get("error") or d.get("message")
        except (ValueError, AttributeError):
            msg = data.decode(errors="replace")[:200]
        raise MAError(str(msg or f"Ошибка движка {st}"))
    return json.loads(data) if data else None


def ma_login():
    st, data, _ = ma_http("POST", "/auth/login", {"provider_id": "builtin", "credentials": {
        "username": "audiohub", "password": CONF.get("ma_password", "")}})
    if st == 200:
        tok = json.loads(data).get("token")
        if tok:
            save(ma_token=tok)
            return True
    return False


def provision():
    """Первый запуск движка: сразу занять учётную запись администратора, подключить выход и папку."""
    while True:
        try:
            st, data, _ = ma_http("GET", "/info", timeout=5)
            if st == 200 and json.loads(data).get("status") in (None, "running"):
                break
            if st == 200 and not CONF.get("ma_token"):
                break          # окно настройки открыто: занимаем его сразу
        except (OSError, ValueError):
            pass
        time.sleep(2)
    if not CONF.get("ma_token"):
        if not CONF.get("ma_password"):
            save(ma_password=secrets.token_urlsafe(18))
        st, data, _ = ma_http("POST", "/setup", {"username": "audiohub", "password": CONF["ma_password"],
                                                 "display_name": "AudioHub", "device_name": "AudioHub"})
        tok = json.loads(data).get("token") if st == 200 else None
        if tok:
            save(ma_token=tok)
        elif not ma_login():
            print("Не удалось войти в движок:", st, data[:200], file=sys.stderr)
            return
    for _ in range(60):
        try:
            have = {p["domain"] for p in ma("config/providers")}
            if "squeezelite" not in have:
                ma("config/providers/setup", provider_domain="squeezelite")
            if "filesystem_local" not in have:
                step = ma("config/providers/setup", provider_domain="filesystem_local")
                step = ma("config/flows/submit", flow_id=step["flow_id"],
                          values={"content_type": "music", "path": "/media"})
                if step["type"] != "finish":
                    raise MAError(json.dumps(step.get("errors"), ensure_ascii=False))
            break
        except (MAError, OSError, KeyError) as e:
            print("Настройка движка:", e, file=sys.stderr)
            time.sleep(5)
    for _ in range(60):
        try:
            if apply_audio():
                return
        except (MAError, OSError) as e:
            print("Настройка выхода:", e, file=sys.stderr)
        time.sleep(5)


def own_player():
    ps = [p for p in ma("players/all") if p.get("provider") == "squeezelite"]
    return next((p for p in ps if p.get("device_info", {}).get("identifiers", {}).get("ip_address") == "127.0.0.1"), None)


def apply_audio():
    """Бит-в-бит: нормализация всегда выключена, громкость фиксирована только по выбору владельца."""
    p = own_player()
    if not p:
        return False
    pid, fixed = p["player_id"], CONF.get("volume_mode") == "fixed"
    ma("config/player_queues/save", queue_id=pid, values={"volume_normalization": "disabled"})
    if fixed and p.get("volume_control") != "none":
        ma("players/cmd/volume_set", player_id=pid, volume_level=100)
        time.sleep(1)
    ma("config/players/save", player_id=pid, values={
        "volume_control": "none" if fixed else "native", "playback_quality": "lossless_uncompressed"})
    if not fixed and p.get("volume_control") == "none":
        time.sleep(1)
        ma("players/cmd/volume_set", player_id=pid, volume_level=20)
    return True


# ---------- железо ----------
def usb_names():
    """Настоящие названия USB-устройств: в описании выхода у них у всех просто «USB Audio»."""
    return {int(n): name.strip() for n, name in
            re.findall(r"^\s*(\d+) \[[^\]]*\]: USB-Audio - (.+)$", first("/proc/asound/cards"), re.M)}


def cards():
    out, names = [], usb_names()
    for d in sorted(glob.glob("/proc/asound/card[0-9]*")):
        try:
            n = int(d.rsplit("card", 1)[1])
            cid = open(d + "/id").read().strip()
            for kind in ("p", "c"):
                for pcm in sorted(glob.glob(f"{d}/pcm*{kind}")):
                    dev = int(re.search(r"pcm(\d+)", pcm)[1])
                    info = dict(l.split(": ", 1) for l in open(pcm + "/info").read().splitlines() if ": " in l)
                    usb = os.path.exists(d + "/usbid")
                    out.append({"id": f"{cid},{dev}", "card": n, "input": kind == "c", "usb": usb,
                                "name": names.get(n) or info.get("name") or info.get("id") or cid,
                                "card_name": info.get("id", cid)})
        except (OSError, ValueError, TypeError):
            continue
    return out


def dac_caps(card):
    """Что умеет USB-ЦАП, по данным ядра."""
    t = first(f"/proc/asound/card{card}/stream0").partition("Capture:")[0]
    rates = [int(x) for line in re.findall(r"Rates: (.+)", t) for x in re.findall(r"\d+", line)]
    bits = [int(x) for x in re.findall(r"Bits: (\d+)", t)]
    if not rates:
        return None
    return {"rate": max(rates), "bits": max(bits, default=0), "dsd": "DSD" in t}


def best_output(outs):
    """Сначала USB-ЦАП, затем звуковая карта со входами (она обычно нужна для записи)."""
    recorders = {c["card"] for c in cards() if c["input"]}
    return next(iter(sorted((c for c in outs if c["usb"]), key=lambda c: c["card"] in recorders)), None)


def bt_outputs(sys_):
    return [{"id": "bt:" + d["mac"], "name": d["name"], "bt": True, "usb": False} for d in sys_.get("bt_audio") or [] if d["connected"]]


def new_dac(bt=()):
    """USB-ЦАП, который стоит предложить: выбранный выход пуст или сейчас не подключён."""
    outs, cur = [c for c in cards() if not c["input"]], first(ETC + "/output")
    if any(c["id"] == cur for c in [*outs, *bt]):
        return None
    return best_output(outs)


def dac_watch():
    """Первый подключённый ЦАП выбираем сами, но только с тихим стартом. Замену всегда подтверждает человек."""
    while True:
        time.sleep(4)
        try:
            d = new_dac()
            if d and CONF.get("password") and not first(ETC + "/output") and CONF.get("volume_mode") != "fixed":
                if ctl("output", output=d["id"], volume="player", name=CONF.get("name", "AudioHub")).get("ok"):
                    H.later_audio()
        except (OSError, ValueError):
            pass


def hw_params():
    """Что ЦАП получает прямо сейчас: читаем у ядра, а не у плеера."""
    for f in glob.glob("/proc/asound/card*/pcm*p/sub*/hw_params"):
        try:
            t = open(f).read()
        except OSError:
            continue
        if "rate:" in t:
            d = dict(l.split(": ", 1) for l in t.splitlines() if ": " in l)
            return {"rate": int(d["rate"].split()[0]), "format": d.get("format"), "channels": d.get("channels")}
    return None


def first(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def is_live():
    return os.path.isdir("/run/live/medium") or E("AUDIOHUB_FAKE_LIVE") == "1"


# ---------- оцифровка ----------
class Job:
    """Одна фоновая задача: рип CD или запись винила."""
    def __init__(self):
        self.proc, self.kind, self.log, self.code = None, None, collections.deque(maxlen=200), None
        self.path, self.t0, self.rate, self.percent = None, 0, 96000, None

    def busy(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self, kind, cmds, path=None):
        with LOCK:
            if self.busy() or self.kind == "starting":
                raise MAError("Уже идёт другая оцифровка")
            self.log.clear()
            self.code, self.path, self.t0, self.kind, self.percent = None, path, time.time(), kind, None
            self.proc = self._spawn(cmds[0])
        threading.Thread(target=self._follow, args=(cmds[1:],), daemon=True).start()

    def _spawn(self, cmd):
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace", start_new_session=True, cwd=STATE)

    def _follow(self, rest):
        while True:
            for line in self.proc.stdout:
                line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).strip()
                pct = re.search(r"(\d+)%\s+\S+/s", line)
                self.percent = int(pct[1]) if pct else self.percent
                if line and "\r" not in line and not pct:
                    self.log.append(line[:300])
            self.code = self.proc.wait()
            if self.code or not rest:
                break
            self.proc = self._spawn(rest.pop(0))
        if self.kind in ("rip", "copy") and self.code == 0:
            try:
                ma("music/sync")
            except (MAError, OSError):
                pass

    def stop(self):
        if self.busy():
            os.killpg(self.proc.pid, signal.SIGINT)

    def level(self):
        """Пиковый уровень последних ~0,2 с записи, dBFS. WAV S24_3LE, стерео."""
        try:
            # Длинную запись arecord делит на части по 2 ГБ: name-01.wav, name-02.wav
            parts = sorted(glob.glob(glob.escape(self.path[:-4]) + "-[0-9][0-9].wav"))
            path = parts[-1] if parts else self.path
            size = os.path.getsize(path)
            n = (self.rate // 5) * 6
            with open(path, "rb") as f:
                head = f.read(4096)
                base = head.index(b"data", 12) + 8
                start = max(base, size - n)
                start -= (start - base) % 6
                f.seek(start)
                b = f.read(n)
        except (OSError, TypeError, ValueError):
            return None
        out = []
        for ch in (0, 3):
            a = array.array("b", b[ch + 2::6])      # старшего байта хватает для индикатора пиков грубо
            m = array.array("B", b[ch + 1::6])
            k = min(len(a), len(m))
            peak = max((abs(a[i] * 256 + m[i]) for i in range(0, k)), default=0)
            out.append(round(20 * math.log10(peak / 32768), 1) if peak else -96.0)
        return out

    def state(self):
        s = {"kind": self.kind, "busy": self.busy(), "code": self.code, "log": list(self.log)[-14:], "percent": self.percent,
             "file": os.path.basename(self.path) if self.path else None,
             "seconds": int(time.time() - self.t0) if self.busy() else None}
        if self.kind == "vinyl" and self.busy():
            s["level"] = self.level()
        return s


JOB = Job()
CD = E("AUDIOHUB_CD", "/dev/sr0")


def rip(action, release=""):
    if not os.path.exists(CD):
        raise MAError("Дисковод не найден")
    if action == "calibrate":
        return JOB.start("calibrate", [["whipper", "drive", "analyze", "-d", CD], ["whipper", "offset", "find", "-d", CD]])
    try:
        with open(os.path.join(STATE, ".config/whipper/whipper.conf")) as f:
            ready = "read_offset" in f.read()
    except OSError:
        ready = False
    # Первый диск: привод настраивается сам, затем сразу идёт копирование.
    before = [] if ready else [["whipper", "drive", "analyze", "-d", CD], ["whipper", "offset", "find", "-d", CD]]
    cmd = ["whipper", "cd", "-d", CD, "rip", "-O", MUSIC, "--cover-art", "complete",
           "--disc-template", "%A/%d (%y)/%A - %d", "--track-template", "%A/%d (%y)/%t. %a - %n"]
    if action == "unknown":
        cmd.append("--unknown")
    if release:
        if not re.fullmatch(r"[0-9a-f-]{36}", release):
            raise MAError("Неверный ID релиза MusicBrainz")
        i = cmd.index("rip")
        cmd[i + 1:i + 1] = ["--release-id", release]
    JOB.start("rip", [*before, cmd])


def record(dev, rate, name):
    c = next((c for c in cards() if c["input"] and c["id"] == dev), None)
    if not c:
        raise MAError("Выберите вход")
    if rate not in (44100, 48000, 96000, 192000):
        raise MAError("Неверная частота")
    name = re.sub(r"[^\w .()-]", "", name, flags=re.U).strip(" .")[:80] or "Винил"
    path = os.path.join(VINYL, f"{name} {time.strftime('%Y-%m-%d %H-%M-%S')}.wav")
    card, d = dev.split(",")
    JOB.rate = rate
    JOB.start("vinyl", [["arecord", "-q", "-D", f"plughw:CARD={card},DEV={d}", "-f", "S24_3LE",
                         "-r", str(rate), "-c", "2", "-t", "wav", path]], path)


def recordings():
    r = [(os.path.getmtime(f), os.path.basename(f), os.path.getsize(f)) for f in glob.glob(VINYL + "/*.wav")]
    return [{"name": n, "mb": round(s / 1e6)} for _, n, s in sorted(r, reverse=True)[:20]]


# ---------- вход через Google ----------
GOOGLE = {"status": "idle"}      # куки живут только в памяти и только до подключения сервиса


# ---------- экран ----------
def screen(line):
    """Команда сеансу экрана. Без читателя открытие канала сразу даёт ошибку, а не зависает."""
    try:
        fd = os.open(os.path.join(RUN, "screen.fifo"), os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        raise MAError("Экран не подключён или ещё запускается")
    try:
        os.write(fd, (line + "\n").encode())
    finally:
        os.close(fd)


# ---------- HTTP ----------
def setup_code():
    if not CONF.get("password"):
        with LOCK:
            if not CONF.get("setup_code"):
                save(setup_code=f"{secrets.randbelow(10**6):06d}")
        return CONF["setup_code"]


# ---------- USB-диски ----------
def usb_disks():
    base, r = os.path.join(MUSIC, "USB"), []
    for n in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        p = os.path.join(base, n)
        if os.path.ismount(p):
            v = os.statvfs(p)
            r.append({"name": n, "gb": round((v.f_blocks - v.f_bfree) * v.f_frsize / 1e9, 1)})
    return r


def usb_copy(name):
    """Копирует диск в медиатеку. Уже скопированное пропускает, поэтому после обрыва можно продолжить."""
    disk = next((d for d in usb_disks() if d["name"] == name), None)
    if not disk:
        raise MAError("Диск не найден")
    v = os.statvfs(MUSIC)
    dst = os.path.join(MUSIC, "С диска " + name)
    have = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(dst) for f in fs
               if not os.path.islink(os.path.join(r, f))) / 1e9
    if disk["gb"] - have + 2 > v.f_bavail * v.f_frsize / 1e9:
        raise MAError(f"Не хватает места: на диске {disk['gb']} ГБ, свободно {v.f_bavail * v.f_frsize / 1e9:.0f} ГБ")
    JOB.start("copy", [["rsync", "-rt", "--partial", "--safe-links", "--chmod=D755,F644", "--exclude=$RECYCLE.BIN",
                        "--exclude=System Volume Information", "--exclude=.Trash*", "--exclude=.Spotlight-V100",
                        "--exclude=.fseventsd", "--exclude=lost+found", "--info=progress2,name0", "--outbuf=L",
                        os.path.join(MUSIC, "USB", name) + "/", dst + "/"]])


def usb_watch():
    """Новый диск: сразу просим движок прочитать музыку."""
    seen = {d["name"] for d in usb_disks()}
    while True:
        time.sleep(5)
        try:
            now = {d["name"] for d in usb_disks()}
            if now - seen:
                ma("music/sync")
            seen = now
        except (MAError, OSError):
            pass


def hidden(name):
    """Служебное имя вида «.Trash». Альбом «...And Justice For All» сюда не относится."""
    return name.startswith(".") and not name.startswith("..")


def music_print():
    """Отпечаток своей папки с музыкой: число файлов, размеры и даты. Диски и сетевые папки сюда не входят."""
    n = size = last = 0
    for root, dirs, files in os.walk(MUSIC):
        dirs[:] = [d for d in dirs if not hidden(d) and not os.path.ismount(os.path.join(root, d))
                   and not (root == MUSIC and d == "USB")]
        for f in files:
            try:
                st = os.lstat(os.path.join(root, f))
            except OSError:
                continue
            n, size, last = n + 1, size + st.st_size, max(last, st.st_mtime_ns)
    return n, size, last


def music_watch():
    """Музыку скопировали по сети или удалили: когда копирование затихло, просим движок перечитать папку."""
    done = CONF.get("music_print")
    old = None
    while True:
        now = list(music_print())
        if now == old and now != done:
            try:
                ma("music/sync")
                save(music_print=now)
                done = now
            except (MAError, OSError):
                pass
        old = now
        time.sleep(45)


PICS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")
SOUND = (".flac", ".mp3", ".m4a", ".dsf", ".dff", ".wav", ".aiff", ".aif", ".ape", ".wv", ".ogg", ".opus", ".wma", ".tta", ".mka")
COVERS = collections.OrderedDict()
COVER_SLOTS = threading.BoundedSemaphore(3)


def cover_rank(name):
    n = name.lower()
    stem = n.rsplit(".", 1)[0]
    if stem in ("cover", "folder", "front"):
        return 0
    if any(w in n for w in ("back", "inlay", "inside", "booklet", "disc", "matrix", "tray", "зад", "буклет")) or re.search(r"\bcd\b", stem):
        return 3
    return 1 if any(w in n for w in ("front", "cover", "folder", "album", "облож")) else 2


def cover_in(d, depth=0):
    """Картинка папки, иначе файл, внутри которого может быть обложка, иначе то же в подпапках."""
    try:
        ls = sorted((e for e in os.scandir(d) if not hidden(e.name)), key=lambda e: e.name.lower())
        files = [e for e in ls if e.is_file()]
        dirs = [e for e in ls if e.is_dir()]
    except OSError:
        return None
    pics = sorted((e for e in files if e.name.lower().endswith(PICS)), key=lambda e: cover_rank(e.name))
    if pics:
        return pics[0].path
    for e in dirs:
        if re.fullmatch(r"(?i)(cover|scan|artwork|art|image|picture|front|облож|скан).{0,3}", e.name):
            got = cover_in(e.path, 9)
            if got and got.lower().endswith(PICS):
                return got
    snd = next((e.path for e in files if e.name.lower().endswith(SOUND)), None)
    if snd or depth >= 2:
        return snd
    return next((g for g in (cover_in(e.path, depth + 1) for e in dirs[:3]) if g), None)


def cover(rel, size):
    """Обложка папки или файла из медиатеки, уменьшенная. None, если её нет."""
    root = os.path.realpath(MUSIC)
    path = os.path.realpath(os.path.join(root, rel))
    if path == root or not path.startswith(root + "/"):
        return None
    if not os.path.exists(path):
        return None
    d = path if os.path.isdir(path) else os.path.dirname(path)
    src = cover_in(path) if d == path else cover_in(d, 9)
    if not (src or "").lower().endswith(PICS):
        src = src if d == path else path
        if d != root and re.match(r"(?i)(cd|disc|disk|диск)", os.path.basename(d)):      # папка «CD1» внутри альбома
            up = cover_in(os.path.dirname(d), 9) or ""
            src = up if up.lower().endswith(PICS) else src
    src = src and os.path.realpath(src)
    return thumb(src, size) if src and src.startswith(root + "/") else None


def thumb(src, size):
    st = os.stat(src)
    key = (src, st.st_mtime_ns, st.st_size, size)
    with LOCK:
        if key in COVERS:
            COVERS.move_to_end(key)
            return COVERS[key]
    with COVER_SLOTS:
        # Картинку разбирает отдельный процесс: повреждённый файл не заденет сам AudioHub.
        r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", "file:" + src, "-an", "-map", "0:v:0", "-frames:v", "1", "-vf",
                            f"scale='min({size},iw)':'min({size},ih)':force_original_aspect_ratio=decrease,format=yuvj420p",
                            "-c:v", "mjpeg", "-q:v", "3", "-f", "image2pipe", "-"], capture_output=True, timeout=25)
    data = r.stdout if r.returncode == 0 and r.stdout.startswith(b"\xff\xd8") else None
    with LOCK:
        COVERS[key] = data
        while len(COVERS) > 600:
            COVERS.popitem(last=False)
    return data


FOUND = os.path.join(STATE, "covers")      # обложки, найденные в интернете: имя файла это хеш папки альбома
LAT = str.maketrans(dict(zip("абвгдезийклмнопрстуфхцыэё", "abvgdeziiklmnoprstufhcyee"), ж="zh", ч="ch", ш="sh", щ="sch", ъ="", ь="", ю="yu", я="ya"))


def found_path(rel):
    """Сохранённая обложка папки. rel: папка или файл внутри медиатеки."""
    root = os.path.realpath(MUSIC)
    path = os.path.realpath(os.path.join(root, rel))
    if not path.startswith(root + "/"):
        return None
    if not os.path.isdir(path):
        path = os.path.dirname(path)
    for d in (path, *sound_dirs(path, 3)):
        f = os.path.join(FOUND, hashlib.sha256(d.encode(errors="surrogateescape")).hexdigest() + ".jpg")
        if os.path.exists(f):
            return f
    return None


def sound_dirs(top, limit=0):
    """Папки, где лежат сами файлы с музыкой. USB-диски и сетевые папки не трогаем."""
    n = 0
    for root, dirs, files in os.walk(top):
        dirs[:] = sorted(d for d in dirs if not hidden(d) and not os.path.ismount(os.path.join(root, d))
                         and not (root == os.path.realpath(MUSIC) and d == "USB"))
        if any(f.lower().endswith(SOUND) for f in files):
            yield root
            n += 1
            if limit and n >= limit:
                return


def plain(raw):
    """Название без скобок, года, «CD1», знаков и разницы между кириллицей и латиницей."""
    t = re.sub(r"[\[({][^\])}]*[\])}]", " ", str(raw or "").casefold())
    t = re.sub(r"\b(cd|disc|disk|диск)\s*\d+\b|\b(19|20)\d\d\b|\b(flac|dsd|dsf|sacd|vinyl|web|remaster(ed)?|deluxe|edition|hi-?res|\d+-\d+)\b", " ", t)
    if not re.search(r"\w", t):
        t = str(raw or "").casefold()      # название целиком из года или в скобках: «1984»
    t = "".join(c for c in unicodedata.normalize("NFKD", t.replace("й", "и").replace("ё", "е")) if not unicodedata.combining(c)).translate(LAT)
    return " ".join(re.findall(r"\w+", t))


def alike(a, b):
    """Одно и то же название? «II» и «IV», «Live» и студийный альбом считаются разными."""
    a, b = plain(a), plain(b)
    mark = [{w for w in x.split() if re.fullmatch(r"\d+|[ivx]+|live|best|hits|demo|acoustic", w)} for x in (a, b)]
    return bool(a and b) and (a == b or mark[0] == mark[1] and difflib.SequenceMatcher(None, a, b).ratio() >= 0.88)


def web(url, limit=8 << 20):
    req = urllib.request.Request(url, headers={"User-Agent": "AudioHub/1.0 (https://github.com/RED3125/AIDIOHUB)"})
    with urllib.request.urlopen(req, timeout=20) as f:
        return f.read(limit)


def dir_tags(d):
    """Теги первой песни в папке."""
    f = next((os.path.join(d, x) for x in sorted(os.listdir(d)) if x.lower().endswith(SOUND)), None)
    if not f:
        return {}
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags:stream_tags", "-of", "json", "file:" + f], capture_output=True, timeout=20)
    j = json.loads(r.stdout or b"{}")
    return {k.lower().replace(" ", "_"): v for src in [*j.get("streams", []), j.get("format", {})] for k, v in src.get("tags", {}).items()}


DISC = re.compile(r"(?i)((cd|disc|disk|диск)\W*\d+(.{0,3}|\s*[\[(].*)|(bonus|бонус)[\s._-]*(cd|disc|disk|диск)?\W*\d?|(side|сторона)\W*[a-hа-г\d]\d?)")
YEAR = re.compile(r"(?<!\d)(19|20)\d\d(?!\d)")
INFO = {}


def folder_year(name):
    """Год в имени папки: «1986 - Master of Puppets», «Master of Puppets (1986)». Год внутри названия не в счёт."""
    now = time.localtime().tm_year + 1
    for rx in (r"^\W*((?:19|20)\d\d)(?!\d|\s*[-–—]\s*(?:19|20)?\d\d(?!\d))", r"[\[(]\s*((?:19|20)\d\d)\s*[\])]", r"\s[-–—]\s*((?:19|20)\d\d)\s*(?:[-–—]|$)"):
        if (m := re.search(rx, name)) and int(m[1]) <= now:
            return int(m[1])
    return None


def no_year(name):
    """«2016.Hardwired» и «1986 - Master of Puppets» без года впереди."""
    return re.sub(r"^\s*(?:[\[(](?:19|20)\d\d[\])][\s._–—-]*|(?:19|20)\d\d\s*[-–—._]+\s*)(?!(?:19|20)?\d\d(?!\d))(?=\w|\.\.|\W?\w)", "", str(name or "")).strip() or str(name or "")


def dir_info(d):
    """Исполнитель, альбом и год папки: из тегов, а чего нет в тегах, из имён папок."""
    key = os.stat(d).st_mtime_ns
    if INFO.get(d, (0,))[0] == key:
        return INFO[d][1]
    try:
        t = dir_tags(d)
    except (OSError, ValueError, subprocess.SubprocessError):
        t = {}
    root, disc, top = os.path.realpath(MUSIC), "", d
    if DISC.fullmatch(os.path.basename(d)) and os.path.dirname(d) != root:
        disc, top = os.path.basename(d), os.path.dirname(d)
    base = re.sub(r"_", " ", os.path.basename(top))
    up = os.path.dirname(top)
    bare = re.sub(r"[\[({][^\])}]*[\])}]", " ", base)
    parts = [x.strip() for x in re.split(r"\s+[-–—]\s+|^\s*(?=(?:19|20)\d\d\W)|(?<=\d{4})\.?\s+", bare) if x and x.strip() and not YEAR.fullmatch(x.strip())]
    artist = t.get("album_artist") or t.get("albumartist") or t.get("artist") or (parts[0] if len(parts) > 1 else os.path.basename(up) if up != root else "")
    album = t.get("album") or (parts[-1] if parts else base.strip())
    album = no_year(album)
    year = YEAR.search(str(folder_year(base) or "")) or YEAR.search(str(t.get("date") or t.get("year") or "")) or YEAR.search(base)
    INFO[d] = (key, {"artist": artist.strip(), "name": album.strip() + (f" ({disc})" if disc and disc.lower() not in album.lower() else ""),
                     "album": str(t.get("album") or "").strip(), "year": int(year[0]) if year else None})
    return INFO[d][1]


EXTRA = {"list": [], "split": [], "fix": {}, "kin": {}, "gone": []}      # альбомы-папки и номера альбомов движка, вместо которых их показываем
TRACKS = {}                             # файл -> что о нём знает движок
LOOK = threading.Event()


MARK = re.compile(r"(?i)[\s._\-–—,]*[\[(]?\s*(?<![^\W_])(cd|disc|disk|диск)[\s._#№-]*(\d{1,2}|one|two|three|four)\b(\s*(of|из|/)\s*\d+)?\s*[\])]?")
order = lambda n: [(0, int(x), "") if x.isdigit() else (1, 0, x.casefold()) for x in re.split(r"(\d+)", n) if x]


disc_order = lambda n: (bool(re.match(r"(?i)bonus|бонус", n)), order(n))      # бонусный диск всегда последний


def play_dirs(top):
    """Что отдать движку, чтобы диски шли по порядку: каждый диск отдельно, если в самой папке альбома песен нет."""
    got = discs(top)
    if len(got) == 1:
        subs = list(sound_dirs(top))
        if len(subs) > 1 and all(os.path.dirname(x) == top and DISC.fullmatch(os.path.basename(x)) for x in subs):
            got = sorted(subs, key=lambda x: disc_order(os.path.basename(x)))
    return got


def main_dir(dirs, path=None):
    """Папка, чьи теги говорят за весь альбом: первый диск, а не бонусный."""
    return min(dirs, key=lambda d: (disc_order(os.path.basename(d))[0], d), default=path)


def undisc(name):
    """Название без пометки диска: «The Wall (CD 1)» и «The Wall - Disc 2» дают «The Wall»."""
    return MARK.sub(" ", str(name or "")).strip() or str(name or "")


def discs(path):
    """Соседние папки «The Wall CD1» и «The Wall CD2» составляют один альбом. Для прочих папок вернёт её саму."""
    base, up = os.path.basename(path), os.path.dirname(path)
    if not MARK.search(base) or not re.search(r"\w", MARK.sub(" ", base)):
        return [path]
    same = lambda n: " ".join(MARK.sub(" ", n).casefold().split())
    try:
        got = sorted((e.name for e in os.scandir(up) if not hidden(e.name) and MARK.search(e.name) and same(e.name) == same(base) and e.is_dir()), key=order)
    except OSError:
        got = []
    return [os.path.join(up, n) for n in got] if len(got) > 1 else [path]


def top_dir(rel):
    """Папка альбома: CD1, CD2 и стороны пластинки относятся к папке над ними, соседние диски к первому из них."""
    up = os.path.dirname(rel)
    if up and DISC.fullmatch(os.path.basename(rel)):
        return up
    if not MARK.search(os.path.basename(rel)):
        return rel
    root = os.path.realpath(MUSIC)
    return os.path.relpath(discs(os.path.join(root, rel))[0], root)


def one_album(top, dirs):
    """Диски одного альбома? В сборнике из разных альбомов (CD1 один, CD2 другой) названия в тегах разные."""
    root = os.path.realpath(MUSIC)
    if len(discs(os.path.join(root, top))) > 1:
        return True
    got = {plain(undisc(n)) for d in dirs if not re.match(r"(?i)bonus|бонус", os.path.basename(d)) and (n := dir_info(d)["album"])}
    head = plain(undisc(edition(top, dir_info(main_dir(dirs)))))
    return len(got) < 2 or bool(head) and all(n.startswith(head) for n in got)


def pages(c, **a):
    off = 0
    while True:
        got = ma(c, limit=500, offset=off, **a)
        yield from got
        off += len(got)
        if len(got) < 500:
            return


def edition(rel, info):
    """Название издания по имени папки: без исполнителя и года, но с пометками вроде «LP Remastered»."""
    name = re.sub(r"_", " ", os.path.basename(rel))
    artist = re.escape(info["artist"])
    name = re.sub(rf"(?i)^\s*{artist}\s*[-–—]\s*", "", name) if artist else name
    name = re.sub(r"^\s*[\[(]?(19|20)\d\d[\])]?\s*[-–—.]*\s*(?=\S)", "", name)
    return name.strip() or info["name"]


ASK = {}      # альбомы, чей год надо узнать


# Одинаковые копии альбома. Названия не сравниваем вовсе: одна и та же песня с двух концертов так же зовётся, но звучит иначе.
SAME = {}      # «папка|папка|приметы файлов» -> совпал ли звук всех песен
SAME_FILE = os.path.join(STATE, "same.json")
PAIRS, PAIRS_WAKE = collections.OrderedDict(), threading.Event()


def raw_sound(item, start, length):
    """Кусок песни отсчётами, два канала по 32 бита: так запись не зависит от формата файла."""
    f, at = item, 0
    if "::track" in item:
        f, at, _ = cue_part(item)
    return subprocess.run(["nice", "-n", "19", "ffmpeg", "-nostdin", "-v", "error", "-ss", f"{max(0, at + start):.4f}", "-t", f"{length:.4f}", "-i", "file:" + f,
                           "-map", "0:a:0", "-f", "s32le", "-c:a", "pcm_s32le", "-"], capture_output=True, timeout=120).stdout


def sound_form(item):
    f = cue_part(item)[0] if "::track" in item else item
    got = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=sample_rate,channels", "-of", "json", "file:" + f], capture_output=True, timeout=30)
    x = json.loads(got.stdout)["streams"][0]
    return int(x["sample_rate"]), int(x["channels"])


def same_song(a, b, seconds):
    """Тот же звук отсчёт в отсчёт, пусть и сдвинутый: у разных копий одного диска начало отличается на доли секунды."""
    form = sound_form(a)
    if form != sound_form(b):
        return False
    frame, heard = form[1] * 4, 0
    piece = min(5.0, seconds / 6)
    for part in (0.15, 0.45, 0.72):      # до самого конца не доходим: у сдвинутой копии хвост обрезан
        at = seconds * part
        x, y = raw_sound(a, at, piece), raw_sound(b, at - 1.6, piece + 3.2)
        if len(x) < frame * 1000:
            return False
        if len(set(x[k:k + frame] for k in range(0, len(x), frame * 97))) < 20:
            continue      # тишина ничего не доказывает
        i = y.find(x)
        while i > 0 and i % frame:
            i = y.find(x, i + 1)
        if i < 0:
            return False
        heard += 1
    return heard > 0


def same_album(a, b):
    """Каждой песне одной папки нашлась такая же в другой."""
    left = list(b)
    for item, sec in a:
        near = sorted((x for x in left if abs(x[1] - sec) < 1.6), key=lambda x: abs(x[1] - sec))
        hit = next((x for x in near if same_song(item, x[0], min(sec, x[1]))), None)
        if not hit:
            return False
        left.remove(hit)
    return not left


def same_watch():
    try:
        with open(SAME_FILE) as f:
            SAME.update(json.load(f))
    except (OSError, ValueError):
        pass
    while True:
        PAIRS_WAKE.wait(60)
        PAIRS_WAKE.clear()
        news = False
        while PAIRS:
            key, (a, b) = PAIRS.popitem(last=False)
            if key in SAME:
                continue
            try:
                SAME[key] = same_album(a, b)
            except (OSError, ValueError, KeyError, IndexError, StopIteration, subprocess.SubprocessError):
                SAME[key] = False      # файл не читается: считаем альбомы разными
            news = news or SAME[key]
            try:
                with open(SAME_FILE + ".tmp", "w") as f:
                    json.dump(SAME, f)
                os.replace(SAME_FILE + ".tmp", SAME_FILE)
            except OSError:
                pass
        if news:
            LOOK.set()


def find_copies(albums, seen):
    """Лишние копии: папка -> папка, которую оставляем. Сравниваем только альбомы с тем же числом песен той же длины."""
    root, songs = os.path.realpath(MUSIC), collections.defaultdict(list)
    for item, t in seen.items():
        songs[top_dir(os.path.dirname(item.split("::track")[0]))].append((os.path.join(root, item), float(t["duration"] or 0)))
    sizes = collections.defaultdict(list)
    for x in albums:
        got = songs.get(x["path"])
        if got and all(d > 5 for _, d in got):
            sizes[len(got)].append((x["path"], sorted(got, key=lambda y: y[1])))
    boss = {}

    def head(p):
        while boss.get(p, p) != p:
            p = boss[p]
        return p
    for group in sizes.values():
        group.sort(key=lambda g: g[0])
        for i, (pa, a) in enumerate(group):
            for pb, b in group[i + 1:]:
                if any(abs(x[1] - y[1]) > 1.5 for x, y in zip(a, b)):
                    continue
                try:
                    sign = hashlib.sha256("|".join(f"{f}{st.st_size}{st.st_mtime_ns}" for l in (a, b) for f in sorted({y[0].split("::track")[0] for y in l}) for st in [os.stat(f)])
                                          .encode(errors="surrogateescape")).hexdigest()
                except OSError:
                    continue
                if sign not in SAME:
                    PAIRS[sign] = (a, b)
                    PAIRS_WAKE.set()
                elif SAME[sign]:
                    x, y = sorted((head(pa), head(pb)), key=lambda p: (not own_cover(p), bool(re.search(r"(?i)copy|копия|\(\d\)$", p)), len(p), p))
                    boss[y] = x
    return {p: head(p) for p in boss if head(p) != p}


def own_cover(top):
    return (cover_in(os.path.join(os.path.realpath(MUSIC), top), 0) or "").lower().endswith(PICS)


EXTRA_LOCK = threading.Lock()


def find_extra():
    with EXTRA_LOCK:      # обход по расписанию и кнопка «Скрыть» не мешают друг другу
        look_extra()


def look_extra():
    """Одна папка, один альбом. Находит папки, которых нет среди альбомов движка, и издания, которые движок склеил по одинаковым тегам."""
    ids = [p["instance_id"] for p in ma("config/providers") if p.get("domain") == "filesystem_local"]
    if not ids:
        return
    root = os.path.realpath(MUSIC)
    files = collections.Counter()
    where, parts = {}, collections.defaultdict(list)
    for d in sound_dirs(root):
        if d != root:
            rel = os.path.relpath(d, root)
            files[top_dir(rel)] += sum(f.lower().endswith(SOUND) for f in os.listdir(d))
            where.setdefault(top_dir(rel), d)
            parts[top_dir(rel)].append(d)
    joined = {t for t, ds in parts.items() if len(ds) > 1 and all(os.path.relpath(d, root) == t or DISC.fullmatch(os.path.basename(d)) or MARK.search(os.path.basename(d)) for d in ds) and one_album(t, ds)}
    seen, cover_by, split = {}, collections.defaultdict(set), []
    for t in pages("music/tracks/library_items", provider=ids):
        for m in t["provider_mappings"]:
            if m["provider_domain"] == "filesystem_local":
                seen[m["item_id"]] = {"name": t["name"], "by": ", ".join(a["name"] for a in t.get("artists") or []), "uri": t["uri"],
                                      "n": t.get("track_number") or 0, "duration": t.get("duration") or 0, "fmt": m.get("audio_format")}
    whole, fixes, ask = [], {}, {}

    def known(artist, title):
        if not plain(artist) or not plain(title) or plain(artist) in ("various artists", "va", "unknown artist"):
            return None
        ask[artist, title] = True
        return YEARS.get(year_key(artist, title), (None,))[0]
    for a in pages("music/albums/library_items", provider=ids):
        count, cue = collections.Counter(), set()
        tracks = ma("music/albums/album_tracks", item_id=str(a["item_id"]), provider_instance_id_or_domain="library")
        for t in tracks:
            for m in t.get("provider_mappings", []):
                if m["provider_domain"] == "filesystem_local":
                    f = m["item_id"].split("::track")
                    top = top_dir(os.path.dirname(f[0]))
                    count[top] += 1
                    if len(f) > 1:
                        cue.add(top)
        whole.append((a["item_id"], (a["name"], next((x["name"] for x in a.get("artists") or []), ""), a.get("year")), count, [t for t, n in count.items() if t in files and (t in cue or n >= 0.6 * files[t])], len(tracks), cue))
    shown = set()      # папки, которые показываем сами: движок смешал в альбоме две копии, копию из Qobuz или не все файлы
    for _, _, count, own, n, cue in whole:
        if own and (len(count) > 1 or own[0] in joined or n != count[own[0]] or own[0] not in cue and n != files[own[0]]):
            shown.update(own)
            shown.update(t for t, k in count.items() if k > 2 and t in files)      # вторая копия среди других песен: тоже не теряем
        shown.update(t for t in count if t in joined)      # диски одного альбома всегда вместе
    solo = []
    for ident, (title, artist, year0), count, own, n, cue in whole:
        if count and (set(count) <= shown or shown & set(own)):
            split.append(str(ident))
        else:
            for t in count:
                cover_by[t].add(ident)
            top = own[0] if len(own) == 1 else None      # год и название берём из имени папки, если в тегах другое
            fix = {"year": top and folder_year(os.path.basename(top)) or known(artist, no_year(title)), "name": no_year(title) if no_year(title) != title else None}
            solo.append({"id": str(ident), "path": top, "artist": artist, "name": fix["name"] or title, "title": title, "year": fix["year"] or year0})
            if any(fix.values()):
                fixes[str(ident)] = {k: v for k, v in fix.items() if v}
    for t in shown:
        cover_by.pop(t, None)
        where.setdefault(t, os.path.join(root, t))
    out = []
    for top, d in where.items():
        d = main_dir(parts.get(top) or [d])
        if cover_by.get(top):
            continue
        try:
            i = dir_info(d)
        except OSError:
            continue
        out.append({"path": top, "artist": i["artist"], "name": no_year(undisc(i["album"] or edition(top, i))) if top in joined else i["name"].rsplit(" (", 1)[0] if DISC.fullmatch(os.path.basename(d)) else i["name"], "year": folder_year(os.path.basename(top)) or known(i["artist"], undisc(i["album"] or edition(top, i))) or i["year"],
                    "title": undisc(i["album"] or i["name"])})
    # Издания одного альбома (Reload и Reload LP Remastered) зовём по именам папок и держим рядом.
    kin, order_ = collections.defaultdict(list), {}
    for x in out + solo:
        x["path"] = x["path"] or ""
        words = re.sub(r"\b(lp|cd|vinyl|винил|ремастер)\b", " ", plain(x["title"])).split()
        kin[re.sub(r"^the ", "", plain(x["artist"])), " ".join(words) or plain(x["title"])].append(x)
    for (_, title), xs in kin.items():
        first = min((x["year"] for x in xs if x["year"]), default=9999)
        alts = [no_year(undisc(edition(x["path"], x))) if x["path"] else x["name"] for x in xs]
        alts = [x["name"] if plain(a) == plain(x["artist"]) else a for a, x in zip(alts, xs)]      # папка названа просто именем группы: берём название из тегов
        alts = [a if a == x["name"] or difflib.SequenceMatcher(None, plain(a), plain(x["title"])).find_longest_match().size >= min(4, len(plain(x["title"]))) else f"{x['name']} ({a})"
                for a, x in zip(alts, xs)]      # папка «LP Remastered» внутри «Reload»: добавляем название
        if len({a.casefold() for a in alts}) < len(alts):      # названы одинаково: показываем имя папки целиком
            alts = [os.path.basename(x["path"]) or x["name"] for x in xs]
        for x, alt in zip(xs, alts):
            if len(xs) > 1:
                x["name"] = alt
                if "id" in x:
                    fixes.setdefault(x["id"], {})["name"] = alt
            order_[x.get("id") or x["path"]] = [first, title]
    for x in out:
        x.pop("title")
    # Лишние копии и то, что спрятал хозяин, в медиатеке не показываем. Файлы остаются на месте.
    show, hide = set(CONF.get("apart", [])), set(CONF.get("hide", []))
    copies, gone = find_copies([x for x in out + solo if x["path"]], seen), []
    for x in out + solo:
        why = "hide" if x["path"] in hide else "copy" if x["path"] in copies and x["path"] not in show else ""
        if x["path"] and why:
            gone.append({"path": x["path"], "name": x["name"], "artist": x["artist"], "why": why, "of": copies.get(x["path"], "") if why == "copy" else ""})
            if "id" in x:
                split.append(x["id"])
    lost = {g["path"] for g in gone}
    out = [x for x in out if x["path"] not in lost]
    TRACKS.clear()
    TRACKS.update(seen)
    EXTRA.update(list=out, split=split, fix=fixes, kin=order_, gone=gone)
    ASK.clear()
    ASK.update(ask)


def folder_tracks(path):
    """Песни альбома-папки по порядку, с CD1, CD2 и образами, разрезанными по CUE."""
    root, out = os.path.realpath(MUSIC), []
    for at, dirs, names_ in itertools.chain.from_iterable(os.walk(x) for x in discs(path)):
        dirs[:] = sorted((d for d in dirs if not hidden(d)), key=disc_order)
        rel = os.path.relpath(at, root)
        cue = sorted(k for k in TRACKS if "::track" in k and os.path.dirname(k.split("::track")[0]) == rel)
        fs = [os.path.join(rel, f) for f in sorted(names_, key=order) if f.lower().endswith(SOUND) and not hidden(f)]
        items = [f for f in fs if f in TRACKS] or cue or fs
        items = fs if any(f in TRACKS for f in fs) else items
        for f in items:
            k = TRACKS.get(f) or {}
            out.append({"path": f, "name": k.get("name") or re.sub(r"^\d+[\s.\-_]+(?=\S)", "", os.path.splitext(os.path.basename(f))[0]),
                        "by": k.get("by", ""), "uri": k.get("uri", ""), "n": k.get("n", 0), "duration": k.get("duration", 0), "fmt": k.get("fmt")})
        if len(out) > 1000:
            break
    return out


# Динамический диапазон, как у известного измерителя TT DR: чем больше число, тем живее запись.
DR, DR_LOCK, DR_WAKE = {}, threading.Lock(), threading.Event()
DR_TODO = collections.OrderedDict()
DR_FILE = os.path.join(STATE, "dr.json")


def cue_part(item):
    """Песня внутри образа: файл, начало и длина по листу CUE."""
    cue, n = item.rsplit("::track", 1)
    raw = open(cue, "rb").read(1 << 20)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1251", "replace")
    src, now, marks = "", 0, []
    for line in text.splitlines():
        if m := re.match(r'(?i)\s*FILE\s+"?(.+?)"?\s+\w+\s*$', line):
            src = m[1]
        elif m := re.match(r"(?i)\s*TRACK\s+(\d+)", line):
            now = int(m[1])
        elif m := re.match(r"(?i)\s*INDEX\s+01\s+(\d+):(\d+):(\d+)", line):
            marks.append((now, src, int(m[1]) * 60 + int(m[2]) + int(m[3]) / 75))
    k = next(i for i, x in enumerate(marks) if x[0] == int(n))
    f = os.path.join(os.path.dirname(cue), os.path.basename(marks[k][1]))
    if not os.path.exists(f):      # в листе часто записано старое имя образа
        d = os.path.dirname(cue)
        near = [x for x in os.listdir(d) if x.lower().endswith(SOUND)]
        stem = os.path.splitext(os.path.basename(cue))[0]
        f = os.path.join(d, next((x for x in near if os.path.splitext(x)[0] == stem), near[0] if len(near) == 1 else ""))
    end = marks[k + 1][2] if k + 1 < len(marks) and marks[k + 1][1] == marks[k][1] else None
    return f, marks[k][2], end and end - marks[k][2]


def measure_dr(item):
    """DR одной песни. По каналам: 20% самых громких трёхсекундных кусков против второго по величине пика."""
    f, cut = item, []
    if "::track" in item:
        f, start, length = cue_part(item)
        cut = ["-ss", f"{start:.3f}", *(["-t", f"{length:.3f}"] if length else [])]
    if not os.path.isfile(f):
        raise OSError("нет файла")
    rate = 88200
    if not f.lower().endswith((".dsf", ".dff", ".dsd")):
        got = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=sample_rate", "-of", "csv=p=0", "file:" + f], capture_output=True, text=True, timeout=30)
        rate = int(re.search(r"\d+", got.stdout)[0])
    af = f"aresample={rate}:osf=flt,asetnsamples=n={rate * 3}:p=0,astats=metadata=1:reset=1:measure_overall=none:measure_perchannel=RMS_level+Peak_level,ametadata=mode=print:file=-"
    out = subprocess.run(["nice", "-n", "19", "ffmpeg", "-nostdin", "-v", "error", *cut, "-i", "file:" + f, "-map", "0:a:0", "-af", af, "-f", "null", "-"],
                         capture_output=True, text=True, timeout=900).stdout
    rms, peak = collections.defaultdict(list), collections.defaultdict(list)
    for ch, what, v in re.findall(r"astats\.(\d+)\.(RMS|Peak)_level=(\S+)", out):
        x = 0.0 if v in ("-inf", "nan") else 10 ** (float(v) / 20)
        (rms if what == "RMS" else peak)[ch].append(x)
    got = []
    for ch in rms:
        a, b = sorted(rms[ch]), sorted(peak[ch])
        loud = a[-max(1, int(len(a) * 0.2 + 0.5)):]
        mid = math.sqrt(2 * sum(x * x for x in loud) / len(loud))
        top = b[-2] if len(b) > 1 else b[-1]
        if mid > 0 and top > 0:
            got.append(max(0, 20 * math.log10(top / mid)))
    if not got:
        raise ValueError("тишина")
    return int(sum(got) / len(got) + 0.5)


def dr_of(paths, first=False):
    """Готовые значения. Чего ещё нет, ставим в очередь: null значит «считается», -1 «измерить нельзя»."""
    out = {}
    for rel in paths:
        path = in_music(rel.split("::track")[0])
        if not path or not os.path.isfile(path):
            continue
        st = os.stat(path)
        key = f"{rel}|{st.st_mtime_ns}|{st.st_size}"
        out[rel] = DR.get(key)
        if out[rel] is None:
            with DR_LOCK:
                DR_TODO[key] = path + ("::track" + rel.rsplit("::track", 1)[1] if "::track" in rel else "")
                if first:
                    DR_TODO.move_to_end(key, last=False)
                while len(DR_TODO) > 300:
                    DR_TODO.popitem()
            DR_WAKE.set()
    return out


def dr_watch():
    try:
        with open(DR_FILE) as f:
            DR.update(json.load(f))
    except (OSError, ValueError):
        pass
    while True:
        DR_WAKE.wait()
        DR_WAKE.clear()
        while DR_TODO:
            with DR_LOCK:
                key, item = DR_TODO.popitem(last=False)
            if key in DR:
                continue
            try:
                DR[key] = measure_dr(item)
            except (OSError, ValueError, KeyError, IndexError, TypeError, StopIteration, subprocess.SubprocessError):
                DR[key] = -1
            try:
                with open(DR_FILE + ".tmp", "w") as f:
                    json.dump(DR, f, ensure_ascii=True)
                os.replace(DR_FILE + ".tmp", DR_FILE)
            except OSError:
                pass


def extra_watch():
    while True:
        LOOK.clear()
        try:
            find_extra()
        except (MAError, OSError, KeyError, TypeError):
            pass
        LOOK.wait(45)


SCAN = {"at": 0, "now": None}


def scanning():
    """Читает ли движок сейчас папку с музыкой: доля готового в процентах или None."""
    if time.time() - SCAN["at"] > 6:
        SCAN["at"] = time.time()
        try:
            run = [t for t in ma("tasks/list") if (t.get("metadata") or {}).get("task_domain") == "music_sync" and t.get("status") in ("pending", "running")
                   and "filesystem_local" in json.dumps([t.get("id"), t.get("metadata")])]
            SCAN["now"] = max((int(t.get("progress") or 0) for t in run), default=None)
        except (MAError, OSError, ValueError, TypeError):
            SCAN["now"] = None
    return SCAN["now"]


def names(d):
    """Исполнитель и альбом: из тегов, иначе из имени папки «Исполнитель - Альбом»."""
    out = []
    t = dir_tags(d)
    if t:
        for a in dict.fromkeys(x for x in (t.get("album_artist") or t.get("albumartist"), t.get("artist")) if x):
            if t.get("album"):
                out.append((a, t["album"]))
    if DISC.fullmatch(os.path.basename(d)):
        d = os.path.dirname(d)
    base, up = os.path.basename(d), os.path.basename(os.path.dirname(d))
    parts = [x for x in re.split(r"\s+[-–—]\s+", re.sub(r"[_]", " ", base)) if plain(x)]
    if len(parts) >= 2:
        out += [(parts[0], parts[-1]), (parts[0], parts[1])]
    if os.path.dirname(d) != os.path.realpath(MUSIC):
        out += [(up, parts[-1] if parts else base)]
    return list(dict.fromkeys(out))


EDITION = re.compile(r"(?i)[\[({]((?:[^\])}]*?\b(?:remaster(?:ed)?|ремастер|deluxe|edition|version|expanded|anniversary|bonus|reissue|mono|stereo|explicit|special|limited|"
                     r"records|flac|dsd|sacd|vinyl|lp|cd|web|japan\w*|hi-?res|mfsl|издание|dis[ck]\s*\d+|cd\s*\d+|диск\s*\d+)\b[^\])}]*)|[\d\s,./-]+)[\])}]")


def titles(artist, album):
    """Что искать: сначала полное название, без пометок об издании, и лишь потом без всего, что в скобках.
    «Gorillaz (G-Sides)» без скобок стало бы альбомом «Gorillaz», поэтому совпадения с именем группы не берём."""
    album = undisc(album)
    full = " ".join(re.sub(r"[\[\](){}]", " ", EDITION.sub(" ", album)).split()) or album
    bare = " ".join(re.sub(r"[\[({][^\])}]*[\])}]", " ", album).split())
    out = [full]
    if artist and full.casefold().startswith(artist.casefold() + " "):      # «Gorillaz (G-Sides)», «Gorillaz - G-Sides»
        out.append(full[len(artist):].strip(" -–—:."))
    if bare and plain(bare) != plain(artist):
        out.append(bare)
    got = {}
    for x in out:
        if plain(x):
            got.setdefault(plain(x), x)
    return list(got.values()) or [album]


KINDS = (("remaster", r"remaster|ремастер"), ("deluxe", r"deluxe|expanded|anniversary|special|bonus|super|definitive|collector|box"), ("live", r"\blive\b|концерт"),
         ("mono", r"\bmono\b"), ("demo", r"\bdemos?\b"), ("single", r"\bsingle\b"), ("karaoke", r"karaoke|tribute|instrumental"))


def kinds(text):
    """Чем издание отличается от обычного: ремастер, расширенное, концерт."""
    return {k for k, rx in KINDS if re.search(rx, str(text or ""), re.I)}


def release_info(d):
    """Всё, что папка и теги говорят об издании: номера, год, носитель, число песен."""
    t, root = dir_tags(d), os.path.realpath(MUSIC)
    top = os.path.join(root, top_dir(os.path.relpath(d, root)))
    text = " ".join([os.path.basename(top), os.path.basename(d) if d != top else "", str(t.get("album") or "")])
    tag = lambda *ks: next((str(t[k]).strip() for k in ks if str(t.get(k) or "").strip()), "")
    years = YEAR.search(str(folder_year(os.path.basename(top)) or "")) or YEAR.search(tag("date", "year"))
    code = re.sub(r"\D", "", tag("barcode", "upc", "ean"))
    parts = [x for y in discs(top) for x in sound_dirs(y)]
    return {"id": tag("musicbrainz_albumid", "musicbrainz_album_id"), "group": tag("musicbrainz_releasegroupid", "musicbrainz_release_group_id"),
            "code": code if 8 <= len(code) <= 14 else "", "cat": tag("catalognumber", "catalog_number", "catalog", "labelno"), "label": tag("label", "organization", "publisher"),
            "text": text, "year": years[0] if years else "", "vinyl": bool(re.search(r"(?i)\b(lp|vinyl|винил|side|сторона)\b", text)), "kinds": kinds(text),
            "n": 0 if any(f.lower().endswith(".cue") for x in parts for f in os.listdir(x)) else sum(f.lower().endswith(SOUND) for x in parts for f in os.listdir(x))}


MB_LOCK, MB_NEXT = threading.Lock(), [0.0]


def mb(what, query, limit=25):
    """Запрос к MusicBrainz: не чаще раза в секунду, а если он занят, то ещё несколько раз."""
    for wait in (3, 6, 12, 0):
        with MB_LOCK:      # обложки и годы ищут два потока, а частота общая
            time.sleep(max(0, MB_NEXT[0] - time.time()))
            MB_NEXT[0] = time.time() + 1.2
        try:
            return json.loads(web(f"https://musicbrainz.org/ws/2/{what}?fmt=json&limit={limit}&query={urllib.parse.quote_plus(query)}"))
        except urllib.error.HTTPError:
            time.sleep(wait)
    raise OSError("MusicBrainz занят")      # это не «обложки нет»: спросим в следующий раз


def caa(kind, ident):
    """Адрес лицевой обложки в Cover Art Archive, если она там есть."""
    if not re.fullmatch(r"[0-9a-f-]{36}", ident or ""):
        return None
    url = f"https://coverartarchive.org/{kind}/{ident}/front-500"
    try:
        return url if web(url) else None
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            return None
        raise


squash = lambda t: re.sub(r"[\W_]", "", str(t or "")).casefold()


def exact_cover(artist, title, i):
    """Обложка именно этого издания: по номеру релиза, штрихкоду, каталожному номеру, иначе по году, носителю, лейблу и числу песен."""
    clean = lambda t: re.sub(r'["\\\\]', " ", t).strip()
    best = []
    for x in mb("release", f'release:"{clean(title)}" AND artist:"{clean(artist)}"', 100).get("releases", []):
        who = [c.get("name") for c in x.get("artist-credit", []) if isinstance(c, dict)]
        if not alike(x.get("title"), title) or not any(alike(w, artist) for w in who):
            continue
        labels = x.get("label-info") or []
        cats = {squash(l.get("catalog-number")) for l in labels} - {""}
        marks = kinds(f"{x.get('title')} {x.get('disambiguation')}")
        vinyl = any("vinyl" in str(m.get("format")).casefold() for m in x.get("media") or [])
        n = 0
        if i["code"] and squash(x.get("barcode")).lstrip("0") == i["code"].lstrip("0"):
            n += 20
        if any(len(c) >= 5 and (c == squash(i["cat"]) or c in squash(i["text"])) for c in cats):
            n += 20
        if any(len(squash(l["label"].get("name"))) > 3 and squash(l["label"]["name"]) in squash(i["text"] + i["label"]) for l in labels if l.get("label")):
            n += 3
        if i["year"] and str(x.get("date") or "").startswith(i["year"]):
            n += 4
        elif i["year"] and x.get("date"):
            n -= 3
        n += (2 if vinyl else -3) if i["vinyl"] else 0
        if re.search(r"(?i)cassette|reel|8-track|dat|video|vhs", " ".join(str(m.get("format")) for m in x.get("media") or [])):      # у кассет обложку обрезали
            n -= 4
        n += 1 if i["n"] and x.get("track-count") == i["n"] else 0
        n -= 3 * len(marks - i["kinds"]) + len(i["kinds"] - marks)
        if n >= 4:
            best.append((n, x["id"]))
    best.sort(key=lambda b: -b[0])
    for n, ident in best[:4]:
        if n >= best[0][0] - 1 and (url := caa("release", ident)):
            return url
    return None


def shop_covers(q):
    """Альбомы из iTunes и Deezer по запросу: исполнитель, название, год, картинка."""
    q = urllib.parse.quote_plus(q)
    for n, shop in enumerate(("fr", "us")):
        if n:
            time.sleep(3)      # iTunes разрешает около 20 запросов в минуту
        for x in json.loads(web(f"https://itunes.apple.com/search?term={q}&entity=album&limit=15&country={shop}")).get("results", []):
            if x.get("artworkUrl100"):
                yield x.get("artistName"), x.get("collectionName"), str(x.get("releaseDate") or "")[:4], re.sub(r"/100x100bb(\.\w+)$", r"/1000x1000bb\1", x["artworkUrl100"])
    for x in json.loads(web(f"https://api.deezer.com/search/album?limit=15&q={q}")).get("data", []):
        if x.get("cover_xl"):
            yield x.get("artist", {}).get("name"), x.get("title"), "", x["cover_xl"]


def mb_covers(artist, album):
    clean = lambda t: re.sub(r'["\\\\]', " ", t).strip()
    for x in mb("release-group", f'releasegroup:"{clean(album)}"' + (f' AND artist:"{clean(artist)}"' if artist else ""), 6).get("release-groups", []):
        yield ", ".join(c.get("name", "") for c in x.get("artist-credit", []) if isinstance(c, dict)), x.get("title"), str(x.get("first-release-date") or "")[:4], \
            f"https://coverartarchive.org/release-group/{x['id']}/front-500"


def search_cover(pairs, i):
    """Обложка в MusicBrainz, iTunes, Deezer. Сначала точное издание, потом обычная обложка этого же альбома и только в конце другое его переиздание."""
    if url := caa("release", i["id"]) or caa("release-group", i["group"]):
        return url
    if i["code"]:
        for x in mb("release", f"barcode:{i['code']}", 5).get("releases", []):
            if url := caa("release", x["id"]):
                return url
    for artist, album in pairs:
        for title in titles(artist, album):
            if url := exact_cover(artist, title, i):
                return url
            shops = [(kinds(name) ^ i["kinds"], year, url) for who, name, year, url in shop_covers(f"{artist} {title}") if alike(who, artist) and alike(name, title)]
            same = [x for x in shops if not x[0]]
            if same:
                return sorted(same, key=lambda x: x[1] != i["year"])[0][2]
            for who, name, _, url in mb_covers(artist, title):
                if alike(who, artist) and alike(name, title) and not kinds(name) - i["kinds"] and (url := caa("release-group", url.split("/")[-2])):
                    return url
            if shops:
                return min(shops, key=lambda x: len(x[0]))[2]
    return None


PICKS = collections.OrderedDict()      # картинки, показанные для выбора: номер -> адрес или файл


def cover_home(rel):
    """Папка альбома, к которой относится выбранная вручную обложка."""
    path = in_music(rel.split("::track")[0])
    if not path:
        return None
    path = path if os.path.isdir(path) else os.path.dirname(path)
    root = os.path.realpath(MUSIC)
    return os.path.join(root, top_dir(os.path.relpath(path, root))) if path != root else None


def picked(rel):
    d = cover_home(rel)
    f = found_name(d) + ".pick" if d else ""
    return f if f and os.path.exists(f) else None


def from_shops(url):
    h = urllib.parse.urlsplit(url).hostname or ""
    return url.startswith("https://") and (h.endswith((".mzstatic.com", ".dzcdn.net")) or h == "coverartarchive.org")


def cover_choices(rel, q):
    """Все картинки, что лежат рядом с альбомом, и то, что нашлось в интернете."""
    d, out = cover_home(rel), []
    if not d:
        raise MAError("Альбом не найден")

    def add(src, label):
        n = hashlib.sha256(src.encode(errors="surrogateescape")).hexdigest()[:24]
        if n not in {x["id"] for x in out}:
            PICKS[n] = src
            out.append({"id": n, "label": label})
            while len(PICKS) > 400:
                PICKS.popitem(last=False)
    for at, dirs, files in os.walk(d):
        dirs[:] = sorted(x for x in dirs if not hidden(x))
        for f in sorted(files):
            if f.lower().endswith(PICS) and not hidden(f) and len(out) < 24:
                add(os.path.join(at, f), "Из папки: " + f)
    snd = next(sound_dirs(d, 1), None)
    f = snd and next((os.path.join(snd, x) for x in sorted(os.listdir(snd)) if x.lower().endswith(SOUND)), None)
    try:
        if f and thumb(f, 160):
            add(f, "Внутри файла")
    except (OSError, subprocess.SubprocessError):
        pass
    i = dir_info(snd or d)
    want = " ".join(q.split())[:120] or f"{i['artist']} {titles(i['artist'], i['name'])[0]}"
    try:
        for who, name, year, url in shop_covers(want):
            add(url, " · ".join(x for x in (who, name, year) if x))
    except (OSError, ValueError):
        pass
    try:
        for who, name, year, url in mb_covers("" if q else i["artist"], q or titles(i["artist"], i["name"])[0]):
            add(url, " · ".join(x for x in (who, name, year) if x))
    except (OSError, ValueError):
        pass
    return {"q": want, "list": out[:48], "picked": bool(picked(rel))}


WANT = collections.OrderedDict()      # папки, чью обложку сейчас ждут на экране: их ищем первыми
WAKE = threading.Event()


def want_cover(rel):
    path = in_music(rel)
    if path:
        path = path if os.path.isdir(path) else os.path.dirname(path)
        for d in sound_dirs(path, 1):
            if d != os.path.realpath(MUSIC) and not (os.path.exists(found_name(d) + ".no2") and os.path.exists(found_name(d) + ".v3")):
                WANT[d] = True
                WAKE.set()


def found_name(d):
    return os.path.join(FOUND, hashlib.sha256(d.encode(errors="surrogateescape")).hexdigest())


CHANGED = set()      # чьи картинки сменились: экранам пора взять новые, но не чаще раза в пять минут


YEARS = {}      # «исполнитель|альбом» -> [год первого выхода или None, когда спрашивали]
YEARS_FILE = os.path.join(STATE, "years.json")


def year_key(artist, title):
    return plain(artist) + "|" + plain(undisc(title))


def first_year(artist, title):
    """Год, когда альбом впервые вышел: у переизданий и оцифровок в тегах часто стоит другой."""
    clean = lambda t: re.sub(r'["\\\\]', " ", t).strip()
    for name in titles(artist, title):
        got = []
        for x in mb("release-group", f'releasegroup:"{clean(name)}" AND artist:"{clean(artist)}"', 50).get("release-groups", []):
            who = [c.get("name") for c in x.get("artist-credit", []) if isinstance(c, dict)]
            year = YEAR.match(str(x.get("first-release-date") or ""))
            if year and alike(x.get("title"), name) and any(alike(w, artist) for w in who):
                second = {str(t).casefold() for t in x.get("secondary-types") or []}
                odd = len(second - (kinds(title) | {"soundtrack"})) + 3 * len(kinds(x.get("title")) - kinds(title))
                rank = (odd, {"album": 0, "ep": 1}.get(str(x.get("primary-type")).casefold(), 2), plain(x["title"]) != plain(name), int(year[0]))
                got.append(rank)
        if got:
            return min(got)[-1]
        got = [int(y) for who, n, y, _ in shop_covers(f"{artist} {name}") if y.isdigit() and alike(who, artist) and alike(n, name)]
        if got:
            return min(got)
    return None


def year_watch():
    """Узнаёт годы альбомов, если их нет в имени папки. Новые альбомы попадают сюда сами."""
    try:
        with open(YEARS_FILE) as f:
            YEARS.update(json.load(f))
    except (OSError, ValueError):
        pass
    while True:
        for artist, title in list(ASK):
            key = year_key(artist, title)
            if key in YEARS and (YEARS[key][0] or time.time() - YEARS[key][1] < 14 * 86400):
                continue
            try:
                YEARS[key] = [first_year(artist, title), time.time()]
            except (OSError, ValueError, KeyError, AttributeError, TypeError):
                time.sleep(20)      # нет сети или сервис занят: вернёмся к этому альбому в следующий круг
                continue
            try:
                with open(YEARS_FILE + ".tmp", "w") as f:
                    json.dump(YEARS, f)
                os.replace(YEARS_FILE + ".tmp", YEARS_FILE)
            except OSError:
                pass
        time.sleep(30)


def tell_covers():
    CHANGED.clear()
    save(covers=int(CONF.get("covers", 0)) + 1)


def find_cover(d, root):
    """Ищет обложку одной папке. True, если пришлось обращаться в интернет. Неудачу повторяем через неделю."""
    base = found_name(d)
    fresh = os.path.exists(base + ".v3")      # картинки, найденные прежним, менее точным поиском, проверяем заново
    if fresh and (os.path.exists(base + ".jpg") or os.path.exists(base + ".no2") and time.time() - os.path.getmtime(base + ".no2") < 7 * 86400):
        return False
    try:
        if cover(os.path.relpath(d, root), 512):
            return False
        try:
            url, sure = search_cover(names(d)[:4], release_info(d)), True
        except OSError:      # MusicBrainz занят: пока берём обложку из магазина, а точную поищем в следующий круг
            if os.path.exists(base + ".jpg"):
                raise
            i, sure = release_info(d), False
            url = next((u for a, b in names(d)[:4] for t in titles(a, b) for who, name, _, u in shop_covers(f"{a} {t}")
                        if alike(who, a) and alike(name, t) and not kinds(name) - i["kinds"]), None)
            if not url:
                raise
        if url and from_shops(url):
            data = web(url)
            if data.startswith((b"\xff\xd8", b"\x89PNG")):
                with open(base + ".tmp", "wb") as f:
                    f.write(data)
                os.replace(base + ".tmp", base + ".jpg")
                if sure:
                    open(base + ".v3", "w").close()
                CHANGED.add(d)
                return True
        if not fresh and os.path.exists(base + ".jpg"):
            os.unlink(base + ".jpg")
            CHANGED.add(d)
        open(base + ".no2", "w").close()
        open(base + ".v3", "w").close()
    except (OSError, ValueError, AttributeError, TypeError, subprocess.SubprocessError) as e:
        print("Обложка:", type(e).__name__, file=sys.stderr)      # нет сети или сервис занят: повторим в следующий круг
        time.sleep(5)
    return True


def find_covers():
    """Обходит все папки с музыкой. Те, что открыты на экране, пропускает вперёд."""
    os.makedirs(FOUND, exist_ok=True)
    root = os.path.realpath(MUSIC)
    todo, told = collections.deque(d for d in sound_dirs(root) if d != root), time.time()
    while todo or WANT:
        try:
            d = WANT.popitem()[0]
        except KeyError:
            d = todo.popleft()
        if find_cover(d, root):
            time.sleep(2)
        if CHANGED and time.time() - told > 300:
            told = time.time()
            tell_covers()
    if CHANGED:
        tell_covers()


NATIVE = {".mp3": "audio/mpeg", ".flac": "audio/flac", ".wav": "audio/wav", ".m4a": "audio/mp4", ".ogg": "audio/ogg", ".opus": "audio/ogg"}
CONVERT = threading.Lock()


def in_music(rel):
    root = os.path.realpath(MUSIC)
    path = os.path.realpath(os.path.join(root, rel))
    return path if path.startswith(root + "/") else None


def for_browser(path, convert):
    """Файл для прослушивания в браузере. DSD, APE и подобное сначала превращаем во FLAC и храним недолго."""
    ext = os.path.splitext(path)[1].lower()
    if ext in NATIVE and not convert:
        return path, NATIVE[ext]
    st = os.stat(path)
    d = os.path.join(STATE, "stream")
    os.makedirs(d, exist_ok=True)
    out = os.path.join(d, hashlib.sha256(f"{path}|{st.st_mtime_ns}|{st.st_size}".encode(errors="surrogateescape")).hexdigest() + ".flac")
    with CONVERT:
        if not os.path.exists(out):
            old = sorted((e for e in os.scandir(d)), key=lambda e: e.stat().st_atime)
            for e in old[:-15]:
                os.unlink(e.path)
            r = subprocess.run(["nice", "-n", "10", "ffmpeg", "-nostdin", "-y", "-v", "error", "-i", "file:" + path, "-map", "0:a:0", "-map_metadata", "-1",
                                "-af", "aresample=48000", "-sample_fmt", "s32", "-c:a", "flac", "-compression_level", "2", "-f", "flac", out + ".tmp"],
                               stderr=subprocess.DEVNULL, timeout=300)
            if r.returncode:
                raise OSError("не читается")
            os.replace(out + ".tmp", out)
    os.utime(out)
    return out, "audio/flac"


def album_path(item):
    """Файл одной из песен альбома: обложка лежит рядом с ним, а папка может называться как угодно."""
    for t in ma("music/albums/album_tracks", item_id=item, provider_instance_id_or_domain="library"):
        for m in t.get("provider_mappings", []):
            if m["provider_domain"] == "filesystem_local":
                return m["item_id"].split("::track")[0]
    raise KeyError(item)


def cover_watch():
    """Нет своей обложки: движок ищет её в Cover Art Archive (MusicBrainz), iTunes и других. Сам он делает это раз в сутки."""
    tried = set()
    WAKE.wait(60)
    while True:
        WAKE.clear()
        try:
            find_covers()
        except OSError:
            pass
        try:
            for kind in ("albums", "artists"):
                off = 0
                while True:
                    page = ma(f"music/{kind}/library_items", limit=200, offset=off)
                    for o in page:
                        if o["uri"] in tried or o.get("image") or (o.get("metadata") or {}).get("images"):
                            continue
                        tried.add(o["uri"])
                        try:
                            if kind == "albums" and (cover(p := album_path(o["item_id"]), 512) or found_path(p)):
                                continue
                        except (KeyError, OSError, subprocess.SubprocessError):
                            pass
                        try:
                            ma("metadata/update_metadata", item=o["uri"])
                        except MAError:
                            pass
                        if WANT:
                            find_covers()
                        time.sleep(3)      # не чаще, чтобы не мешать музыке и не перегружать чужие серверы
                    off += len(page)
                    if len(page) < 200:
                        break
        except (MAError, OSError, KeyError, TypeError):
            pass
        WAKE.wait(180)


# Гости слушают на своём устройстве только музыку с дисков владельца. Сервисы, колонки, настройки и пароль им недоступны.
GUEST_PORT = int(E("AUDIOHUB_GUEST_PORT", "8092"))
GUEST_LISTS = {f"music/{k}/library_items" for k in ("albums", "artists", "tracks", "playlists")}
GUEST_ITEMS = {"music/albums/album_tracks", "music/playlists/playlist_tracks", "music/artists/artist_albums", "music/artists/artist_tracks",
               "music/artists/top_tracks", "music/albums/get", "music/artists/get", "music/tracks/get"}


def guest_by(token):
    return next((g for g in CONF.get("guests") or [] if token and hmac.compare_digest(g["token"].encode(), token.encode())), None)


def on_disk(x):
    return str(x.get("provider", "")).startswith("filesystem_local") or any(
        m.get("provider_domain") == "filesystem_local" for m in x.get("provider_mappings") or [])


def guest_ma(c, a):
    """Что гость может спросить у движка: только чтение и только то, что лежит на дисках."""
    if c == "music/recommendations":      # подборки приходят от сервисов
        return []
    disks = [{k: p.get(k) for k in ("type", "domain", "instance_id", "enabled", "name", "default_name")}
             for p in ma("config/providers") if p.get("domain") == "filesystem_local"]
    ids = [p["instance_id"] for p in disks]
    if c == "config/providers":
        return disks
    if not ids:
        raise MAError("Медиатека ещё настраивается")
    if c in GUEST_LISTS:
        a = {k: a[k] for k in ("limit", "offset", "order_by", "search") if k in a}
        return [x for x in ma(c, provider=ids, **a) if on_disk(x)]
    if c in GUEST_ITEMS and (a.get("provider_instance_id_or_domain") == "library" or a.get("provider_instance_id_or_domain") in ids):
        got = ma(c, item_id=str(a["item_id"]), provider_instance_id_or_domain=a["provider_instance_id_or_domain"])
        if isinstance(got, list):
            return [x for x in got if on_disk(x)]
        if on_disk(got):
            return got
    if c == "music/search":
        got = ma(c, search_query=str(a["search_query"])[:200], limit=25, providers=["library"])
        return {k: [x for x in got.get(k) or [] if on_disk(x)] for k in ("artists", "albums", "tracks", "playlists")}
    if c == "music/browse" and str(a.get("path", "")).split("://")[0] in ids:
        return [x for x in ma(c, path=a["path"], limit=0) if on_disk(x) or x.get("name") == ".."]
    if c == "music/item_by_uri" and str(a.get("uri", "")).split("://")[0] in ["library", *ids]:
        got = ma(c, uri=a["uri"])
        if on_disk(got):
            return got
    raise PermissionError(c)


class H(BaseHTTPRequestHandler):
    guests_only = False
    protocol_version = "HTTP/1.1"
    server_version = "AudioHub"
    sys_version = ""
    timeout = 60

    def log_message(self, *a):
        pass

    def session(self):
        for part in sorted(self.headers.get("Cookie", "").split(";"), key=lambda x: "audiohub_guest" in x):
            k, _, v = part.strip().partition("=")
            if k == "audiohub_guest" and (g := guest_by(v)):
                return {"exp": float("inf"), "local": False, "guest": g["name"], "id": g["id"]}
            if k == "audiohub" and not self.guests_only:
                if (real := screen_token()) and hmac.compare_digest(v.encode(), real.encode()):
                    return {"exp": float("inf"), "local": True}
                s = SESSIONS.get(hashlib.sha256(v.encode()).hexdigest())
                if s and s["exp"] > time.time():
                    return s
        return None

    def out(self, code, body=b"", ctype="application/json; charset=utf-8", **h):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        h.setdefault("Cache_Control", "no-store")
        for k, v in h.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def cookie(self, tok):
        return f"audiohub={tok}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_TTL}"

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path == "/kiosk" and not self.guests_only:
            k = urllib.parse.parse_qs(u.query).get("k", [""])[0]
            real = first(os.path.join(RUN, "kiosk.key"))
            if real and hmac.compare_digest(k, real):
                return self.out(302, b"", Location="/", Set_Cookie=self.cookie(new_session(True)))
            return self.out(403, {"error": "Нет доступа"})
        m = re.fullmatch(r"/g/([\w-]{20,64})", u.path)
        if m:
            if not guest_by(m[1]):
                return self.out(404, "Эта ссылка больше не действует".encode(), "text/plain; charset=utf-8")
            return self.out(302, b"", Location="/", Set_Cookie=f"audiohub_guest={m[1]}; Path=/; HttpOnly; SameSite=Lax; Max-Age={400 * 86400}")
        if u.path in ("/", "/index.html"):
            csp = ("default-src 'self'; media-src 'self' data:; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
                   "script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            return self.file("index.html", "text/html; charset=utf-8", Content_Security_Policy=csp)
        if u.path in ("/app.js", "/live.js", "/app.css", "/icon.svg", "/manifest.json"):
            t = {"js": "text/javascript", "css": "text/css", "svg": "image/svg+xml", "json": "application/manifest+json"}
            return self.file(u.path[1:], t[u.path.rsplit(".", 1)[1]] + "; charset=utf-8")
        s = self.session()
        if u.path == "/api/hello":
            first_run = not CONF.get("password")
            if self.guests_only or s and s.get("guest"):
                return self.out(200, {"first_run": False, "auth": bool(s), "guest": True, "local": False, "name": CONF.get("name", "AudioHub")})
            return self.out(200, {"first_run": first_run, "auth": bool(s), "local": bool(s and s["local"]),
                                  "code": setup_code() if first_run and s and s["local"] else None,
                                  "live": is_live(), "name": CONF.get("name", "AudioHub")})
        if not s or not CONF.get("password"):
            return self.out(401, {"error": "Нужен вход"})
        m = re.fullmatch(r"/img/([0-9a-f]{16,128})", u.path)
        if m:
            q = urllib.parse.parse_qs(u.query).get("s", ["512"])[0]
            size = q if q in ("160", "512", "1024") else "512"
            return self.engine_img(m[1], size)
        if u.path == "/live" and not s.get("guest"):
            return self.live()
        if u.path == "/api/extra":
            LOOK.set()
            return self.out(200, EXTRA)
        if u.path == "/api/folder":
            path = in_music(urllib.parse.parse_qs(u.query, errors="surrogateescape").get("p", [""])[0])
            if not path or not os.path.isdir(path):
                return self.out(404, {"error": "Папка не найдена"})
            root = os.path.realpath(MUSIC)
            return self.out(200, {"tracks": folder_tracks(path), "dirs": [os.path.relpath(x, root) for x in play_dirs(path)], "info": dir_info(main_dir(sound_dirs(path), path))})
        if u.path == "/api/dr":
            q = urllib.parse.parse_qs(u.query, errors="surrogateescape")
            return self.out(200, dr_of(q.get("p", [""])[0].split("\n")[:100], "now" in q))
        if u.path in ("/stream", "/api/files"):
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query, errors="surrogateescape").items()}
            path = in_music(q.get("p", "").split("\n")[0] if u.path == "/api/files" else q.get("p", ""))
            if not path:
                return self.out(404, {"error": "Не найдено"})
            if u.path == "/api/files":
                root, got = os.path.realpath(MUSIC), []
                for at, dirs, files in itertools.chain.from_iterable(os.walk(x) for y in q["p"].split("\n") if (x := in_music(y))):
                    dirs.sort(key=order)
                    got += [os.path.relpath(os.path.join(at, f), root) for f in sorted(files, key=order) if f.lower().endswith(SOUND) and not hidden(f)]
                    if len(got) >= 2000:
                        break
                return self.out(200, got[:2000])
            if not os.path.isfile(path) or not path.lower().endswith(SOUND):
                return self.out(404, {"error": "Не найдено"})
            try:
                got = for_browser(path, "t" in q)
            except (OSError, subprocess.SubprocessError):
                return self.out(415, {"error": "Файл не читается"})
            return self.stream(*got)
        if u.path == "/cover":      # своя обложка всегда главнее, найденная движком в интернете (f) запасная
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            size, p = q["s"] if q.get("s") in ("160", "512", "1024") else "512", ""
            try:
                p = q.get("p", "")
                p = album_path(q["a"]) if "a" in q else p
                f, home = picked(p), in_music(p.split("::track")[0])
                data = thumb(f, int(size)) if f else cover(p, int(size))
                if not data and home and os.path.isdir(home):
                    data = next((c for x in discs(home)[1:] if (c := cover(os.path.relpath(x, os.path.realpath(MUSIC)), int(size)))), None)
                if not data and (f := found_path(p)):
                    data = thumb(f, int(size))
            except (OSError, ValueError, KeyError, StopIteration, MAError, subprocess.SubprocessError):
                data = None
            if data:
                return self.out(200, data, "image/jpeg", Cache_Control="private, max-age=86400")
            if "f" not in q:
                try:
                    want_cover(p)
                except OSError:
                    pass
            return self.engine_img(q["f"], size) if re.fullmatch(r"[0-9a-f]{16,128}", q.get("f", "")) else self.out(404, {"error": "Нет обложки"})
        if u.path == "/coverpick":
            src = PICKS.get(urllib.parse.parse_qs(u.query).get("id", [""])[0])
            try:
                if src and from_shops(src):
                    small = re.sub(r"/1000x1000(bb|-0)", r"/300x300\1", src)
                    data = web(small)
                    ct = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg" if data.startswith(b"\xff\xd8") else ""
                else:
                    data, ct = thumb(src, 512) if src else None, "image/jpeg"
            except (OSError, subprocess.SubprocessError):
                data = None
            return self.out(200, data, ct, Cache_Control="private, max-age=3600") if data and ct else self.out(404, {"error": "Нет картинки"})
        if u.path == "/api/state" and s.get("guest"):
            try:
                up = bool(own_player()) or True
            except (MAError, OSError):
                up = False
            return self.out(200, {"guest": True, "covers": CONF.get("covers", 0), "scan": scanning(), "engine": up, "live": False, "local": False, "player": None, "volume_mode": "player",
                                  "name": CONF.get("name", "AudioHub")})
        if s.get("guest") and not u.path.startswith(("/img/", "/cover", "/stream", "/api/files", "/api/extra", "/api/folder", "/api/dr")):
            return self.out(404, {"error": "Не найдено"})
        if u.path == "/api/state":
            return self.out(200, self.state(s))
        if u.path == "/api/job":
            return self.out(200, {**JOB.state(), "recordings": recordings(),
                                  "cd": os.path.exists(CD), "inputs": sorted((c for c in cards() if c["input"]), key=lambda c: not c["usb"])})
        self.out(404, {"error": "Не найдено"})

    do_HEAD = do_GET

    def live(self):
        """Звук любого сервиса в браузер: соединяет страницу с движком. Вход в движок делаем сами, пароль наружу не уходит."""
        self.close_connection = True
        org = self.headers.get("Origin")
        if self.headers.get("Upgrade", "").lower() != "websocket" or org and urllib.parse.urlsplit(org).netloc != self.headers.get("Host"):
            return self.out(403, {"error": "Чужой источник"})
        try:
            up = socket.create_connection(MA, timeout=10)
        except OSError:
            return self.out(502, {"error": "Движок ещё запускается"})
        with up:
            try:
                up.sendall((f"GET /sendspin HTTP/1.1\r\nHost: localhost:{MA[1]}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                            f"Sec-WebSocket-Key: {re.sub(r'[^A-Za-z0-9+/=]', '', self.headers.get('Sec-WebSocket-Key', ''))}\r\n\r\n").encode())
                f = up.makefile("rb")
                head = b""
                while not head.endswith(b"\r\n\r\n") and len(head) < 16384 and (line := f.readline(4096)):
                    head += line
                msg = json.dumps({"type": "auth", "token": CONF.get("ma_token")}).encode()
                mask = secrets.token_bytes(4)
                up.sendall(b"\x81" + (bytes([128 | len(msg)]) if len(msg) < 126 else b"\xfe" + len(msg).to_bytes(2, "big")) + mask
                           + bytes(c ^ mask[i % 4] for i, c in enumerate(msg)))
                op, n = f.read(2)
                n = int.from_bytes(f.read(2), "big") if n == 126 else n
                if not head.startswith(b"HTTP/1.1 101") or op != 0x81 or b"auth_ok" not in f.read(n):
                    raise OSError("движок не принял")
            except (OSError, ValueError):
                return self.out(502, {"error": "Движок не ответил"})
            up.settimeout(None)
            self.connection.settimeout(None)
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.wfile.write(head)

            def pump():
                try:
                    while d := self.rfile.read1(65536):
                        up.sendall(d)
                except (OSError, ValueError):
                    pass
                try:
                    up.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            threading.Thread(target=pump, daemon=True).start()
            try:
                while d := f.read1(65536):
                    self.wfile.write(d)
            except (OSError, ValueError):
                pass
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def stream(self, path, ctype):
        """Отдаёт файл целиком или частями, как просит браузер при перемотке."""
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            a, b, part = 0, size - 1, re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
            if part and (part[1] or part[2]):
                a = int(part[1]) if part[1] else max(0, size - int(part[2]))
                b = min(int(part[2]), size - 1) if part[1] and part[2] else size - 1
                if a > b:
                    return self.out(416, b"", Content_Range=f"bytes */{size}")
            self.send_response(206 if part else 200)
            for k, v in {"Content-Type": ctype, "Content-Length": b - a + 1, "Accept-Ranges": "bytes", "X-Content-Type-Options": "nosniff",
                         "Cache-Control": "private, max-age=3600", **({"Content-Range": f"bytes {a}-{b}/{size}"} if part else {})}.items():
                self.send_header(k, str(v))
            self.end_headers()
            if self.command == "HEAD":
                return
            f.seek(a)
            left = b - a + 1
            try:
                while left > 0 and (data := f.read(min(left, 1 << 18))):
                    self.wfile.write(data)
                    left -= len(data)
            except OSError:      # слушатель перемотал или закрыл страницу
                pass
            if left:
                self.close_connection = True

    def engine_img(self, image, size):
        try:
            st, data, ct = ma_http("GET", f"/imageproxy/{image}?size={size}", token=CONF.get("ma_token"))
        except OSError:
            st = 502
        if st != 200 or not ct.startswith("image/"):
            return self.out(404, {"error": "Нет обложки"})
        return self.out(200, data, ct, Cache_Control="private, max-age=604800",
                        Content_Security_Policy="sandbox; default-src 'none'")

    def file(self, name, ctype, **h):
        with open(os.path.join(WEB, name), "rb") as f:
            self.out(200, f.read(), ctype, Cache_Control="no-cache", **h)

    def state(self, s):
        up = True
        try:
            p = own_player()
        except (MAError, OSError):
            p, up = None, False
        sys_ = ctl("status")
        bt = bt_outputs(sys_)
        return {"player": p and p["player_id"], "engine": up, "hw": hw_params(), "live": is_live(), "covers": CONF.get("covers", 0), "scan": scanning(),
                "local": s["local"], "volume_mode": CONF.get("volume_mode", "player"),
                "outputs": [{**c, "caps": dac_caps(c["card"])} for c in cards() if not c["input"]] + bt, "new_dac": new_dac(bt), "output": first(ETC + "/output"),
                "ma_password": CONF.get("ma_password"), "ma_port": MA[1], "vf_port": VF_PORT, "screen_port": SCREEN_PORT, "name": CONF.get("name", "AudioHub"),
                "sys": sys_, "disks": usb_disks(), "job": {"kind": JOB.kind, "busy": JOB.busy()}, "version": first("/opt/audiohub/VERSION", "dev")}

    def do_POST(self):
        if self.headers.get("X-AudioHub") != "1":        # простая форма с чужого сайта такой заголовок не пошлёт
            self.close_connection = True
            return self.out(403, {"error": "Запрещено"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 0 <= n <= 200_000:
                raise ValueError
            b = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(b, dict):
                raise ValueError
        except ValueError:
            self.close_connection = True
            return self.out(400, {"error": "Неверный запрос"})
        try:
            self.route(b)
        except MAError as e:
            self.out(502, {"error": str(e)})
        except (KeyError, TypeError, ValueError) as e:
            self.out(400, {"error": f"Неверный запрос: {e}"})
        except OSError as e:
            self.out(502, {"error": f"Сбой: {e}"})

    def limited(self):
        now = time.time()
        return sum(1 for t in FAILS if now - t < 300) >= 8

    def route(self, b):
        p, s = self.path, self.session()
        if self.guests_only or s and s.get("guest"):
            if not s:
                return self.out(401, {"error": "Откройте ссылку, которую вам прислали"})
            if p == "/api/ma":
                try:
                    return self.out(200, {"result": guest_ma(str(b["command"]), dict(b.get("args") or {}))})
                except PermissionError:
                    pass
            return self.out(403, {"error": "Недоступно в гостевом режиме"})
        if p == "/api/setup":
            if CONF.get("password"):
                return self.out(409, {"error": "Уже настроено"})
            if self.limited():
                return self.out(429, {"error": "Слишком много попыток, подождите 5 минут"})
            if not hmac.compare_digest(str(b.get("code", "")).encode(), setup_code().encode()):
                FAILS.append(time.time())
                return self.out(403, {"error": "Неверный код с экрана устройства"})
            pw = str(b["password"])
            if not 8 <= len(pw) <= 128 or "\n" in pw:
                return self.out(400, {"error": "Пароль: от 8 до 128 символов"})
            mode = "fixed" if b.get("volume_mode") == "fixed" else "player"
            name = re.sub(r"[^\w -]", "", str(b.get("name", "")), flags=re.U).strip()[:30] or "AudioHub"
            save(password=pw_hash(pw), volume_mode=mode, name=name, setup_code=None)
            outs = [c for c in cards() if not c["input"]]
            best = best_output(outs) or next(
                (c for c in outs if "HDMI" not in c["name"].upper()), None)
            r = ctl("setup", password=pw, output=str(b.get("output") or (best or {}).get("id", "")), volume=mode, name=name)
            threading.Thread(target=self.later_audio, daemon=True).start()
            return self.out(200, {"ok": True, "warning": r.get("error")},
                            Set_Cookie=self.cookie(new_session(bool(s and s["local"]))))
        if p == "/api/login":
            if self.limited():
                return self.out(429, {"error": "Слишком много попыток, подождите 5 минут"})
            if not pw_ok(str(b.get("password", ""))):
                FAILS.append(time.time())
                return self.out(403, {"error": "Неверный пароль"})
            return self.out(200, {"ok": True}, Set_Cookie=self.cookie(new_session()))
        if p == "/api/cards" and s and s["local"]:
            return self.out(200, [c for c in cards() if not c["input"]])
        if not s or not CONF.get("password"):
            return self.out(401, {"error": "Нужен вход"})
        if p == "/api/logout":
            with LOCK:
                SESSIONS.clear()
            return self.out(200, {"ok": True}, Set_Cookie="audiohub=; Path=/; Max-Age=0")
        if p == "/api/ma":
            c = str(b["command"])
            if not MA_OK.match(c):
                return self.out(403, {"error": "Команда не разрешена"})
            return self.out(200, {"result": ma(c, **(b.get("args") or {}))})
        if p == "/api/audio":
            mode = "fixed" if b.get("volume_mode") == "fixed" and not str(b["output"]).startswith("bt:") else "player"
            r = ctl("output", output=str(b["output"]), volume=mode, name=CONF.get("name", "AudioHub"))
            if r.get("ok"):
                save(volume_mode=mode)
                threading.Thread(target=self.later_audio, daemon=True).start()
            return self.out(200 if r.get("ok") else 502, r)
        if p == "/api/sys":
            if b["action"] == "install_start" and not s["local"]:       # установка стирает диск, поэтому запускаем её только с самого экрана
                return self.out(400, {"error": "Установка запускается на экране самого устройства"})
            r = ctl(str(b["action"]), **{k: v for k, v in b.items() if k in ("service", "on", "ssid", "password", "share", "user", "kind", "mac")})
            return self.out(200 if r.get("ok") else 502, r)
        if p in ("/api/covers", "/api/cover"):
            rel = album_path(str(b["a"])) if b.get("a") else str(b["p"])
            if p == "/api/covers":
                return self.out(200, cover_choices(rel, str(b.get("q") or "")))
            f = found_name(cover_home(rel)) + ".pick"
            if b.get("id"):
                src = PICKS[str(b["id"])]
                data = web(src) if from_shops(src) else thumb(src, 1024)
                if not data or not data.startswith((b"\xff\xd8", b"\x89PNG")):
                    return self.out(502, {"error": "Картинка не загрузилась, выберите другую"})
                os.makedirs(FOUND, exist_ok=True)
                with open(f + ".tmp", "wb") as o:
                    o.write(data)
                os.replace(f + ".tmp", f)
            elif os.path.exists(f):
                os.unlink(f)
            save(covers=int(CONF.get("covers", 0)) + 1)
            return self.out(200, {"ok": True})
        if p in ("/api/hide", "/api/unhide"):
            path = in_music(album_path(str(b["a"])) if b.get("a") else str(b["p"]))
            if not path:
                return self.out(404, {"error": "Папка не найдена"})
            root = os.path.realpath(MUSIC)
            top = top_dir(os.path.relpath(path if os.path.isdir(path) else os.path.dirname(path), root))
            hide, apart = set(CONF.get("hide", [])) - {top}, set(CONF.get("apart", []))
            if p == "/api/hide":
                hide.add(top)
                apart.discard(top)
            else:
                apart.add(top)
            save(hide=sorted(hide), apart=sorted(apart))
            find_extra()
            return self.out(200, {"ok": True})
        if p == "/api/rescan":
            INFO.clear()
            for f in glob.glob(os.path.join(FOUND, "*.no2")):
                os.unlink(f)
            ma("music/sync", providers=[x["instance_id"] for x in ma("config/providers") if x.get("domain") == "filesystem_local"])
            SCAN["at"] = 0
            LOOK.set()
            WAKE.set()
            return self.out(200, {"ok": True})
        if p == "/api/guests":
            gs = list(CONF.get("guests") or [])
            if b.get("do") == "add":
                name = re.sub(r"[^\w .-]", "", str(b.get("name", "")), flags=re.U).strip()[:30]
                if not name or len(gs) >= 20:
                    return self.out(400, {"error": "Напишите имя гостя" if not name else "Слишком много гостей"})
                gs.append({"id": secrets.token_hex(6), "name": name, "token": secrets.token_urlsafe(32), "at": int(time.time())})
                save(guests=gs)
            elif b.get("do") == "del":
                gs = [g for g in gs if g["id"] != b.get("id")]
                save(guests=gs)
            return self.out(200, {"guests": gs})
        if p == "/api/usb/copy":
            usb_copy(str(b["name"]))
            return self.out(200, {"ok": True})
        if p == "/api/rip":
            rip(str(b.get("action", "rip")), str(b.get("release", "")).strip())
            return self.out(200, {"ok": True})
        if p == "/api/record":
            record(str(b["input"]), int(b["rate"]), str(b.get("name", "")))
            return self.out(200, {"ok": True})
        if p == "/api/job/stop":
            JOB.stop()
            return self.out(200, {"ok": True})
        if p == "/api/google/done":      # отвечает окно входа на самом устройстве
            if not s["local"]:
                return self.out(403, {"error": "Запрещено"})
            if GOOGLE["status"] == "wait":
                GOOGLE.clear()
                GOOGLE.update({"status": "ok", "cookie": str(b["cookie"])} if b.get("cookie") else
                              {"status": "error", "error": str(b.get("error", ""))[:200]})
            return self.out(200, {"ok": True})
        if p == "/api/google":
            if b.get("do") in ("start", "stop"):
                screen("google " + b["do"])
                GOOGLE.clear()
                GOOGLE["status"] = "wait" if b["do"] == "start" else "idle"
            return self.out(200, {k: v for k, v in GOOGLE.items() if k != "cookie"})
        if p == "/api/google/connect":
            cookie = GOOGLE.pop("cookie", None)
            GOOGLE["status"] = "idle"
            if not cookie:
                return self.out(400, {"error": "Сначала войдите через Google"})
            return self.out(200, {"result": ma("config/flows/submit", flow_id=str(b["flow_id"]),
                                               values={"username": "YouTube Music", "cookie": cookie, "po_token_server_url": "http://127.0.0.1:4416"})})
        if p == "/api/picture":
            if b.get("mode") not in ("fix", "30", "60"):
                raise ValueError("mode")
            screen("picture " + b["mode"])
            return self.out(200, {"ok": True})
        if p == "/api/launch":
            if b["app"] not in ("audacity", "roon"):
                raise ValueError("app")
            screen("open " + b["app"])
            return self.out(200, {"ok": True})
        self.out(404, {"error": "Не найдено"})

    @staticmethod
    def later_audio():
        for _ in range(20):
            time.sleep(3)
            try:
                if apply_audio():
                    return
            except (MAError, OSError):
                pass


class VFProxy(H):
    """VinylFlow не умеет авторизацию, поэтому наружу он виден только через этот прокси."""
    upstream, title = VF, "VinylFlow"

    def relay(self):
        if not (s := self.session()) or s.get("guest") or not CONF.get("password"):
            self.close_connection = True
            return self.out(401, "Сначала войдите в AudioHub".encode(), "text/plain; charset=utf-8")
        org = self.headers.get("Origin")
        if org and urllib.parse.urlsplit(org).netloc != self.headers.get("Host"):
            self.close_connection = True
            return self.out(403, {"error": "Чужой источник"})
        self.close_connection = True
        try:
            up = socket.create_connection(self.upstream, timeout=10)
        except OSError:
            return self.out(502, f"{self.title} ещё запускается".encode(), "text/plain; charset=utf-8")
        ws = self.headers.get("Upgrade", "").lower() == "websocket"
        head = [f"{self.command} {self.path} HTTP/1.1", f"Host: localhost:{self.upstream[1]}"]
        for k, v in self.headers.items():
            if k.lower() not in ("host", "origin", "cookie", "connection", "referer"):
                head.append(f"{k}: {v}")
        if org:
            head.append(f"Origin: http://localhost:{self.upstream[1]}")
        head.append("Connection: " + ("Upgrade" if ws else "close"))
        up.settimeout(None if ws else 900)
        self.connection.settimeout(None if ws else 900)
        up.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))

        def pump():
            try:
                if ws:
                    while d := self.rfile.read1(65536):
                        up.sendall(d)
                else:
                    left = int(self.headers.get("Content-Length") or 0)
                    while left > 0 and (d := self.rfile.read(min(65536, left))):
                        up.sendall(d)
                        left -= len(d)
            except (OSError, ValueError):
                pass
            if ws:
                try:
                    up.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
        threading.Thread(target=pump, daemon=True).start()
        try:
            while d := up.recv(65536):
                self.wfile.write(d)
        except OSError:
            pass
        finally:
            up.close()

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = relay


class ScreenProxy(VFProxy):
    """Экран устройства (noVNC): тоже только после входа."""
    upstream, title = SCREEN, "Экран"


class GuestH(H):
    """Вход из интернета (Tailscale Funnel) ведёт только сюда: пароль и настройки здесь не принимаются вообще."""
    guests_only = True


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
    address_family = socket.AF_INET6 if os.path.exists("/proc/net/if_inet6") else socket.AF_INET

    def server_bind(self):
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()

    def handle_error(self, *a):
        pass


def main():
    os.umask(0o027)
    os.makedirs(STATE, exist_ok=True)
    if not E("AUDIOHUB_FAKE_LIVE"):
        if not first(os.path.join(RUN, "kiosk.key")):      # ключ живёт до перезагрузки, иначе экран после обновления просит пароль
            with open(os.path.join(RUN, "kiosk.key"), "w") as f:
                f.write(secrets.token_urlsafe(32))
    code = setup_code()
    if code:
        try:
            with open(os.path.join(RUN, "setup-code"), "w") as f:
                f.write(code)
        except OSError:
            pass
    threading.Thread(target=provision, daemon=True).start()
    threading.Thread(target=usb_watch, daemon=True).start()
    threading.Thread(target=music_watch, daemon=True).start()
    threading.Thread(target=cover_watch, daemon=True).start()
    threading.Thread(target=extra_watch, daemon=True).start()
    threading.Thread(target=dr_watch, daemon=True).start()
    threading.Thread(target=year_watch, daemon=True).start()
    threading.Thread(target=same_watch, daemon=True).start()
    threading.Thread(target=dac_watch, daemon=True).start()
    threading.Thread(target=Server(("", VF_PORT), VFProxy).serve_forever, daemon=True).start()
    threading.Thread(target=Server(("", SCREEN_PORT), ScreenProxy).serve_forever, daemon=True).start()
    threading.Thread(target=Server(("::ffff:127.0.0.1" if Server.address_family == socket.AF_INET6 else "127.0.0.1", GUEST_PORT), GuestH).serve_forever, daemon=True).start()
    Server(("", PORT), H).serve_forever()


if __name__ == "__main__":
    main()
