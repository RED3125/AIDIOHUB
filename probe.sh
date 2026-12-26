(sudo apt-get update -qq; sudo apt-get install -y -qq ffmpeg) >/dev/null 2>&1; mkdir -p /tmp/m /tmp/s /tmp/r; which ffmpeg
cat > /tmp/p.py <<'P'
import os,sys,subprocess,json,time
os.environ.update(AUDIOHUB_STATE="/tmp/s",AUDIOHUB_MUSIC="/tmp/m",AUDIOHUB_RUN="/tmp/r");sys.path.insert(0,"rootfs/opt/audiohub");import server as m
W=m.web;log=[]
def web(u,*a):
    log.append(u);return W(u,*a)
m.web=web
def mk(folder,n,**t):
    d="/tmp/m/"+folder;os.makedirs(d,exist_ok=True)
    for k in range(n):subprocess.run(["ffmpeg","-v","error","-y","-f","lavfi","-i","sine=d=1",*[x for a,b in {**t,"track":k+1}.items() for x in("-metadata",f"{a}={b}")],f"{d}/{k+1:02}.flac"],check=True)
    return d
A=[("Gorillaz/2001 - G-Sides",10,dict(artist="Gorillaz",album="G-Sides",date="2002")),
("Gorillaz/Gorillaz (G-Sides)",10,dict(artist="Gorillaz",album="Gorillaz (G-Sides)")),
("Gorillaz/2001 - Gorillaz",15,dict(artist="Gorillaz",album="Gorillaz",date="2001")),
("Gorillaz/2007 - D-Sides",13,dict(artist="Gorillaz",album="D-Sides",date="2007")),
("Metallica/1997 - Reload",13,dict(artist="Metallica",album="Reload",date="1997")),
("Metallica/Reload LP Remastered",13,dict(artist="Metallica",album="Reload",date="1997")),
("The Cranberries/1994 - No Need to Argue",13,dict(artist="The Cranberries",album="No Need to Argue",date="1994")),
("Pink Floyd/1979 - The Wall/CD1",13,dict(artist="Pink Floyd",album="The Wall (CD1)",date="1979")),
("Pink Floyd/The Dark Side of the Moon [MFSL UDCD 517]",9,dict(artist="Pink Floyd",album="The Dark Side of the Moon")),
("Кино/1988 - Группа крови",11,dict(artist="Кино",album="Группа крови",date="1988"))]
root=os.path.realpath("/tmp/m")
for f,n,t in A:
    d=mk(f,n,**t);log.clear();s=time.time()
    try:
        u=m.search_cover(m.names(d)[:4],m.release_info(d));print("НАШЁЛ",f,"->",u,"| запросов",len(log),round(time.time()-s),"с",flush=True)
        if u and "/release" in u and "/release-group/" not in u:
            x=json.loads(W("https://musicbrainz.org/ws/2/release/%s?fmt=json&inc=labels+media"%u.split("/")[-2]));print("    ",x["title"],x.get("date"),x.get("country"),[(k["format"],k["track-count"]) for k in x["media"]],[l.get("catalog-number") for l in x["label-info"]],x.get("disambiguation"))
        elif u and "mzstatic" in u or u and "dzcdn" in u:
            print("     магазин")
    except Exception as e:print("СБОЙ",f,repr(e),flush=True)
P
python3 /tmp/p.py
