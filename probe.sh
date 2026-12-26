cat > /tmp/p.py <<'P'
import os,sys
os.makedirs("/tmp/m",exist_ok=True)
os.environ.update(AUDIOHUB_STATE="/tmp/s",AUDIOHUB_MUSIC="/tmp/m",AUDIOHUB_RUN="/tmp/r");sys.path.insert(0,"rootfs/opt/audiohub");import server as m
seen={}
for f in ("shop_covers","mb_covers"):
    def wrap(g):
        def h(*a):
            for x in g(*a): seen[x[3]]=x[:3]; yield x
        return h
    setattr(m,f,wrap(getattr(m,f)))
for a,b in [("Gorillaz","G-Sides"),("Gorillaz","Gorillaz (G-Sides)"),("Gorillaz","G Sides"),("Gorillaz","Gorillaz"),("Gorillaz","Demon Days"),("Metallica","Reload (LP Remastered)"),("The Cranberries","No Need to Argue"),("Pink Floyd","The Wall (Disc 1)"),("Кино","Группа крови")]:
    try: u=m.search_cover(a,b);print("НАШЁЛ",a,"|",b,"->",seen.get(u),u,flush=True)
    except Exception as e: print("СБОЙ",a,b,repr(e))
print("ВЫБОР");[print("  ",x[:3]) for x in m.shop_covers("Gorillaz G-Sides")];[print("   mb",x) for x in m.mb_covers("Gorillaz","G-Sides")]
P
python3 /tmp/p.py
