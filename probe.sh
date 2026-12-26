mkdir -p /tmp/{m,s,r,e,v}
cat > /tmp/c.py <<'P'
import os,sys
os.environ.update(AUDIOHUB_STATE="/tmp/s",AUDIOHUB_MUSIC="/tmp/m",AUDIOHUB_RUN="/tmp/r",AUDIOHUB_ETC="/tmp/e",AUDIOHUB_VINYL="/tmp/v")
sys.dont_write_bytecode=True;sys.path.insert(0,"rootfs/opt/audiohub");import server as m
w=m.web
def web(u,l=8<<20):
    if "itunes" in u:return b'{"results":[]}'
    if "deezer" in u:return b'{"data":[]}'
    return w(u,l)
m.web=web;m.time.sleep=lambda s,o=m.time.sleep:o(min(s,1.2))
for a,b in [("Кино","Группа крови"),("Metallica","Ride the Lightning"),("The Cranberries","No Need to Argue"),("Megadeth","Countdown to Extinction (2004 Remaster)"),("Qwzx","Выдумка")]:
    u=m.search_cover(a,b);d=w(u) if u else b"";print("MB",a,"|",b,"->",bool(u),len(d),d[:3])
P
python3 /tmp/c.py
