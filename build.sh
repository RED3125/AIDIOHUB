#!/bin/bash
# Собирает загрузочный образ AudioHub. Нужен Linux x86_64 с Docker, 30 ГБ места и интернет.
set -euo pipefail
cd "$(dirname "$0")"
MUSIC_IMAGE=${MUSIC_IMAGE:-ghcr.io/music-assistant/server:latest}
VINYLFLOW_REF=${VINYLFLOW_REF:-main}
YTM_REF=${YTM_REF:-26475e9d3665b972c4aeb83b4dbaafcf64b88438}
ROON_ON_WINE=6b1b502e912be2d843af1cea1890c23859b33b14
work=$PWD/work
docker run --rm -v "$PWD:/t" debian:trixie rm -rf /t/work
mkdir -p "$work/engines" out

export_image() {   # образ, имя
  local cid; cid=$(docker create "$1")
  docker export "$cid" -o "$work/engines/$2.tar"
  docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$cid" | sed '/^$/d' > "$work/engines/$2.env"
  docker rm "$cid" >/dev/null
}
echo "== 1/3 Музыкальный движок"
docker pull -q "$MUSIC_IMAGE"; export_image "$MUSIC_IMAGE" music
echo "== 2/3 VinylFlow"
docker build -q -t audiohub-vinylflow "https://github.com/olimic1000/vinylflow.git#$VINYLFLOW_REF"; export_image audiohub-vinylflow vinylflow
docker build -q -t audiohub-ytm --target server_node "https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git#$YTM_REF:server"; export_image audiohub-ytm ytm
echo "== 3/3 Образ Debian (20-60 минут)"
docker run --rm --privileged -e ROON_ON_WINE="$ROON_ON_WINE" -v "$PWD:/t" debian:trixie bash -euc '
  apt-get -q update; apt-get -qy install --no-install-recommends live-build ca-certificates curl git
  # Пакеты вне Debian: берём из их подписанных репозиториев и кладём в образ как обычные пакеты.
  k=/usr/share/keyrings
  curl -fsSL https://dtcooper.github.io/raspotify/key.asc -o $k/raspotify_key.asc
  curl -fsSL https://pkgs.tailscale.com/stable/debian/trixie.noarmor.gpg -o $k/tailscale-archive-keyring.gpg
  echo "deb [signed-by=$k/raspotify_key.asc] https://dtcooper.github.io/raspotify raspotify main" > /etc/apt/sources.list.d/raspotify.list
  echo "deb [signed-by=$k/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/debian trixie main" > /etc/apt/sources.list.d/tailscale.list
  apt-get -q update
  mkdir -p /build /debs; chmod 777 /debs; (cd /debs; apt-get download raspotify tailscale)
  cd /build
  lb config --distribution trixie --architecture amd64 --archive-areas "main contrib non-free-firmware" \
    --debian-installer none --binary-image iso-hybrid --apt-recommends true --firmware-chroot false --firmware-binary false \
    --iso-volume AUDIOHUB --iso-application AudioHub --image-name audiohub \
    --bootappend-live "boot=live quiet consoleblank=0 nocomponents=user-setup,sudo,policykit noautologin hostname=audiohub locales=ru_RU.UTF-8 keyboard-layouts=us,ru keyboard-options=grp:alt_shift_toggle"
  cp /t/live/packages.list config/package-lists/audiohub.list.chroot
  mkdir -p config/packages.chroot; cp /debs/*.deb config/packages.chroot/
  mkdir -p config/includes.chroot_after_packages/opt/engines config/hooks/normal
  cp -r --no-preserve=ownership /t/rootfs/. config/includes.chroot_after_packages/
  git clone -q https://github.com/RoPieee/roon-on-wine /tmp/row; git -C /tmp/row checkout -q "$ROON_ON_WINE"; rm -rf /tmp/row/.git
  sed -i "s,http://download.roonlabs.com/,https://download.roonlabs.net/," /tmp/row/install.sh
  cp -r /tmp/row config/includes.chroot_after_packages/opt/roon-on-wine
  # Загрузка через сайт GitHub теряет право на запуск, поэтому выставляем его здесь.
  chmod 755 config/includes.chroot_after_packages/usr/local/bin/* config/includes.chroot_after_packages/usr/local/sbin/* config/includes.chroot_after_packages/opt/roon-on-wine/install.sh
  cp /t/work/engines/* config/includes.chroot_after_packages/opt/engines/
  install -m 755 /t/live/hooks/0500-audiohub.hook.chroot config/hooks/normal/
  install -m 755 /t/live/hooks/0600-menu.hook.binary config/hooks/normal/
  lb build 2>&1 | tee /t/out/build.log
  ls -la *.iso
  cp *.iso /t/out/audiohub-amd64.iso
  cd /t/out; sha256sum audiohub-amd64.iso > audiohub-amd64.iso.sha256; rm -rf /t/work'
ls -lh out/
