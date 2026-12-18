# -*- coding: utf-8 -*-
# Раунд 2: доработка эмблем — Wikimedia Commons (ещё варианты) + Clearbit logo CDN (PNG)
import json, re, os, urllib.request, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
MKDIR = os.path.join(HERE, 'mkimg')
UA = {'User-Agent': 'Mozilla/5.0 (catalog-build)'}

def http(url, timeout=15):
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(), r.headers.get('Content-Type', '')
    except Exception:
        return None, ''

def commons(fname):
    data, ct = http('https://commons.wikimedia.org/wiki/Special:FilePath/' + urllib.parse.quote(fname))
    if data and (b'<svg' in data[:800] or 'svg' in ct):
        return data
    return None

def clearbit(domain):
    data, ct = http('https://logo.clearbit.com/' + domain)
    if data and data[:8] == b'\x89PNG\r\n\x1a\n' and len(data) > 500:
        return data
    return None

# slug -> (commons кандидаты, clearbit домены)
TARGET = {
 'alfaromeo':   (['Alfa Romeo logo.svg','Alfa Romeo 2020 logo.svg','Alfa Romeo Automobiles logo.svg','Alfa Romeo Logo.svg'], ['alfaromeo.com','alfaromeo.it']),
 'citron':      (['Citroën logo.svg','Citroen logo.svg','Citroën 2016 logo.svg','Citroën Automobiles logo.svg'], ['citroen.com']),
 'daewoo':      (['Daewoo logo.svg','Daewoo Motors logo.svg','Daewoo Global logo.svg'], ['daewoo.com','daewoo.in']),
 'gaz':         (['GAZ logo.svg','GAZ-24 logo.svg','Gorkovsky Avtomobilny Zavod logo.svg','GAZ logo 2003.svg'], ['gaz.ru','gazprom.ru']),
 'hummer':      (['Hummer logo.svg','Hummer EV logo.svg','AM General logo.svg','GMC Hummer logo.svg'], ['hummer.com','gm.com']),
 'kawasaki':    (['Kawasaki logo.svg','Kawasaki Heavy Industries logo.svg','Kawasaki Motors logo.svg','Kawasaki Green Enemy logo.svg'], ['kawasaki.com','kawasaki-motors.com']),
 'landrover':   (['Land Rover logo.svg','Land Rover Logo.svg','Land Rover 2010 logo.svg','Land Rover Automobiles logo.svg'], ['landrover.com','land-rover.com']),
 'lexus':       (['Lexus logo.svg','Lexus.svg','Lexus division logo.svg','Lexus LFA logo.svg'], ['lexus.com']),
 'luaz':        (['LuAZ logo.svg','ZAZ LuAZ logo.svg','LuAZ-969 logo.svg','LuAZ-1302 logo.svg'], ['luaz.ua']),
 'maybach':     (['Maybach logo.svg','Mercedes-Maybach logo.svg','Maybach Manufaktur logo.svg','Mercedes-Maybach S-Class logo.svg'], ['mercedes-benz.com','maybach.com']),
 'mercedesbenz':(['Mercedes-Benz logo.svg','Mercedes-Benz Logo.svg','Mercedes-Benz 2010 logo.svg','Mercedes-Benz star logo.svg','Mercedes Benz logo.svg'], ['mercedes-benz.com']),
 'moskvich':    (['Moskvich logo.svg','AZLK logo.svg','Moskvitch logo.svg','Moskvich 3 logo.svg'], ['moskvich.ru']),
 'noble':       (['Noble Automotive logo.svg','Noble M600 logo.svg','Noble M12 GTO logo.svg'], []),
 'pagani':      (['Pagani logo.svg','Pagani Automobili logo.svg','Pagani Automobili S.p.A. logo.svg','Pagani Utopia logo.svg'], ['pagani.com']),
 'saab':        (['Saab logo.svg','Saab Automobile logo.svg','Saab Automobile AB logo.svg','Saab 9-3 logo.svg'], ['saab.com','saabmedia.com']),
 'uaz':         (['UAZ logo.svg','UAZ-469 logo.svg','Ulyanovsk Automobile Plant logo.svg','UAZ-3151 logo.svg'], ['uaz.ru','uaz.com']),
 'volkswagen':  (['Volkswagen logo.svg','Volkswagen AG logo.svg','VW logo.svg','Volkswagen 2019 logo.svg'], ['volkswagen.com','vw.com']),
 'zaz':         (['ZAZ logo.svg','Zaporozhets logo.svg','ZAZ-965 logo.svg','ZAZ-968 logo.svg'], ['zaz.ua','zaz.com.ua']),
 'w':           (['W Company logo.svg','W Motors logo.svg','W Company Limited logo.svg'], ['w-motors.com','wcompany.cc']),
 'austin':      (['Austin Motor Company logo.svg','Austin logo.svg','Morris Austin logo.svg','Austin-Healey logo.svg'], []),
}

