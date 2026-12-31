"""Tight, opaque covers for original burned-in captions."""
from __future__ import annotations
import math
import re
from pathlib import Path

def frame_box(frame,w,h,b):
 from app import subtitles as S
 y0=max(int(math.ceil(h*.45)),int(math.floor(b.y0*h)))
 y1=min(h,int(math.ceil(b.y1*h)))
 rows={y:S._letter_row(frame[y*w:(y+1)*w]) for y in range(y0,y1)}
 groups=[]
 for y in range(y0,y1):
   xs=rows[y]
   runs=sum(1 for j,x in enumerate(xs) if j==0 or x>xs[j-1]+1)
   if len(xs)>=max(3,w*.025) and runs>=3:
      if groups and y-groups[-1][-1]<=2:
         groups[-1].append(y)
      else:groups.append([y])
 lines=[]
 for g in groups:
   col=[0]*w
   for y in g:
     for x in rows[y]:col[x]+=1
   cs=[]
   gap=max(4,int(round(w*.04)))
   for x,c in enumerate(col):
     if not c:continue
     # horizontal continuation may contain single-pixel rows; keep them
     if cs and x-cs[-1][1]<=gap:
       cs[-1][1]=x;cs[-1][2]+=c
     else:cs.append([x,x,c])
   if not cs:continue
   main=max(cs,key=lambda c:c[2] if .18 <= (c[0]+c[1]+1)/(2*w) <= .82 else c[2]*.1)
   l,r,count=main
   # Include short outer words if separated by a slightly larger gap.
   changed=True
   while changed:
     changed=False
     for a,z,c in cs:
       if a>=l and z<=r:continue
       distance=a-r if a>r else l-z
       if 0<distance<=w*.052 and c>=max(4,count*.035):
         l=min(l,a);r=max(r,z);changed=True
   if r-l+1 < w*.08:continue
   ys=[y for y in range(max(y0,g[0]-1),min(y1,g[-1]+2))
       if sum(1 for x in rows[y] if l<=x<=r)>=2]
   if not ys:continue
   lines.append({"x0":l,"x1":r+1,"y0":ys[0],"y1":ys[-1]+1,"count":sum(col[l:r+1])})
 if not lines:return None
 best=max(lines,key=lambda a:a["count"])
 kept=[]
 for a in lines:
   overlap=min(a["x1"],best["x1"])-max(a["x0"],best["x0"])
   ca=(a["x0"]+a["x1"])/2
   cb=(best["x0"]+best["x1"])/2
   if a is best or (a["count"]>=best["count"]*.25 and overlap>0 and abs(ca-cb)<w*.20):
      kept.append(a)
 kept.sort(key=lambda a:a["y0"])
 # Keep a contiguous vertical block around the principal line.
 idx=kept.index(best);lo=hi=idx
 while lo>0 and kept[lo]["y0"]-kept[lo-1]["y1"]<=max(5,h*.025):lo-=1
 while hi+1<len(kept) and kept[hi+1]["y0"]-kept[hi]["y1"]<=max(5,h*.025):hi+=1
 kept=kept[lo:hi+1]
 return [max(0,min(a["x0"] for a in kept)-1)/w,
         max(0,min(a["y0"] for a in kept)-1)/h,
         min(w,max(a["x1"] for a in kept)+1)/w,
         min(h,max(a["y1"] for a in kept)+1)/h]


def union(boxes):
 boxes=[b for b in boxes if b is not None]
 if not boxes:return None
 return [min(b[0] for b in boxes),min(b[1] for b in boxes),
         max(b[2] for b in boxes),max(b[3] for b in boxes)]


