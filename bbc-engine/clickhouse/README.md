# ClickHouse pentru bbc-engine: partea 1

Modulul 1 din cursul „ClickHouse за вечер”, aplicat pe datele noastre. Rezultatul e tabelul `events` v1: schema evenimentelor brute ale motorului.

**Stare: e doar design.** Nimic nu rulează încă pe Railway, iar schema nu e aplicată nicăieri (**APPLIED: nu**).

| Fișier | Ce e |
|---|---|
| `schema/001_events.sql` | Tabelul `events` v1, cu motivul fiecărei alegeri |
| `prototype/module1.py` | Prototipul: construiește datele de probă, rulează experimentele și scrie cifrele |
| `prototype/results-2026-12-08.json` | Cifrele de mai jos, așa cum le-a scris prototipul |

Rularea, fără server: `pip install chdb && python -I prototype/module1.py --rows 2200000`. Prototipul folosește ClickHouse 26.11, încorporat prin chDB, într-un director temporar.

## Datele de probă

Sunt 2,2 milioane de evenimente, adică 90 de zile la volumul nostru de azi: în 30 de zile, până pe 8 decembrie, PostHog a primit 734.778 de evenimente.

Amestecul e cel real din PostHog:
- cele 50 de evenimente proprii, în proporțiile lor;
- plus vizualizările de pagină, click-urile, schimbările din câmpuri și evenimentele tehnice pe care le va duce motorul.

Proporțiile pentru site sunt BBC 88% și BCT 12%. Vizitatorii, sesiunile, sursele, dispozitivele și proprietățile au forma și mărimea celor reale.

## 1.1. Rânduri și coloane

Pe aceleași 65.537 de rânduri:
- `SELECT count()` citește **131 KB**;
- `SELECT *` citește **87,6 MB**, de vreo **670 de ori** mai mult.

**Regula pentru motor și rapoarte:** cerem doar coloanele de care avem nevoie. `props` se citește doar când trebuie, niciodată `SELECT *`.

## 1.2. Cheia de sortare

Aceleași date, sub patru chei de sortare. Am rulat întrebările noastre obișnuite pe fiecare. Tabelul arată câtă dată citește fiecare întrebare.

| Întrebarea | A: eveniment întâi + proiecția `by_visitor` | A fără proiecție | B: data întâi | C: vizitatorul întâi |
|---|---|---|---|---|
| Q1: funnel-ul pe 7 zile (3 evenimente) | **0,46 MB** (6/111 granule) | 0,46 MB | 1,37 MB | 8,03 MB |
| Q2: un eveniment pe 90 de zile, pe zile | **0,36 MB** (5/271) | 0,36 MB | 4,82 MB | 19,49 MB |
| Q3: cronologia unui vizitator (88 de evenimente) | **1,82 MB** (4/270, prin proiecție) | 44,68 MB (270/270) | 41,84 MB | 2,42 MB |
| Q4: toate evenimentele pe 30 de zile, pe zile | 6,86 MB | 6,86 MB | 6,13 MB | 7,22 MB |
| Q5: citirea A/B pe 30 de zile | **0,79 MB** (5/111) | 0,79 MB | 3,10 MB | 15,52 MB |

**Citiri la rece.** ClickHouse 26 ține minte granulele pe care un filtru le-a găsit goale și le sare la rularea următoare (*query condition cache*, pornit implicit). Prima versiune a acestui tabel a luat cea mai rapidă din trei rulări, adică una cu cache-ul cald. Asta a îmbunătățit artificial citirile complete; Q3 fără proiecție apărea cu 18,84 MB în loc de 44,68. Cronologia unui vizitator e de fiecare dată alt filtru, deci cifrele de mai sus sunt măsurate la rece (`use_query_condition_cache = 0`). Corectat pe 8 decembrie; decizia rămâne aceeași.

Cheile de sortare comparate:
- **A:** `ORDER BY (site, event, toDate(ts), visitor_id, ts)`
- **B:** `ORDER BY (site, toDate(ts), event, visitor_id)`
- **C:** `ORDER BY (site, visitor_id, ts)`

**Decizia: varianta A, cu proiecția `by_visitor`.**
- Aproape tot ce întrebăm numește site-ul și unul sau câteva evenimente pe o perioadă: funnel-uri, cifre zilnice, A/B. Pe asta A citește de 3–13 ori mai puțin decât B.
- Cronologia unui vizitator (trăsăturile pentru modele) e singurul loc unde A singură pierde: citește tot tabelul.
- Proiecția `by_visitor` e o copie îngustă (7 coloane), sortată după vizitator. Cu ea, Q3 citește de 24 de ori mai puțin, chiar mai puțin decât varianta C. Costul ei e +27 MB, adică +11% spațiu pe disc.

