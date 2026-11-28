"""Aligned TV backdrop blur and per-panel black/white contrast selection."""
import io
from PIL import Image, ImageFilter, ImageOps, ImageStat

PANELS = {'Identity': (18,60,640,83), 'Title': (18,150,964,90),
          **{f'Metric{i}': (18+i*240,250,232,103) for i in range(4)},
          'Mods': (18,358,964,134), 'Footer': (18,505,964,47), 'Heading': (18,12,410,43)}

def glass_image(content):
    with Image.open(io.BytesIO(content)) as source:
        picture = ImageOps.fit(source.convert('RGB'), (1000,570), method=Image.Resampling.LANCZOS)
    picture = picture.filter(ImageFilter.GaussianBlur(22))
    # Measure linear-light luminance, not the misleading average of sRGB bytes.
    linear = [v/255/12.92 if v/255 <= .04045 else ((v/255+.055)/1.055)**2.4 for v in range(256)]
    inks = {}
    for name,(x,y,w,h) in PANELS.items():
        sample = picture.crop((x,y,x+w,y+h)).resize((32,16))
        luminance = sum(.2126*linear[r]+.7152*linear[g]+.0722*linear[b] for r,g,b in sample.getdata())/(32*16)
        inks[name] = {'ink': 'black' if (luminance+.05)/.05 >= 1.05/(luminance+.05) else 'white',
                      'colour': [round(v) for v in ImageStat.Stat(sample).mean]}
    output=io.BytesIO()
    picture.save(output,format='PNG')
    return output.getvalue(), inks