def refine_bands(bands, frames, w, h, step, duration):
 """Find a tight caption box for each sampled time range of confirmed bands."""
 from app import subtitles as S
 for b in bands:
  if not S._is_lower_band(b):continue
  n=len(frames)
  boxes=[]
  present=[]
  gy0=int(round(b.y0*h));gy1=int(round(b.y1*h))
  for i,f in enumerate(frames):
   t=i*step
   inside=not b.intervals or any(a-step*.5 <= t <= z+step*.5 and
          (a <= t <= z) for a,z in b.intervals)
   box=frame_box(f,w,h,b)
   evidence=S._caption_evidence(f,w,h,gy0,gy1)
   on=bool(inside or (evidence and box is not None))
   present.append(on)
   boxes.append(box if on else None)

  valid=[x for x in boxes if x is not None]
  if not valid:
   continue
  # Missing measurements should not expose any original text.
  fallback=union(valid)
  for i in range(n):
   if present[i] and boxes[i] is None:
    near=[boxes[j] for j in (i-1,i+1) if 0<=j<n and boxes[j] is not None]
    boxes[i]=union(near) if near else list(fallback)

  end_time=float(duration or n*step)
  regions=[]

  def add(a,z,box):
   a=max(0.0,a);z=min(end_time,z) if end_time else z
   if box is None or z<=a+.001:return
   box=[round(float(v),5) for v in box]
   if regions and abs(regions[-1][1]-a)<.002 and regions[-1][2:]==box:
     regions[-1][1]=round(z,3)
   else:
     regions.append([round(a,3),round(z,3),*box])

  # Between samples the caption may change at any moment. Cover both adjacent
  # measurements across that uncertainty, while retaining separate time ranges.
  for i in range(n-1):
   a=i*step;z=(i+1)*step
   p,q=present[i],present[i+1]
   mid=(a+z)/2
   if p and q:
      x,y=boxes[i],boxes[i+1]
      add(a,mid,x if similar(x,y) else union([x,y]))
      add(mid,z,y if similar(x,y) else union([x,y]))
   elif p:
      add(a,mid,boxes[i])
   elif q:
      add(mid,z,boxes[i+1])
  if n:
   if present[0]:
     pass
   last=(n-1)*step
   if present[-1]:
      add(last,end_time if end_time-last<=step*1.5 else last+step,boxes[-1])

  # Merge almost identical adjacent regions to keep the caption backing stable.
  merged=[]
  for r in regions:
   if merged and abs(merged[-1][1]-r[0])<.002 and similar(merged[-1][2:],r[2:]):
      u=union([merged[-1][2:],r[2:]])
      merged[-1]=[merged[-1][0],r[1],*u]
   else:
      merged.append(list(r))
  if merged:
   b.regions=merged
   intervals=[]
   for r in merged:
    if intervals and r[0]<=intervals[-1][1]+.002:
      intervals[-1]=(intervals[-1][0],r[1])
    else:
      intervals.append((r[0],r[1]))
   b.intervals=intervals
 return bands


def similar(a,b):
 # Similar measurements can share one box without making it much larger.
 return (abs(a[0]-b[0])<=.025 and abs(a[2]-b[2])<=.025 and
         abs(a[1]-b[1])<=.012 and abs(a[3]-b[3])<=.012)


def parse_time(s):
 h,m,v=s.split(":")
 return int(h)*3600+int(m)*60+float(v)


def clean(text):
 return re.sub(r"\{[^}]*\}","",text).translate({0x202B:None,0x202C:None,0x200F:None,0x200E:None})