made, failed = [], []
for slug,(cands,domains) in TARGET.items():
    svg_fn = os.path.join(MKDIR, slug + '.svg')
    png_fn = os.path.join(MKDIR, slug + '.png')
    # убрать старый svg-бейдж, если есть png
    got_svg = None
    for c in cands:
        got_svg = commons(c)
        if got_svg: break
    if got_svg:
        open(svg_fn,'wb').write(got_svg)
        if os.path.exists(png_fn): os.remove(png_fn)
        made.append(slug+' <- commons '+c)
        continue
    got_png = None
    for d in domains:
        got_png = clearbit(d)
        if got_png: break
    if got_png:
        open(png_fn,'wb').write(got_png)
        made.append(slug+' <- clearbit '+d)
    else:
        failed.append(slug)

print('got:', len(made))
for m in made: print(' ', m)
print('failed:', failed)

# пересобрать make_img.js по фактическим файлам
s = open(os.path.join(HERE,'car_db.js'), encoding='utf-8').read()
db = json.loads(s[s.index('{'):s.rindex('}')+1])
ALIAS = {'alfa':'Alfa Romeo','land':'Land Rover','rolls':'Rolls-Royce','rollsroyce':'Rolls-Royce','rolls-royce':'Rolls-Royce','cadilac':'Cadillac','mercedes':'Mercedes-Benz','mini':'Mini','mitsubithsi':'Mitsubishi','porshe':'Porsche','tayota':'Toyota','cadilas':'Cadillac','infinity':'Infiniti','laza':'Lada','gazel':'GAZ','dmc':'DMC','hummer':'Hummer','chevrolet':'Chevrolet','citroen':'Citroen','citroën':'Citroen','moskvich':'Moskvich','zaz':'ZAZ','luaz':'Luaz','uaz':'UAZ','gaz':'GAZ','lada':'Lada','ig':'IG','bike':'BIKE','snow':'Snow','motocross':'MotoCross','sherp':'Sherp','ducati':'Ducati','ktm':'KTM','yamaha':'Yamaha','suzuki':'Suzuki','kawasaki':'Kawasaki','harley':'Harley-Davidson','bmw':'BMW','audi':'Audi','volvo':'Volvo','peugeot':'Peugeot','jeep':'Jeep','honda':'Honda','ford':'Ford','volkswagen':'Volkswagen','daewoo':'Daewoo','kia':'KIA','skoda':'Skoda','renault':'Renault','mazda':'Mazda','toyota':'Toyota','nissan':'Nissan','subaru':'Subaru','lexus':'Lexus','mitsubishi':'Mitsubishi','saab':'Saab','tesla':'Tesla','bugatti':'Bugatti','mclaren':'McLaren','lamborghini':'Lamborghini','ferrari':'Ferrari','porsche':'Porsche','bentley':'Bentley','aston':'Aston Martin','acura':'Acura','hyundai':'Hyundai','noble':'Noble','pagani':'Pagani','koenigsegg':'Koenigsegg','austin':'Austin','zeekr':'Zeekr','w':'W'}
def car_make(n):
    w=(n or '').strip().split()[0].lower() if n else ''
    w=re.sub(r'[^a-zа-я0-9-]','',w)
    if not w: return ''
    return ALIAS.get(w) or (w[:1].upper()+w[1:])
def make_slug(m): return re.sub(r'[^a-z0-9]+','',m.lower())
makes=sorted({car_make(e['n']) for e in db.values() if e.get('n') and car_make(e['n'])})
mapping={}
for m in makes:
    sl=make_slug(m)
    for ext in ('.svg','.png'):
        if os.path.exists(os.path.join(MKDIR,sl+ext)):
            mapping[sl]='/mkimg/'+sl+ext; break
open(os.path.join(HERE,'make_img.js'),'w',encoding='utf-8').write('const MAKE_IMG='+json.dumps(mapping,ensure_ascii=False,separators=(',',':'))+';\n')
print('make_img.js:',len(mapping),'entries')
