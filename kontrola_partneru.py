#!/usr/bin/env python3
"""
Kontrola obchodních partnerů (dodavatelů a odběratelů) vůči veřejným rejstříkům ČR.

Zdroje:
  * ARES (ekonomické subjekty + veřejný rejstřík)  -> existence, sídlo, zánik, likvidace, statutáři
  * Registr plátců DPH (MF ČR, ADIS)               -> nespolehlivý plátce, zveřejněné bankovní účty
  * Insolvenční rejstřík (ISIR, veřejná WS)        -> probíhající insolvenční řízení

Spuštění (potřeba jen Python 3.9+, žádné další balíčky):
  python kontrola_partneru.py                 -> otevře webové rozhraní na http://localhost:8765
  python kontrola_partneru.py seznam.csv      -> zkontroluje seznam a uloží vysledky_YYYYMMDD.csv
                                                 (vhodné pro pravidelné spouštění, např. Plánovač úloh)

Formát seznamu: jedno IČO na řádek, volitelně oddělovač ; nebo , a číslo účtu,
na který platíte (ověří se, zda je zveřejněný v registru DPH), např.:
  27082440;123456789/0800
"""
import base64
import csv
import os
import datetime as dt
import io
import json
import re
import sys
import threading
import urllib.error
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", 8765))
HOST = os.environ.get("HOST", "127.0.0.1")
HESLO = os.environ.get("APP_HESLO", "")  # při nasazení na web: přístupové heslo (jméno libovolné)
TIMEOUT = 25
UA = "kontrola-partneru/0.1"

ARES_URL = "https://ares.gov.cz/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty/{ico}"
ARES_VR_URL = "https://ares.gov.cz/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty-vr/{ico}"
DPH_URL = "https://adisrws.mfcr.cz/dpr/axis2/services/rozhraniCRPDPH.rozhraniCRPDPHSOAP"
ISIR_URL = "https://isir.justice.cz:8443/isir_cuzk_ws/IsirWsCuzkService"

# Stavy insolvenčního řízení, které už nejsou "živé"
ISIR_UKONCENE = {"VYRIZENA", "PRAVOMOCNA", "ODSKRTNUTA", "MYLNY_ZAPIS", "OBZIVLA_NEPLATNA", "ZRUSENO_VS"}
ISIR_POPIS = {
    "NEVYRIZENA": "insolvenční návrh podán (nevyřízen)",
    "MORATORIUM": "moratorium",
    "UPADEK": "rozhodnuto o úpadku",
    "KONKURS": "konkurs",
    "REORGANIZ": "reorganizace",
    "ODDLUZENI": "oddlužení",
    "K-PO-ZRUS": "konkurs po zrušení",
}


# ---------------------------------------------------------------- pomocné funkce
def validni_ico(ico: str) -> bool:
    if not re.fullmatch(r"\d{8}", ico):
        return False
    s = sum(int(ico[i]) * (8 - i) for i in range(7))
    c = (11 - s % 11) % 10
    return c == int(ico[7])


def normalizuj_ico(raw: str) -> str:
    d = re.sub(r"\D", "", raw or "")
    return d.zfill(8) if 0 < len(d) <= 8 else d


def normalizuj_ucet(u: str) -> str:
    """'19-123/0800' -> '19-123/0800' bez nul na začátku, mezer apod."""
    u = (u or "").replace(" ", "").strip()
    m = re.fullmatch(r"(?:(\d{1,6})-)?(\d{2,10})/(\d{4})", u)
    if not m:
        return u.upper()
    pre, cis, kod = m.groups()
    pre = (pre or "").lstrip("0")
    return f"{pre + '-' if pre else ''}{cis.lstrip('0')}/{kod}"


