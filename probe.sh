sudo apt-get -qq update; sudo apt-get -qqy install ffmpeg >/dev/null 2>&1
mkdir -p /tmp/{m,s,r,e,v}
t() { mkdir -p "/tmp/m/$1"; ffmpeg -nostdin -v error -f lavfi -i "sine=d=3" -metadata artist="$2" -metadata album="$3" -metadata title=t "/tmp/m/$1/01.flac"; }
t "a1" "Pink Floyd" "Dark Side of the Moon"; t "a2" "Pink Floyd" "The Dark Side Of The Moon"; t "a3" "Pink Floyd" "Dark Side of the Moon (EMI CDP 7 46001 2)"; t "a4" "Pink Floyd" "Wish You Were Here"; t "a5" "Pink Floyd" "The Wall (Disc 1)"; t "a6" "King Buffalo" "Doomsayer"; t "a7" "Nouvelle Vague" "Nouvelle Vague Plays Depeche Mode"
cat > /tmp/c.py <<'P'
import os,sys,time,hashlib
os.environ.update(AUDIOHUB_STATE="/tmp/s",AUDIOHUB_MUSIC="/tmp/m",AUDIOHUB_RUN="/tmp/r",AUDIOHUB_ETC="/tmp/e",AUDIOHUB_VINYL="/tmp/v")
sys.dont_write_bytecode=True;sys.path.insert(0,"rootfs/opt/audiohub");import server as m
o=m.search_cover
def f(a,b):
    u=o(a,b);print("  ищу",a,"|",b,"->",u);return u
m.search_cover=f;t=time.time();m.want_cover("a4/01.flac");m.find_covers();print(round(time.time()-t),"с")
for d in m.sound_dirs("/tmp/m"):
    r=os.path.relpath(d,"/tmp/m");p=m.found_path(r+"/01.flac");print("ИТОГ",r,bool(p),p and len(m.thumb(p,512)))

P
python3 /tmp/c.py
