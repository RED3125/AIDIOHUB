mkdir -p /tmp/m /tmp/s /tmp/r
cat > /tmp/p.py <<'P'
import os,sys
os.environ.update(AUDIOHUB_STATE="/tmp/s",AUDIOHUB_MUSIC="/tmp/m",AUDIOHUB_RUN="/tmp/r");sys.path.insert(0,"rootfs/opt/audiohub");import server as m
bad=0
for a,b,y in [("The Beatles","Rubber Soul",1965),("Metallica","Master of Puppets",1986),("Metallica","...And Justice for All",1988),("Metallica","Metallica",1991),("Metallica","S&M",1999),("Metallica","Reload (LP Remastered)",1997),("Fleetwood Mac","Rumours",1977),("Pink Floyd","The Wall (Disc 1)",1979),("Pink Floyd","Animals",1977),("Gorillaz","G-Sides",2001),("Gorillaz","Gorillaz",2001),("The Cranberries","No Need to Argue",1994),("ABBA","Arrival",1976),("Megadeth","Countdown to Extinction",1992),("King Buffalo","Regenerator",2022),("Кино","Группа крови",1988),("КИНО","45",1982),("Led Zeppelin","Led Zeppelin IV",1971),("Dire Straits","Brothers in Arms",1985),("The Beatles","Abbey Road (2019 Mix)",1969),("The Beatles","The Beatles",1968),("Qwzx","Выдумка",None)]:
    try:r=m.first_year(a,b)
    except Exception as e:r=repr(e)
    print("ГОД",a,"|",b,"->",r,"" if r==y else f"!!! ждали {y}",flush=True)
P
python3 /tmp/p.py
