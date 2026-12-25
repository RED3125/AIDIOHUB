#!/usr/bin/env python3
"""Загружает образ в QEMU, проходит первую настройку и печатает снимки экрана и состояние служб в журнал."""
import base64, http.client, json, os, re, socket, subprocess, sys, time

ISO = sys.argv[1]
W = "/tmp/t"; os.makedirs(W, exist_ok=True)


def sh(*a, **k):
    return subprocess.run(a, capture_output=True, text=True, **k)


class VM:
    def __init__(self, name, *args):
        self.name, self.n = name, 0
        self.log = open(f"{W}/{name}.qemu", "w")
        self.p = subprocess.Popen(["qemu-system-x86_64", "-enable-kvm", "-cpu", "host", "-smp", "4", "-m", "8192", "-machine", "q35",
            "-device", "virtio-vga" + (",xres=3840,yres=2160" if name == "diag" else ""), "-display", "none", "-audiodev", "none,id=a", "-device", "ich9-intel-hda", "-device", "hda-output,audiodev=a",
            "-device", "qemu-xhci", "-device", "usb-audio,audiodev=a", "-qmp", f"unix:{W}/{name}.qmp,server,nowait",
            "-serial", f"unix:{W}/{name}.ser,server,nowait",
            "-nic", "user,model=e1000e,hostfwd=tcp:127.0.0.1:8080-:80,hostfwd=tcp:127.0.0.1:8095-:8095,hostfwd=tcp:127.0.0.1:8090-:8090,hostfwd=tcp:127.0.0.1:8091-:8091", *args],
            stdout=self.log, stderr=self.log)
        time.sleep(3)
        if self.p.poll() is not None:
            sys.exit(open(f"{W}/{name}.qemu").read())
        self.q = socket.socket(socket.AF_UNIX); self.q.connect(f"{W}/{name}.qmp"); self.f = self.q.makefile("rw")
        self.f.readline(); self.cmd("qmp_capabilities")

    def cmd(self, c, **a):
        self.f.write(json.dumps({"execute": c, "arguments": a}) + "\n"); self.f.flush()
        while True:
            r = json.loads(self.f.readline())
            if "return" in r or "error" in r:
                return r

    def key(self, *k):
        self.cmd("send-key", keys=[{"type": "qcode", "data": x} for x in k])

    def shot(self, what):
        self.n += 1
        ppm = f"{W}/{self.name}{self.n}.ppm"
        self.cmd("screendump", filename=ppm); time.sleep(1)
        jpg = ppm[:-3] + "jpg"
        sh("convert", ppm, "-resize", "960x", "-quality", "60", jpg)
        print(f"@@SHOT {self.name}{self.n} {what}")
        d = base64.b64encode(open(jpg, "rb").read()).decode()
        for i in range(0, len(d), 4000):
            print("@@B " + d[i:i + 4000])
        print("@@END", flush=True)

    def stop(self):
        self.p.kill(); self.p.wait()


def http_(m, p, b=None, cookie=None):
    c = http.client.HTTPConnection("127.0.0.1", 8080, timeout=20)
    h = {"X-AudioHub": "1", "Content-Type": "application/json"}
    if cookie: h["Cookie"] = cookie
    try:
        c.request(m, p, json.dumps(b) if b is not None else None, h); r = c.getresponse()
        return r.status, r.read().decode(errors="replace"), r.getheader("Set-Cookie", "")
    except OSError as e:
        return 0, str(e), ""


class Serial:
    def __init__(self, vm):
        self.s = socket.socket(socket.AF_UNIX); self.s.connect(f"{W}/{vm.name}.ser"); self.s.settimeout(1); self.all = b""

    def read(self, t):
        end = time.time() + t; out = b""
        while time.time() < end:
            try:
                d = self.s.recv(65536)
                if not d: break
                out += d
            except socket.timeout:
                pass
        self.all += out
        return out.decode(errors="replace")

    def run(self, c, t=40):
        self.s.sendall(f"{c}; echo __D''ONE__\n".encode()); end = time.time() + t; out = ""
        while time.time() < end and "__DONE__" not in out:
            out += self.read(1)
        return re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]|\r", "", out).replace("__DONE__", "").strip()


print("== 1. Обычная загрузка с флешки, UEFI", flush=True)
code = next(p for p in ("/usr/share/OVMF/OVMF_CODE_4M.fd", "/usr/share/OVMF/OVMF_CODE.fd") if os.path.exists(p))
vars_ = code.replace("CODE", "VARS"); sh("cp", vars_, W + "/vars.fd")
v = VM("uefi", "-drive", f"if=pflash,format=raw,readonly=on,file={code}", "-drive", f"if=pflash,format=raw,file={W}/vars.fd",
       "-drive", f"if=none,id=u,format=raw,readonly=on,file={ISO}", "-device", "usb-storage,drive=u,bootindex=1")