Partiția e pe lună (`toYYYYMM(ts)`). La vreo un milion de rânduri pe lună, asta înseamnă câteva bucăți pe lună, nu mii. Și o lună întreagă se poate șterge dintr-odată când îi expiră TTL-ul de 13 luni.

## Spațiul pe disc

| | Comprimat | Necomprimat |
|---|---|---|
| Tabelul A (2,2 milioane de rânduri, 90 de zile) | 245 MB | 1.269 MB |
| din care proiecția | 27 MB | — |

- **Compresia e de 5,2 ori,** cam 111 octeți pe rând.
- **Pe lună: vreo 90 MB. Pe an: vreo 1,1 GB.** Discul pe Railway costă mai puțin de 1 USD pe lună. Costul real e memoria serverului, nu discul.
- **Cele mai mari coloane:**
  - `props`: 102 MB, adică 41% (compresie de 9,6 ori);
  - `event_id`: 35 MB (UUID aleator, nu se comprimă);
  - `session_id` și `visitor_id`: câte 25 MB;
  - `ts` și `received_at`: câte 12 MB.

  De lucrat în partea 2: codec-uri pentru timp, UUIDv7 și ce chei din `props` devin coloane.

## 1.3. Inserarea: loturi, nu rânduri

| | Bucăți create | Timp |
|---|---|---|
| 500 × `INSERT` de câte un rând | **500** | 6,2 s |
| 1 × `INSERT` de 500 de rânduri | **1** | 0,013 s |

Fiecare `INSERT` face o bucată nouă pe disc, iar bucățile se unesc după aceea, în fundal. Cu un `INSERT` pe fiecare eveniment, ClickHouse ar ajunge să refuze inserările („Too many parts”).

**Politica motorului:**
- **Banda „rest”:** motorul strânge evenimentele și face un `INSERT` la 5 secunde sau la 5.000 de rânduri, care vine întâi. La volumul de azi (vreo 0,28 evenimente pe secundă), asta înseamnă doar 1–2 rânduri pe `INSERT`, nu câteva zeci cum scria aici prima dată. Partea 2 măsoară ce face asta cu bucățile.
- **Banda „bani”** (cererea trimisă, contactul lăsat): `async_insert = 1, wait_for_async_insert = 1`. Serverul grupează singur aceste evenimente, iar motorul îi răspunde browserului abia după ce ClickHouse a scris.
- **La reîncercarea aceluiași lot,** motorul trimite același `insert_deduplication_token`, ca să nu apară dubluri.
- **Dublurile între loturi diferite** le oprește motorul, ținând minte `event_id` timp de o zi. Tabelul rămâne doar cu adăugare, fără motor Replacing.

**De verificat pe serverul real:** în chDB, `async_insert` nu se poate testa (`Cannot flush asynchronous insert queue because it is not initialized`). E primul test după ce pornim ClickHouse pe Railway.

## 1.4. Ce cere motorul și în ce format

Motorul citește răspunsurile în `JSONEachRow`, câte un obiect pe rând. Exemplu, cronologia unui vizitator:

```
{"ts":"2026-09-15 04:08:36.960","event":"element_clicked","page":"\/business-class-flights\/boston-to-dublin"}
```

Fiecare întrebare a motorului numește coloanele de care are nevoie și are un `LIMIT`.

## Ce urmează: partea 2 (Modulul 2)

- **Bucățile și fuziunile pe ritmul real de inserare** (`system.parts`): câte bucăți apar pe zi la un `INSERT` la 5 secunde.
- **Tipurile și codec-urile:**
  - `ts` și `received_at` cu `Delta` / `DoubleDelta` + `ZSTD`;
  - `received_at` ca diferență în milisecunde (`Int32`);
  - `event_id` ca UUIDv7;
  - cheile din `props` care trebuie mutate în coloane.
- **Partițiile** verificate pe întrebările cu interval de timp.

Apoi Modulul 3 (agregate, cuantile, tablouri: A/B și funnel-uri), Modulul 4 (proiecții și vederi materializate pentru panou) și Modulul 6 (TTL, mutații, tabelele de sistem).
