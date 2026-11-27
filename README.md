# Kontrola obchodních partnerů

Webová aplikace pro kontrolu dodavatelů a odběratelů vůči veřejným rejstříkům ČR:

| Zdroj | Co hlídá |
|---|---|
| ARES + veřejný rejstřík | existence IČO, zánik, likvidace, statutární orgán, nově založené firmy |
| Registr plátců DPH | nespolehlivý plátce, zveřejněné bankovní účty, ověření účtu, na který platíte |
| Insolvenční rejstřík (ISIR) | probíhající insolvenční řízení |

Výsledek: semafor **OK / POZOR / RIZIKO** u každého partnera, export do CSV (Excel).

## Nasazení na Render.com (zdarma)
1. Přihlaste se na https://render.com přes GitHub.
2. **New → Blueprint**, vyberte repozitář `Ares` a potvrďte (Render načte `render.yaml`).
3. Při vytváření vyplňte proměnnou **APP_HESLO** (heslo pro přístup do aplikace).
4. Po nasazení (pár minut) dostanete adresu typu `https://kontrola-partneru.onrender.com`.
   Prohlížeč se zeptá na jméno a heslo: jméno libovolné, heslo = APP_HESLO.

Bezplatná verze po 15 minutách nečinnosti usne, první načtení pak trvá asi minutu.

## Použití
- Vložte IČO, jedno na řádek, nebo nahrajte CSV.
- Volitelně za středník číslo účtu: `27082440;123456789/0800` ověří, zda je účet zveřejněný v registru DPH.

## Lokální spuštění / hromadná kontrola
- `python kontrola_partneru.py` – web na http://localhost:8765 (Python 3.9+, bez dalších balíčků)
- `python kontrola_partneru.py seznam.csv` – uloží `vysledky_RRRRMMDD.csv`

Výsledek je orientační; při riziku ověřte detail přímo v rejstříku (odkazy v aplikaci).