time.sleep(15); v.shot("меню загрузки"); time.sleep(25); v.shot("40 секунд без нажатий")
if http_("GET", "/api/hello")[0] == 0:
    v.key("ret")
t0 = time.time()
while time.time() - t0 < 180 and http_("GET", "/api/hello")[0] != 200:
    time.sleep(3)
print("интерфейс ответил через", round(time.time() - t0), "с:", http_("GET", "/api/hello")[:2])
time.sleep(30); v.shot("экран устройства"); v.stop()

print("== 2. Старый BIOS", flush=True)
v = VM("bios", "-drive", f"if=none,id=u,format=raw,readonly=on,file={ISO}", "-device", "usb-storage,drive=u,bootindex=1")
time.sleep(12); v.shot("меню BIOS"); v.stop()

print("== 3. Диагностика", flush=True)
os.makedirs(W + "/m", exist_ok=True); sh("sudo", "mount", "-o", "loop,ro", ISO, W + "/m")
print(sh("find", W + "/m", "-maxdepth", "2").stdout)
print(sh("sh", "-c", f"cat {W}/m/boot/grub/grub.cfg {W}/m/boot/grub/config.cfg {W}/m/isolinux/*.cfg 2>/dev/null | head -120").stdout)
k = sorted(x for x in os.listdir(W + "/m/live") if x.startswith("vmlinuz"))[0]; i = k.replace("vmlinuz", "initrd.img")
if not os.path.exists(f"{W}/m/live/{i}"): i = sorted(x for x in os.listdir(W + "/m/live") if x.startswith("initrd"))[0]
cfg = sh("sh", "-c", f"grep -rhoE 'boot=live.*' {W}/m/boot/grub {W}/m/isolinux | head -1").stdout.strip().split(" findiso=")[0]
print("параметры:", cfg)
sh("qemu-img", "create", "-f", "qcow2", W + "/disk.qcow2", "40G")
v = VM("diag", "-kernel", f"{W}/m/live/{k}", "-initrd", f"{W}/m/live/{i}", "-append", cfg + " systemd.debug_shell=ttyS0",
       "-drive", f"if=none,id=u,format=raw,readonly=on,file={ISO}", "-device", "usb-storage,drive=u",
       "-drive", f"if=virtio,format=qcow2,file={W}/disk.qcow2")
s = Serial(v); t0 = time.time()
while time.time() - t0 < 240 and http_("GET", "/api/hello")[0] != 200:
    s.read(3)
print("интерфейс:", http_("GET", "/api/hello")[:2], round(time.time() - t0), "с")
time.sleep(60); s.run("stty cols 200; PAGER=cat; export PAGER SYSTEMD_COLORS=0", 10)
for c in ("systemctl --failed --no-legend --plain", "systemctl is-active audiohub-web audiohub-ctl.socket audiohub-engine audiohub-vinylflow audiohub-output audiohub-kiosk nftables avahi-daemon NetworkManager",
          "cat /run/audiohub/setup-code; echo; ls -la /run/audiohub; free -m; df -h /; uname -r",
          "cat /proc/asound/cards; cat /proc/asound/card*/stream0 | head -30", "journalctl -b -u audiohub-kiosk -n 30 --no-pager",
          "journalctl -b -u audiohub-web -n 20 --no-pager", "journalctl -b -u audiohub-engine -n 40 --no-pager",
          "journalctl -b -u audiohub-vinylflow -n 15 --no-pager", "journalctl -b -p 3 -n 40 --no-pager"):
    print(f"--- {c}\n{s.run(c)}", flush=True)
