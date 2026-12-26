sudo apt-get -qq update; sudo apt-get -qqy install ffmpeg >/dev/null 2>&1
mkdir -p /tmp/{m,s,r,e,v}
t() { mkdir -p "/tmp/m/$1"; ffmpeg -nostdin -v error -f lavfi -i "sine=d=3" -metadata artist="$2" -metadata album="$3" -metadata title=t "/tmp/m/$1/01.flac"; }
t "a1" "Pink Floyd" "The Dark Side of the Moon (2011 Remaster)"; t "a2" "Led Zeppelin" "Led Zeppelin IV"; t "a3" "Led Zeppelin" "Led Zeppelin II"
t "a4" "Кино" "Группа крови"; t "a5" "Nouvelle Vague" "Bande à part"; t "a6" "King Buffalo" "The Burden of Restlessness"; t "a7" "Nouvelle Vague" "Should I Stay or Should I Go?"
t "Massive Attack - Mezzanine (1998) [24-96]" "" ""; t "Portishead/Dummy" "" ""; t "Радиохед без тегов" "" ""; t "Depeche Mode - Violator/CD1" "" ""
t "a8" "Qwzx Нетакой" "Выдумка 55"; t "a9" "Van Halen" "1984"; t "a10" "Аквариум" "Радио Африка"; t "a11" "Земфира" "Вендетта"; t "a12" "Daft Punk" "Random Access Memories"
cat > /tmp/c.py <<'P'
import os,sys,time,hashlib
os.environ.update(AUDIOHUB_STATE="/tmp/s",AUDIOHUB_MUSIC="/tmp/m",AUDIOHUB_RUN="/tmp/r",AUDIOHUB_ETC="/tmp/e",AUDIOHUB_VINYL="/tmp/v")
sys.dont_write_bytecode=True;sys.path.insert(0,"rootfs/opt/audiohub");import server as m
o=m.search_cover
def f(a,b):
    u=o(a,b);print("  ищу",a,"|",b,"->",u);return u
m.search_cover=f;t=time.time();m.find_covers();print(round(time.time()-t),"с")
for d in m.sound_dirs("/tmp/m"):
    r=os.path.relpath(d,"/tmp/m");p=m.found_path(r+"/01.flac");print("ИТОГ",r,bool(p),p and len(m.thumb(p,512)))
print("верхняя папка",bool(m.found_path("Portishead")))
P
python3 /tmp/c.py
