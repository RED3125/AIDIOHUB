dpkg --add-architecture i386; apt-get -qq update
DEBIAN_FRONTEND=noninteractive apt-get -qqy install wine wine64 wine32:i386 procps wget curl cabextract xvfb openbox chromium xdg-utils wmctrl xdotool imagemagick git x11-utils >/tmp/apt.log 2>&1 || { tail -20 /tmp/apt.log; exit 1; }
mkdir -p /opt/audiohub; cp -r /t/rootfs/opt/audiohub/web /opt/audiohub/; cp /t/rootfs/usr/local/bin/* /usr/local/bin/; chmod +x /usr/local/bin/*
cp /t/rootfs/usr/share/applications/* /usr/share/applications/; mkdir -p /etc/xdg; cp /t/rootfs/etc/xdg/mimeapps.list /etc/xdg/; mkdir -p /etc/chromium/policies/managed; cp /t/rootfs/etc/chromium/policies/managed/* /etc/chromium/policies/managed/
printf '#!/bin/sh\necho 1\n' > /usr/local/bin/audiohub-scale
git clone -q https://github.com/RoPieee/roon-on-wine /opt/roon-on-wine; git -C /opt/roon-on-wine checkout -q 6b1b502e912be2d843af1cea1890c23859b33b14
sed -i "s,http://download.roonlabs.com/,https://download.roonlabs.net/," /opt/roon-on-wine/install.sh
adduser --system --home /var/lib/kiosk --group --shell /bin/sh kiosk >/dev/null; mkdir -p /var/lib/kiosk; chown kiosk: /var/lib/kiosk
echo 'export CHROMIUM_FLAGS="$CHROMIUM_FLAGS --no-sandbox"' > /etc/chromium.d/ns
Xvfb :5 -screen 0 1920x1080x24 >/dev/null 2>&1 & sleep 2; export DISPLAY=:5; openbox >/dev/null 2>&1 &
k() { runuser -u kiosk -- env HOME=/var/lib/kiosk DISPLAY=:5 "$@"; }
shot() { import -window root -resize 960x /tmp/s.jpg; echo "@@SHOT $1"; base64 -w 3000 /tmp/s.jpg | sed 's/^/@@B /'; echo "@@END"; }
cd /var/lib/kiosk
k audiohub-roon-app >/tmp/app.log 2>&1 &
for i in $(seq 120); do sleep 10; q=$(wmctrl -lx)
 case "$q" in *"Roon Setup"*) xdotool search --name 'Roon Setup' windowactivate; xdotool key Return; sleep 45; xdotool key Return;; esac
 wmctrl -lx | grep -qi 'roon.exe.roon.exe\|roon\.exe' && [ -x start_my_roon_instance.sh ] && break; done
sleep 60; echo "время $SECONDS"; wmctrl -lx; tail -5 roon-install.log; shot один
P=/var/lib/kiosk/my_roon_instance
echo "== реестр"; grep -a -n -i -A6 'classes.*roon' $P/user.reg $P/system.reg | head -80
k env WINEPREFIX=$P WINEDEBUG=-all wine reg query 'HKCR\roon' /s
echo "== ярлыки"; ls -la .local/share/applications .config 2>&1; cat .local/share/applications/wine-protocol-* .local/share/applications/mimeinfo.cache 2>/dev/null
echo "== обработчик"; k xdg-mime query default x-scheme-handler/roon
L=$(find $P -path '*Roon/Logs*' -name '*log*.txt' | head -3); echo "$L"
cp "$(echo "$L" | head -1)" /tmp/before.txt
k chromium about:blank >/dev/null 2>&1 & sleep 12; shot браузер
k xdg-open 'roon://login?code=audiohubtest&state=a%26b' & for i in 1 2 3 4 5 6 7 8; do sleep 1; pgrep -u kiosk -af 'audiohubtest' | cut -c1-250; done
sleep 25; echo "== после"; pgrep -u kiosk -af -i 'roon\.exe|chromium' | cut -c1-160 | head; wmctrl -lx; shot после
for f in $L; do echo "--- $f"; grep -a -i 'login\|audiohubtest\|url\|protocol\|uri' "$f" | tail -20 | cut -c1-300; tail -15 "$f" | cut -c1-250; done