def http(url, data=None, headers=None):
    h = {"User-Agent": UA, "Accept": "application/json, text/xml"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.status, r.read()


def local(tag):
    return tag.rsplit("}", 1)[-1]


def najdi_klice(obj, podretezec):
    """Rekurzivně vrátí (klíč, hodnota) pro klíče obsahující podřetězec."""
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if podretezec in k.lower():
                out.append((k, v))
            out.extend(najdi_klice(v, podretezec))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(najdi_klice(v, podretezec))
    return out


# ---------------------------------------------------------------- ARES
def ares(ico):
    try:
        _, body = http(ARES_URL.format(ico=ico))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {"nalezen": False}
        raise
    d = json.loads(body)
    reg = d.get("seznamRegistraci") or {}
    return {
        "nalezen": True,
        "nazev": d.get("obchodniJmeno"),
        "sidlo": (d.get("sidlo") or {}).get("textovaAdresa"),
        "dic": d.get("dic"),
        "pravniForma": d.get("pravniForma"),
        "datumVzniku": d.get("datumVzniku"),
        "datumZaniku": d.get("datumZaniku"),
        "stavVR": reg.get("stavZdrojeVr"),
        "stavDPH": reg.get("stavZdrojeDph"),
        "stavISIR": reg.get("stavZdrojeIsir"),
    }


def ares_vr(ico):
    """Veřejný rejstřík: statutární orgán a likvidace. Vrací None, pokud subjekt v VR není."""
    try:
        _, body = http(ARES_VR_URL.format(ico=ico))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    d = json.loads(body)
    zaznamy = d.get("zaznamy") or []
    z = next((x for x in zaznamy if x.get("primarniZaznam")), zaznamy[0] if zaznamy else {})
    statutari = []
    for org in z.get("statutarniOrgany") or []:
        if org.get("datumVymazu"):
            continue
        for cl in org.get("clenoveOrganu") or []:
            if cl.get("datumVymazu"):
                continue
            fo, po = cl.get("fyzickaOsoba") or {}, cl.get("pravnickaOsoba") or {}
            jm = " ".join(x for x in [fo.get("titulPredJmenem"), fo.get("jmeno"), fo.get("prijmeni")] if x)
            jm = jm or po.get("obchodniJmeno") or ""
            fce = (cl.get("clenstvi") or {}).get("funkce", {}).get("nazev") or cl.get("nazevAngazma") or ""
            if jm:
                statutari.append(f"{jm} ({fce})" if fce else jm)
    likvidace = False
    for _, v in najdi_klice(z, "likvidac"):
        polozky = v if isinstance(v, list) else [v]
        for p in polozky:
            if p and not (isinstance(p, dict) and p.get("datumVymazu")):
                likvidace = True
    return {"statutari": statutari, "likvidace": likvidace}


# ---------------------------------------------------------------- Registr plátců DPH
def dph_hromadne(dic_list):
    """Vrátí {dic_bez_CZ: {...}} pro max. 100 DIČ najednou."""
    out = {}
    dic_list = [d for d in dic_list if d]
    for i in range(0, len(dic_list), 100):
        davka = dic_list[i:i + 100]
        dics = "".join(f"<dic>{d}</dic>" for d in davka)
        env = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
            "<soapenv:Body>"
            f'<StatusNespolehlivyPlatceRozsirenyRequest xmlns="http://adis.mfcr.cz/rozhraniCRPDPH/">{dics}'
            "</StatusNespolehlivyPlatceRozsirenyRequest></soapenv:Body></soapenv:Envelope>"
        ).encode("utf-8")
        _, body = http(DPH_URL, env, {"Content-Type": "text/xml; charset=utf-8",
                                       "SOAPAction": "getStatusNespolehlivyPlatceRozsireny"})
        out.update(parsuj_dph(body))
    return out


def parsuj_dph(body):
    out = {}
    root = ET.fromstring(body)
    for el in root.iter():
        if local(el.tag) != "statusPlatceDPH":
            continue
        ucty = []
        for u in el.iter():
            t = local(u.tag)
            if t == "standardniUcet":
                pre = u.get("predcisli")
                ucty.append(normalizuj_ucet(f"{pre + '-' if pre else ''}{u.get('cislo')}/{u.get('kodBanky')}"))
            elif t == "nestandardniUcet":
                ucty.append((u.get("cislo") or "").replace(" ", "").upper())
        out[el.get("dic")] = {
            "nespolehlivy": el.get("nespolehlivyPlatce"),  # ANO / NE / NENALEZEN
            "ucty": ucty,
        }
    return out


