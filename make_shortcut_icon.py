"""Build each Windows icon size from geometry, independently."""
from PIL import Image, ImageDraw
from pathlib import Path
import io, struct, math


def mark(size):
    k = 8 if size <= 64 else 4
    n = k * size
    img = Image.new("RGBA", (n, n))
    d = ImageDraw.Draw(img)
    for y in range(n):
        t = y / n
        d.line((0,y,n,y), fill=(int(28-18*t),int(138-68*t),int(247-43*t)))
    alpha = Image.new("L", (n,n))
    ImageDraw.Draw(alpha).rounded_rectangle((0,0,n-1,n-1), n*.245, fill=255)
    img.putalpha(alpha)
    cx,cy=n*.5,round(size*.75)*k
    for r in (.456,.256):
        w=k*round(size*.104) if size<=48 else n*.098
        rad=round((n*r+w/2)/k)*k
        pts=[(round(cx+(rad-w/2)*math.sin(a/100)),round(cy-(rad-w/2)*math.cos(a/100))) for a in range(-81,82)]
        d.arc((cx-rad,cy-rad,cx+rad,cy+rad),223.6,316.4,fill="white",width=round(w))
        for x,y in [pts[0],pts[-1]]:
            d.ellipse((x-w/2,y-w/2,x+w/2,y+w/2),fill='white')
    r=round(size*.085*2)*k/2
    d.ellipse((cx-r,cy-r,cx+r,cy+r),fill="#86ffe1")
    return img.resize((size,size),Image.Resampling.LANCZOS)


if __name__ == "__main__":
    base=Path(__file__).resolve().parent
    mark(512).save(base/'shortcut.png')
    sizes=(16,20,24,28,32,36,40,48,56,60,64,72,80,96,128,256)
    out=bytearray(struct.pack('<HHH',0,1,len(sizes)))
    offset=6+16*len(sizes)
    frames=[]
    for size in sizes:
        buf=io.BytesIO()
        mark(size).save(buf,format='PNG')
        data=buf.getvalue()
        out.extend(struct.pack('<BBBBHHII',size%256,size%256,0,0,1,32,len(data),offset))
        frames.append(data)
        offset+=len(data)
    (base/'shortcut.ico').write_bytes(out+b''.join(frames))