def prepare_ass(ass_path, bands, out_w, out_h, duration, cover_path, output_path, halo_font=None, preserve_position=False):
 """Write opaque covers and reposition Persian subtitles into their centres."""
 from app import subtitles as S, subtitle_fonts
 bands=[b for b in (bands or []) if S._is_lower_band(b)]
 if not bands:return False
 content=Path(ass_path).read_text(encoding="utf-8")
 lines=content.splitlines(keepends=True)
 style_line=next((l.rstrip("\r\n") for l in lines if l.startswith("Style:")),None)
 if not style_line:return False
 fields=style_line.split(",")
 font_name=fields[1]
 font=float(fields[2])
 outline=float(fields[16]);shadow=float(fields[17])
 path=None
 for key in subtitle_fonts.FONTS:
   for st in ("default","cue"):
     p,name,_=subtitle_fonts.resolve(key,st)
     if name==font_name:
       path=p;break
   if path is not None:break

 bs=chr(92)
 pos_re=re.compile(re.escape(bs)+r"pos\(([-0-9.]+),([-0-9.]+)\)")
 header=[]
 events=[]
 for l in lines:
  if l.startswith("Dialogue:"):
   p=l.rstrip("\r\n").split(",",9)
   if len(p)<10:
     header.append(l);continue
   events.append({"p":p,"start":parse_time(p[1]),"end":parse_time(p[2]),
                  "drawing":(bs+"p1}") in p[9]})
  else:header.append(l)

 # Group the separate lines of cue cards and the word events of karaoke cues.
 groups=[]
 by_time={}
 for idx,e in enumerate(events):
   key=(e["start"],e["end"])
   by_time.setdefault(key,[]).append(idx)
 for (st,en),ids in sorted(by_time.items()):
   text_ids=[i for i in ids if not events[i]["drawing"]]
   plain=" ".join(clean(events[i]["p"][9]).replace(bs+"N"," ").strip() for i in text_ids)
   if groups and groups[-1]["end"]==st and groups[-1]["plain"]==plain and plain:
      # Merge only karaoke-like adjacent events; identical consecutive normal cues
      # can safely share the same cover too.
      groups[-1]["end"]=en
      groups[-1]["ids"].extend(ids)
   else:
      groups.append({"start":st,"end":en,"ids":list(ids),"plain":plain})

 token=S._font_context.set(path) if path is not None else None
 try:
  for g in groups:
   widths=[]
   line_count=0
   card_widths=[]
   text_y=[]
   for i in g["ids"]:
    e=events[i];text=e["p"][9]
    m=pos_re.search(text)
    if m and not e["drawing"]:
      text_y.append(float(m.group(2)))
    if e["drawing"]:
      nums=re.findall(r"-?\d+(?:\.\d+)?",clean(text))
      # Drawing is preceded by positioning tags; remove tags first.
      coords=[float(v) for v in nums]
      if coords:card_widths.append(max(coords[0::2]) if len(coords)>1 else 0)
      continue
    scale=re.search(re.escape(bs)+r"fscx([0-9.]+)",text)
    ratio=float(scale.group(1))/100 if scale else 1.0
    ls=clean(text).split(bs+"N")
    line_count=max(line_count,len(ls))
    for ln in ls:
      widths.append(S._text_width_em(ln)*font*ratio)
   is_card=any(events[i]["drawing"] for i in g["ids"])
   if is_card:
      # Each cue card is a separate text event.
      first_time=(events[g["ids"][0]]["start"],events[g["ids"][0]]["end"])
      count=sum(1 for i in g["ids"] if not events[i]["drawing"] and
                (events[i]["start"],events[i]["end"])==first_time)
      line_count=max(1,count)
   g["line_count"]=max(1,line_count)
   pw=max(widths or [0])+2*(outline+shadow)
   if card_widths:pw=max(pw,max(card_widths))
   ph=(g["line_count"]*(font*1.02+font*.12) if is_card else
       font*(1.0 if g["line_count"]==1 else 1.85)) + 2*(outline+shadow)
   g["pw"]=pw;g["ph"]=ph
   g["old_y"]=sum(text_y)/len(text_y) if text_y else out_h*.74
   # Cards have repeated positions across karaoke? Cue cards do not use karaoke.
   if is_card and g["ids"]:
      first_time=(events[g["ids"][0]]["start"],events[g["ids"][0]]["end"])
      yy=[float(pos_re.search(events[i]["p"][9]).group(2)) for i in g["ids"]
          if not events[i]["drawing"] and pos_re.search(events[i]["p"][9]) and
          (events[i]["start"],events[i]["end"])==first_time]
      if yy:g["old_y"]=sum(yy)/len(yy)
 finally:
  if token is not None:S._font_context.reset(token)

 pad=font*.35
 target=S.choose_subtitle_band(bands)
 band_regions=[]
 for b in bands:
   if getattr(b,"regions",None):
      rs=[list(r) for r in b.regions]
   else:
      intervals=b.intervals or [(0.0,max(float(duration or 0),max([e["end"] for e in events] or [1])))]
      rs=[[a,z,b.x0,b.y0,b.x1,b.y1] for a,z in intervals]
   band_regions.append(rs)
 ti=next(i for i,b in enumerate(bands) if b is target)
 primary=band_regions[ti]

 def pixel(r):
   return [r[2]*out_w,r[3]*out_h,r[4]*out_w,r[5]*out_h]

 def padded(box):
   return [max(0,box[0]-pad),max(out_h*S.HIDE_MIN_Y,box[1]-pad),
           min(out_w,box[2]+pad),min(out_h,box[3]+pad)]

 def clamp_center(c,size,lo,hi):
   if size>=hi-lo:return (lo+hi)/2
   return min(max(c,lo+size/2),hi-size/2)

 for g in groups:
   overlaps=[r for r in primary if r[0]<g["end"]-.001 and r[1]>g["start"]+.001]
   if not overlaps:continue
   # One stable rectangle per Persian cue prevents the text and backing jumping.
   box=union([pixel(r) for r in overlaps])
   a=padded(box)
   pw=g["pw"]+2*pad
   ph=g["ph"]+2*pad

   def fit(lo,hi,need,limit_lo,limit_hi):
      center=(lo+hi)/2
      if hi-lo<need:
         lo=center-need/2
         hi=center+need/2
      if lo<limit_lo:
         hi=min(limit_hi,hi+(limit_lo-lo));lo=limit_lo
      if hi>limit_hi:
         lo=max(limit_lo,lo-(hi-limit_hi));hi=limit_hi
      return lo,hi

   x0,x1=fit(a[0],a[2],pw,0,out_w)
   y0,y1=fit(a[1],a[3],ph,out_h*S.HIDE_MIN_Y,out_h)
   # Never let clamping expose original text.
   x0=min(x0,a[0]);x1=max(x1,a[2])
   y0=min(y0,a[1]);y1=max(y1,a[3])
   g["cover"]=[x0,y0,x1,y1]
   g["center"]=((x0+x1)/2,(y0+y1)/2)
   if preserve_position:
      cx=float(out_w//2)
      cy=g["old_y"]
      g["manual"]=True
      g["center"]=(cx,cy)
      g["cover"]=[max(0,cx-pw/2),max(0,cy-ph/2),min(out_w,cx+pw/2),min(out_h,cy+ph/2)]

 def centered_cover(original,g):
   if g is not None and "cover" in g:
      return g["cover"]
   return padded(original)

 covers=[]
 boundaries=set([0.0,float(duration or 0)])
 for rs in band_regions:
  for r in rs:boundaries.update((float(r[0]),float(r[1])))
 for g in groups:boundaries.update((g["start"],g["end"]))
 timeline=sorted(boundaries)

 def add_cover(a,z,box,kind):
   rounded=[round(v,1) for v in box]
   for prev in covers:
      if prev["kind"]==kind and abs(prev["end"]-a)<.002 and prev["box"]==rounded:
         prev["end"]=z
         return
   covers.append({"start":a,"end":z,"box":rounded,"kind":kind})

 for a,z in zip(timeline,timeline[1:]):
   if z-a<.001:continue
   mid=(a+z)/2
   active_groups=[g for g in groups if g["start"]<=mid<g["end"]]
   g=active_groups[-1] if active_groups else None
   for bi,rs in enumerate(band_regions):
     active=[pixel(r) for r in rs if r[0]<=mid<r[1]]
     if not active:continue
     original=union(active)
     if bi==ti and g is not None and g.get("manual"):
        add_cover(a,z,padded(original),bi)
        add_cover(a,z,g["cover"],"manual")
     elif bi==ti:
        add_cover(a,z,centered_cover(original,g),bi)
     else:
        add_cover(a,z,padded(original),bi)

 cover_header=(
   "[Script Info]\nScriptType: v4.00+\n"
   f"PlayResX: {out_w}\nPlayResY: {out_h}\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
   "[V4+ Styles]\n"
   "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
   "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
   "Alignment, MarginL, MarginR, MarginV, Encoding\n"
   f"Style: Default,{font_name},{font},&H00000000,&H00000000,&H00000000,&H00000000,"
   "0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n\n"
   "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
 )
 cover_lines=[cover_header]
 feather=3.0
 for c in covers:
   x0,y0,x1,y1=c["box"]
   # Extend the drawing so the slightly feathered fringe lies outside the needed area.
   x0=max(0,x0-feather);y0=max(0,y0-feather)
   x1=min(out_w,x1+feather);y1=min(out_h,y1+feather)
   tags=("{"+bs+"an7"+bs+f"pos({S._ass_num(x0)},{S._ass_num(y0)})"+
         bs+"bord0"+bs+"shad0"+bs+"1c&H000000&"+bs+"1a&H00&"+
         bs+"blur1.5"+bs+"p1}")
   cover_lines.append(
     f"Dialogue: 0,{S._fmt_ass_time(c['start'])},{S._fmt_ass_time(c['end'])},Default,,0,0,0,,"
     +tags+S._rounded_card(x1-x0,y1-y0,min(font*.18,(x1-x0)/2,(y1-y0)/2))+chr(10))
 Path(cover_path).write_text("".join(cover_lines),encoding="utf-8")

 for g in groups:
  if "center" not in g or g.get("manual"):continue
  cx,cy=g["center"]
  dx=cx-out_w//2
  dy=cy-g["old_y"]
  for i in g["ids"]:
   p=events[i]["p"]
   def move(m):
     return bs+f"pos({S._ass_num(float(m.group(1))+dx)},{S._ass_num(float(m.group(2))+dy)})"
   p[9]=pos_re.sub(move,p[9],count=1)

 out=list(header)
 # The events must follow the [Events] section; generated ASS files end their
 # non-dialogue content with that format line.
 for e in events:
   out.append(",".join(e["p"])+chr(10))
 Path(output_path).write_text("".join(out),encoding="utf-8")
 return True