v.shot("перед настройкой")
print("ЦАП на ходу:", v.cmd("device_add", driver="usb-audio", id="ua2", audiodev="a")); time.sleep(15); v.shot("подключили второй USB-ЦАП")
print(s.run("cat /proc/asound/cards; for c in /sys/class/drm/card*-*; do echo $c $(cat $c/status $c/enabled $c/dpms); done; DISPLAY=:0 runuser -u kiosk -- xset q | tail -6; journalctl -b -u audiohub-kiosk -n 15 --no-pager; journalctl -b -k -n 12 --no-pager"))
print(s.run("DISPLAY=:0 runuser -u kiosk -- sh -c 'o=$(xrandr | sed -n \"s/ connected.*//p\" | head -1); xrandr --output $o --off'; sleep 1; cat /sys/class/drm/card*-*/enabled; sleep 14; cat /sys/class/drm/card*-*/enabled; systemctl suspend; echo сон: $?; echo picture fix > /run/audiohub/screen.fifo; sleep 6; cat /sys/class/drm/card*-*/enabled; DISPLAY=:0 runuser -u kiosk -- xrandr | head -3; journalctl -b -u audiohub-kiosk --no-pager | grep -i заново")); v.shot("после пропажи картинки и попытки сна")
pin = re.search(r"\b\d{6}\b", s.run("cat /run/audiohub/setup-code; echo"))
st, body, ck = http_("POST", "/api/setup", {"code": pin[0] if pin else "", "password": "test-password-1", "volume_mode": "player", "name": "AudioHub"})
print("настройка:", st, body); ck = ck.split(";")[0]
time.sleep(60)
print("состояние:", re.sub(r'"ma_password": "[^"]*"', '"ma_password": "*"', http_("GET", "/api/state", cookie=ck)[1]))
print("файл:", s.run("ffmpeg -v error -f lavfi -i sine=f=440:r=48000:d=60 -ac 2 -metadata title=Tone -metadata artist=Test -metadata album=Test /srv/music/tone.flac; chmod 644 /srv/music/tone.flac; ls -l /srv/music", 30))
ma = lambda c, **a: http_("POST", "/api/ma", {"command": c, "args": a}, ck)[1]
ma("music/sync"); time.sleep(25)
tr = ma("music/tracks/library_items", limit=3); print("библиотека:", tr[:300])
try:
    uri = json.loads(tr)["result"][0]["uri"]; pl = json.loads(http_("GET", "/api/state", cookie=ck)[1])["player"]
    print("пуск:", ma("player_queues/play_media", queue_id=pl, media=uri)); time.sleep(8)
    print("ЦАП:", s.run("cat /proc/asound/card*/pcm*p/sub*/hw_params | grep -v closed"))
except (KeyError, IndexError, ValueError, TypeError) as e:
    print("воспроизведение не проверено:", repr(e))
for c in ("cat /etc/audiohub/audio.env", "systemctl is-active audiohub-output raspotify shairport-sync smbd", "journalctl -b -u audiohub-output -u raspotify -u shairport-sync -u smbd -n 40 --no-pager",
          "journalctl -b -u 'audiohub-ctl@*' -n 20 --no-pager", "command -v whipper audacity calamares tailscale rsync xmessage wmctrl; python3 /usr/bin/whipper --version; runuser -u audiohub -- whipper drive list",
          "ls /opt /opt/roon-on-wine; nft list ruleset | head -30; systemctl --failed --no-legend --plain"):
    print(f"--- {c}\n{s.run(c)}", flush=True)
print("экран 4K:", s.run("DISPLAY=:0 runuser -u kiosk -- sh -c 'xrandr | head -4; audiohub-scale'; systemctl is-active audiohub-screen audiohub-novnc; journalctl -b -u audiohub-screen -u audiohub-novnc -n 12 --no-pager"))
print("YouTube Music:", s.run("systemctl is-active audiohub-ytm; curl -s -m 5 127.0.0.1:4416/ping"))
print("наушники:", s.run("systemctl is-active bluealsa; systemctl show -P ExecStart bluealsa | cut -c1-200; journalctl -b -u bluealsa -n 5 --no-pager"))
print("круглосуточно:", s.run("systemctl show -P RuntimeWatchdogUSec; cat /proc/sys/kernel/panic; systemctl is-active audiohub-watch.timer; systemctl show -P StartLimitIntervalUSec audiohub-engine; audiohub-watch; echo $?; grep -c tta $(find /opt/engines/music -path '*filesystem_local/constants.py' | head -1); audiohub-usb list"))
print("bluetooth:", s.run("systemctl is-active bluetooth; systemctl show -P UnitFileState bluetooth; /usr/local/sbin/audiohub-bt scan"))
print("размер по сети:", s.run("""python3 -c 'import socket,struct;s=socket.create_connection(("127.0.0.1",5900));s.recv(12);s.send(b"RFB 003.008\\n");s.recv(9);s.send(b"\\1");s.recv(4);s.send(b"\\1");print("WxH",struct.unpack(">HH",s.recv(4)))'"""))
for ck_ in (None, ck):
    c = http.client.HTTPConnection("127.0.0.1", 8091, timeout=10); c.request("GET", "/vnc.html", headers={"Cookie": ck_} if ck_ else {}); print("экран в браузере, вход" if ck_ else "без входа", c.getresponse().status)
key = s.run("cat /run/audiohub/kiosk.key; echo").split()
key = next((x for x in key if re.fullmatch(r"[\w-]{43}", x)), "")
lk = http_("GET", "/kiosk?k=" + key)[2].split(";")[0]
v.shot("после настройки")
print("audacity:", http_("POST", "/api/launch", {"app": "audacity"}, lk)); time.sleep(20); v.shot("audacity"); s.run("pkill audacity")
print("установщик:", http_("POST", "/api/launch", {"app": "installer"}, lk)); time.sleep(25); v.shot("установщик")
print(s.run("journalctl -b -u audiohub-installer -n 40 --no-pager; lsblk"))
v.stop()