# ---------------------------------------------------------------- Insolvenční rejstřík
def isir(ico):
    env = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:typ="http://isirws.cca.cz/types/"><soapenv:Body><typ:getIsirWsCuzkDataRequest>'
        f"<ic>{ico}</ic><maxPocetVysledku>50</maxPocetVysledku>"
        "</typ:getIsirWsCuzkDataRequest></soapenv:Body></soapenv:Envelope>"
    ).encode("utf-8")
    _, body = http(ISIR_URL, env, {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": ""})
    return parsuj_isir(body)


def parsuj_isir(body):
    rizeni = []
    root = ET.fromstring(body)
    for el in root.iter():
        if local(el.tag) != "data":
            continue
        f = {local(c.tag): (c.text or "").strip() for c in el}
        stav = f.get("druhStavKonkursu", "")
        spis = f"{f.get('druhVec', 'INS')} {f.get('bcVec', '')}/{f.get('rocnik', '')}"
        rizeni.append({
            "spis": spis,
            "stav": stav,
            "aktivni": stav not in ISIR_UKONCENE,
            "url": f.get("urlDetailRizeni", ""),
        })
    return rizeni


# ---------------------------------------------------------------- vyhodnocení
def zkontroluj(polozky):
    """polozky: list of (ico, ucet_k_overeni). Vrací list výsledků."""
    vysledky = []
    for ico_raw, ucet in polozky:
        ico = normalizuj_ico(ico_raw)
        vysledky.append({"ico": ico, "ucetKOvereni": (ucet or "").strip(), "nazev": "", "rizika": [],
                         "upozorneni": [], "info": {}, "chyby": []})

    platne = [v for v in vysledky if validni_ico(v["ico"])]
    for v in vysledky:
        if v not in platne:
            v["rizika"].append("Neplatné IČO (nesedí kontrolní číslice)")

    def ares_job(v):
        try:
            v["info"]["ares"] = ares(v["ico"])
        except Exception as e:
            v["chyby"].append(f"ARES: {e}")
        try:
            v["info"]["vr"] = ares_vr(v["ico"])
        except Exception as e:
            v["chyby"].append(f"Veřejný rejstřík: {e}")
        try:
            v["info"]["isir"] = isir(v["ico"])
        except Exception as e:
            v["chyby"].append(f"Insolvenční rejstřík nedostupný ({e}), použit jen příznak z ARES")

    with ThreadPoolExecutor(max_workers=5) as ex:
        list(ex.map(ares_job, platne))

    dic_map = {}
    for v in platne:
        a = v["info"].get("ares") or {}
        if a.get("dic"):
            dic_map[v["ico"]] = re.sub(r"^CZ", "", a["dic"].upper())
    dph = {}
    if dic_map:
        try:
            dph = dph_hromadne(sorted(set(dic_map.values())))
        except Exception as e:
            for v in platne:
                if v["ico"] in dic_map:
                    v["chyby"].append(f"Registr DPH: {e}")
    for v in platne:
        if v["ico"] in dic_map:
            v["info"]["dph"] = dph.get(dic_map[v["ico"]])
        vyhodnot(v)
    return vysledky


def vyhodnot(v):
    r, u = v["rizika"], v["upozorneni"]
    a = v["info"].get("ares")
    if not a:
        u.append("Údaje z ARES se nepodařilo načíst")
    elif not a["nalezen"]:
        r.append("Subjekt v ARES neexistuje")
        return
    else:
        v["nazev"] = a.get("nazev") or ""
        if a.get("datumZaniku"):
            r.append(f"Subjekt zanikl ({a['datumZaniku']})")
        if "likvidaci" in v["nazev"].lower():
            r.append("Subjekt je v likvidaci")
        if a.get("datumVzniku"):
            try:
                vznik = dt.date.fromisoformat(a["datumVzniku"][:10])
                if (dt.date.today() - vznik).days < 365:
                    u.append(f"Nový subjekt, vznik {vznik.isoformat()} (méně než rok)")
            except ValueError:
                pass

    vr = v["info"].get("vr")
    if vr and vr.get("likvidace") and "Subjekt je v likvidaci" not in r:
        r.append("Ve veřejném rejstříku je zapsána likvidace")

    ins = v["info"].get("isir")
    if ins is not None:
        akt = [x for x in ins if x["aktivni"]]
        if akt:
            popis = ", ".join(f"{x['spis']} – {ISIR_POPIS.get(x['stav'], x['stav'].lower())}" for x in akt)
            r.append(f"Insolvenční řízení: {popis}")
        elif ins:
            u.append(f"V minulosti insolvenční řízení ({len(ins)}×), nyní ukončeno")
    elif a and a.get("stavISIR") == "AKTIVNI":
        r.append("ARES uvádí záznam v insolvenčním rejstříku – ověřte na isir.justice.cz")

    d = v["info"].get("dph")
    if a and a.get("dic") and d:
        if d["nespolehlivy"] == "ANO":
            r.append("NESPOLEHLIVÝ PLÁTCE DPH")
        elif d["nespolehlivy"] == "NENALEZEN":
            u.append("DIČ není v registru plátců DPH (není plátce nebo skupinová registrace)")
        if d["nespolehlivy"] in ("ANO", "NE") and not d["ucty"]:
            u.append("Plátce DPH nemá zveřejněný žádný bankovní účet")
        if v["ucetKOvereni"]:
            if normalizuj_ucet(v["ucetKOvereni"]) not in d["ucty"]:
                r.append(f"Účet {v['ucetKOvereni']} NENÍ zveřejněn v registru DPH (riziko ručení za DPH)")
    elif a and a.get("nalezen") and not a.get("dic"):
        u.append("Subjekt nemá DIČ / není plátce DPH")
        if v["ucetKOvereni"]:
            u.append("Účet nelze ověřit – subjekt není plátce DPH")

    if v["chyby"]:
        u.extend(v["chyby"])


def stav(v):
    return "RIZIKO" if v["rizika"] else ("POZOR" if v["upozorneni"] else "OK")


def do_radku(v):
    a = v["info"].get("ares") or {}
    d = v["info"].get("dph") or {}
    vr = v["info"].get("vr") or {}
    return {
        "Stav": stav(v),
        "IČO": v["ico"],
        "Název": v["nazev"],
        "DIČ": a.get("dic") or "",
        "Sídlo": a.get("sidlo") or "",
        "Nespolehlivý plátce": d.get("nespolehlivy", ""),
        "Zveřejněné účty": ", ".join(d.get("ucty", [])),
        "Statutární orgán": "; ".join(vr.get("statutari", [])),
        "Rizika": " | ".join(v["rizika"]),
        "Upozornění": " | ".join(v["upozorneni"]),
        "Zkontrolováno": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


def parsuj_vstup(text):
    polozky = []
    for row in csv.reader(io.StringIO(text), delimiter=";" if ";" in text else ","):
        if not row:
            continue
        ico = row[0].strip()
        if not re.search(r"\d", ico) or ico.lower().startswith(("ičo", "ico")):
            continue
        ucet = row[1].strip() if len(row) > 1 else ""
        polozky.append((ico, ucet))
    if len(polozky) <= 1 and not (";" in text or "," in text):
        polozky = [(x, "") for x in re.split(r"[\s]+", text) if re.search(r"\d", x)]
    return polozky


# ---------------------------------------------------------------- web
HTML = r"""<!doctype html><html lang="cs"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Kontrola partnerů</title>
<style>
body{font-family:system-ui,Segoe UI,sans-serif;margin:0;background:#f5f6f8;color:#1d2330}
main{max-width:1100px;margin:0 auto;padding:24px 16px}
h1{font-size:22px;margin:0 0 4px}.sub{color:#5b6475;margin:0 0 20px;font-size:14px}
.card{background:#fff;border:1px solid #e1e4ea;border-radius:10px;padding:16px;margin-bottom:16px}
textarea{width:100%;box-sizing:border-box;height:110px;font:14px monospace;padding:8px;border:1px solid #cfd4dc;border-radius:6px}
button{background:#1f5fd6;color:#fff;border:0;border-radius:6px;padding:9px 16px;font-size:14px;cursor:pointer}
button.sec{background:#e8ecf3;color:#1d2330}button:disabled{opacity:.5}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:10px}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{text-align:left;padding:8px;border-bottom:1px solid #eceff3;vertical-align:top}
th{font-size:12px;color:#5b6475;text-transform:uppercase}
.b{display:inline-block;padding:2px 8px;border-radius:10px;font-weight:600;font-size:12px}
.OK{background:#dff3e4;color:#17663a}.POZOR{background:#fff1d1;color:#8a5a00}.RIZIKO{background:#fde0dd;color:#a3261b}
ul{margin:0;padding-left:18px}.r{color:#a3261b}.u{color:#8a5a00}.muted{color:#5b6475;font-size:12px}
details summary{cursor:pointer;color:#1f5fd6;font-size:13px}
</style></head><body><main>
<h1>Kontrola obchodních partnerů</h1>
<p class="sub">ARES · veřejný rejstřík · registr plátců DPH (nespolehlivý plátce, zveřejněné účty) · insolvenční rejstřík</p>
<div class="card">
<label for="t"><b>IČO</b> – jedno na řádek. Volitelně za středník číslo účtu, na který platíte (ověří se v registru DPH).</label>
<textarea id="t" placeholder="27082440&#10;00177041;123456789/0800"></textarea>
<div class="row"><button id="go">Zkontrolovat</button>
<label class="sec" style="font-size:14px">nebo nahrát CSV: <input type="file" id="f" accept=".csv,.txt"></label>
<button class="sec" id="exp" disabled>Stáhnout výsledky (CSV)</button><span id="st" class="muted"></span></div>
</div>
<div class="card" id="out" hidden><table><thead><tr><th>Stav</th><th>Partner</th><th>Zjištění</th></tr></thead><tbody id="tb"></tbody></table></div>
</main><script>
let rows=[];const $=id=>document.getElementById(id);
const esc=s=>(s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
$('f').onchange=async e=>{const f=e.target.files[0];if(f){$('t').value=await f.text();}};
$('go').onclick=async()=>{const txt=$('t').value.trim();if(!txt)return;
 $('go').disabled=true;$('st').textContent='Kontroluji… (u delšího seznamu to může trvat i minuty)';
 try{const r=await fetch('/api/kontrola',{method:'POST',headers:{'Content-Type':'text/plain;charset=utf-8'},body:txt});
  const j=await r.json();rows=j.radky;render(j.vysledky);$('exp').disabled=false;$('st').textContent=`Hotovo: ${j.vysledky.length} subjektů`;}
 catch(e){$('st').textContent='Chyba: '+e}finally{$('go').disabled=false}};
function render(v){$('out').hidden=false;$('tb').innerHTML=v.map((x,i)=>{const R=rows[i];
 const li=(a,c)=>a.map(t=>`<li class="${c}">${esc(t)}</li>`).join('');
 return `<tr><td><span class="b ${R['Stav']}">${R['Stav']}</span></td>
 <td><b>${esc(R['Název'])||'—'}</b><div class="muted">IČO ${esc(R['IČO'])}${R['DIČ']?' · DIČ '+esc(R['DIČ']):''}</div><div class="muted">${esc(R['Sídlo'])}</div></td>
 <td><ul>${li(x.rizika,'r')}${li(x.upozorneni,'u')}${!x.rizika.length&&!x.upozorneni.length?'<li>Bez zjištěných rizik</li>':''}</ul>
 <details><summary>Detail</summary><div class="muted">Nespolehlivý plátce: ${esc(R['Nespolehlivý plátce'])||'—'}<br>
 Zveřejněné účty: ${esc(R['Zveřejněné účty'])||'—'}<br>Statutární orgán: ${esc(R['Statutární orgán'])||'—'}<br>
 <a href="https://ares.gov.cz/ekonomicke-subjekty?ico=${R['IČO']}" target="_blank">ARES</a> ·
 <a href="https://or.justice.cz/ias/ui/rejstrik-$firma?ico=${R['IČO']}" target="_blank">Obchodní rejstřík</a> ·
 <a href="https://isir.justice.cz/isir/ueu/vysledek_lustrace.do?ic=${R['IČO']}&aktualnost=AKTUALNI_I_UKONCENA" target="_blank">ISIR</a></div></details></td></tr>`}).join('')}
$('exp').onclick=()=>{const h=Object.keys(rows[0]);const q=s=>'"'+String(s).replace(/"/g,'""')+'"';
 const csv='﻿'+[h.join(';'),...rows.map(r=>h.map(k=>q(r[k])).join(';'))].join('\r\n');
 const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([csv],{type:'text/csv'}));
 a.download='kontrola_partneru_'+new Date().toISOString().slice(0,10)+'.csv';a.click()};
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _ok(self):
        if not HESLO:
            return True
        try:
            _, pw = base64.b64decode(self.headers.get("Authorization", "")[6:]).decode().split(":", 1)
            if pw == HESLO:
                return True
        except Exception:
            pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Kontrola partneru"')
        self.end_headers()
        return False

    def do_GET(self):
        if self._ok():
            self._send(200, HTML, "text/html; charset=utf-8")

    def do_POST(self):
        if not self._ok():
            return
        if self.path != "/api/kontrola":
            return self._send(404, "nenalezeno", "text/plain")
        n = int(self.headers.get("Content-Length", 0))
        text = self.rfile.read(n).decode("utf-8-sig", "replace")
        vys = zkontroluj(parsuj_vstup(text)[:500])
        self._send(200, json.dumps({"vysledky": vys, "radky": [do_radku(v) for v in vys]},
                                   ensure_ascii=False), "application/json; charset=utf-8")


def main():
    if len(sys.argv) > 1:
        with open(sys.argv[1], encoding="utf-8-sig") as f:
            vys = zkontroluj(parsuj_vstup(f.read()))
        radky = [do_radku(v) for v in vys]
        out = f"vysledky_{dt.date.today():%Y%m%d}.csv"
        with open(out, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(radky[0].keys()), delimiter=";")
            w.writeheader()
            w.writerows(radky)
        for r in radky:
            print(f"{r['Stav']:7} {r['IČO']}  {r['Název'][:45]:45}  {r['Rizika'] or r['Upozornění']}")
        print(f"\nUloženo do {out}")
        sys.exit(1 if any(r["Stav"] == "RIZIKO" for r in radky) else 0)
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    url = f"http://localhost:{PORT}"
    print(f"Aplikace běží na {url}  (ukončení Ctrl+C)", flush=True)
    if HOST == "127.0.0.1":
        threading.Timer(1, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
