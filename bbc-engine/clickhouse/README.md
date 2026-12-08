# ClickHouse pentru bbc-engine

Depozitul de evenimente al motorului, construit pe cursul „ClickHouse за вечер”, aplicat pe datele noastre. Fiecare modul din curs e o parte aici, cu un prototip care măsoară totul.

**Stare:** serverul e descris în `server/` și rulează pe Railway. `schema/001_events.sql` a fost aplicat pe 8 decembrie 2026, la primul deploy reușit al serviciului `ClickHouse` (**APPLIED: da**). Ce e aplicat acum se vede în `bbc._migrations` și în linia `bbc-clickhouse: {...}` din logul fiecărei porniri.

| Fișier | Ce e |
|---|---|
| `Dockerfile`, `server/` | Serverul: imaginea, setările, profilurile, utilizatorii, migrațiile |
| `schema/001_events.sql` | Tabelul `events` **v2**, designul de acum, cu motivul fiecărei alegeri |
| `prototype/module2.py` | Partea 2 (Modulul 2): bucăți, cheia de sortare, partiții, tipuri |
| `prototype/results-module2-2026-12-08.json` | Cifrele părții 2 |
| `prototype/module1.py` | Partea 1 (Modulul 1): rânduri și coloane, cheia de sortare, inserarea |
| `prototype/results-2026-12-08.json` | Cifrele părții 1 |
| `prototype/events_v1.sql` | `events` v1, înghețat, cum l-a măsurat partea 1 |

Rularea, fără server: `pip install chdb && python -I prototype/module2.py` (sau `module1.py`). Prototipul folosește ClickHouse 26.11, încorporat prin chDB, într-un director temporar. Partea 2 durează vreo 3 minute.

# Serverul: ClickHouse pe Railway

**Unde:**
- serviciul `ClickHouse` din proiectul Railway „BBC Admin Panel”, mediul `production`;
- regiunea europe-west4, lângă API;
- fără domeniu public și fără proxy TCP: se ajunge la el doar din rețeaua privată a proiectului, la `clickhouse.railway.internal`, pe portul 8123 (HTTP) sau 9000 (nativ).

**Ce rulează:** imaginea oficială ClickHouse 26.11 (`Dockerfile`, în rădăcina serviciului), aceeași versiune pe care au măsurat-o prototipurile. Setările sunt în `server/config.d/bbc.xml`, profilurile în `server/users.d/bbc.xml`, iar datele stau pe un volum montat la `/var/lib/clickhouse`.

**Schema:**
- La fiecare pornire, `server/initdb/10-migrate.sh` aplică fișierele noi din `schema/` în baza `bbc`. Fiecare fișier aplicat e notat în `bbc._migrations`, cu SHA-256-ul lui.
- Un fișier aplicat nu se mai editează. O schimbare se face într-un fișier nou, cu numărul următor (`002_….sql`); dacă cineva editează totuși unul aplicat, logul avertizează.
- Dacă un fișier eșuează, serverul nu pornește: o bază migrată pe jumătate nu servește niciodată.

**Utilizatorii:**

| Utilizator | Pentru | Drepturi | Parola |
|---|---|---|---|
| `bbc_engine` | motorul: inserări, cronologia unui vizitator | `INSERT` și `SELECT` pe `bbc.*` | `CH_ENGINE_PASSWORD` |
| `bbc_reader` | panoul de admin, analiza | doar citire pe `bbc.*` (`readonly = 2`, poate pune setări pe întrebare) | `CH_READER_PASSWORD` |
| `bbc_admin` | migrații de mână, investigații | totul pe `bbc.*`, citire pe `system.*` | `CH_ADMIN_PASSWORD` |
| `default` | migrațiile și verificarea de sănătate, din container | totul | fără parolă, **doar localhost** |

- **Parolele le generează Railway** (`${{secret(48)}}`). Un alt serviciu le ia prin referință (`${{ClickHouse.CH_ENGINE_PASSWORD}}`), nu copiate.
- **Un utilizator fără parolă de minimum 24 de caractere nu e creat,** iar logul spune asta (`server/bbc-entrypoint.sh`). În fișierul de utilizatori ajunge doar SHA-256-ul parolei.

**Verificarea unei porniri:** în logul de deploy, linia `bbc-clickhouse: {...}` arată versiunea, tabelele din `bbc`, migrațiile aplicate, setările tabelului `events` și dacă proiecția există.

**Resurse:**
- Serverul se ține singur în 2 GiB de memorie, cu cache-uri mici.
- Pool-ul de fuziuni nu e setat în config, pentru că CREATE TABLE verifică pragurile MergeTree față de el și a refuzat tabelul cu un pool mai mic. La pornire, ClickHouse îl potrivește singur: pe cei 3 GB din Railway scrie „Lowered background_pool_size from 16 to 2”. Două fire ajung pentru ritmul nostru. CI pornește containerul cu aceleași limite (3 GB, 2 CPU) și verifică că un `DELETE` (o mutație) tot se termină.
- Dintre jurnalele de sistem păstrează `query_log` și `part_log`, câte 30 de zile, plus `crash_log`, scris doar dacă serverul cade. Restul sunt oprite, inclusiv cele pe care 26.11 le pornește implicit și care scriu tot timpul (`error_log`, `query_metric_log`, `background_schedule_pool_log`). Lista e verificată pe `config.xml`-ul versiunii 26.11.14.9, iar CI pică dacă apare alt jurnal scris. Pe volumul din Railway, tabelele create de primele porniri rămân, dar nu mai cresc.
- Ascultă doar pe 8123 (HTTP) și 9000 (nativ); porturile de compatibilitate MySQL și PostgreSQL și cel de replicare sunt închise.

**Logurile:** fiecare linie a serverului e un obiect JSON cu nivelul real (`level`, `message`, `logger`, `query_id`), forma pe care o citește Railway. Liniile noastre (`bbc-…`) merg pe stdout, iar pe stderr doar când ceva e greșit. Așa, filtrul de erori din Railway arată doar erori; ca text simplu pe stderr, și „Ready for connections” ar apărea ca eroare. Verificat pe Railway: liniile serverului apar ca `info` și `warn`.

O excepție rămâne: înainte să-și pornească logul, ClickHouse scrie ca text pe stderr trei linii despre fișierele de configurare („Processing/Merging configuration file …”), iar Railway le arată ca `error`. Serverul pornește de două ori la fiecare deploy (o dată doar pentru migrații, apoi pentru trafic), deci sunt 6 linii pe deploy. Nu sunt erori.

**Ce nu facem:**
- nu-i dăm domeniu public și nici proxy TCP;
- nu edităm un fișier de schemă deja aplicat;
- nu schimbăm versiunea imaginii fără să rulăm prototipurile pe aceeași versiune.

---

# Partea 2: cum își ține MergeTree datele (Modulul 2)

Modulul 2 are patru lecții: bucățile și fuziunile, cheia de sortare, partițiile și tipurile. Le-am rulat pe tabelul nostru, împreună cu cele cinci propuneri ale colegului la `events` v1. Rezultatul e `events` v2, în `schema/001_events.sql`, aplicat pe server din 8 decembrie (vezi „Serverul”).

**Datele de probă** sunt aceleași 2,2 milioane de evenimente ca în partea 1 (90 de zile la volumul de azi), plus ce era prea simplu acolo:
- 854 de pagini și 120 de țări, ca în PostHog;
- vreo 25.000 de user agent-uri în 90 de zile (PostHog: 9.898 în 30);
- o întârziere între eveniment și sosirea lui la motor. Până avem motorul, e o presupunere: 60% ajung în sub o secundă, 35% în 1–15 s (într-un lot), 4% în 15 s – 5 min și 1% din coada offline, până la 48 de ore;
- id-uri UUIDv7 pentru evenimente și sesiuni.

## Pe scurt: v1 față de v2

| | v1 | v2 |
|---|---|---|
| Tabelul, comprimat (90 de zile) | 251,7 MB | **140,3 MB** (−44%) |
| Proiecția `by_visitor` | 35,3 MB, 7 coloane | **19,7 MB**, 18 coloane |
| Pe disc, în total | 287 MB (vreo 96 MB pe lună) | **160 MB** (vreo 53 MB pe lună) |
| Cronologia cu `ab`, `device`, `source` | 48,3 MB (citește tot tabelul) | **0,79 MB** |
| Top rute pe 30 de zile | 9,6 MB (din JSON) | **0,41 MB** |
| Funnel, cifre zilnice, A/B (Q1, Q2, Q4, Q5) | 0,36–6,85 MB | la fel |

Ce s-a schimbat:
1. **ZSTD(1) pentru tot tabelul** (`default_compression_codec`). Ajunge și în proiecție, unde codec-urile puse pe coloane nu ajung.
2. **`props` fără contextul sesiunii:** URL-ul de intrare, referrer-ul, user agent-ul, ecranul, limba și fusul orar vin o dată pe sesiune (pe evenimentul `session_started`), nu pe fiecare eveniment. Cu același codec, `props` scade cu 61%.
3. **`page` și `campaign` sunt `LowCardinality`:** −77% fiecare.
4. **`lag_ms` în loc de `received_at`:** −43% cu același codec. `received_at` rămâne, calculat din `ts` și `lag_ms`.
5. **Ruta are coloane:** `route_from`, `route_to`, `cabin`, `passengers`.
6. **Proiecția are toate coloanele mici,** deci cronologia nu mai citește tot tabelul când cere `ab` sau `device`.
7. **Trei setări noi:** `ttl_only_drop_parts`, `non_replicated_deduplication_window`, `lightweight_mutation_projection_mode`.
8. **`event_id` și `session_id` sunt UUIDv7:** −5% și −6% cu același codec.

## Ce a propus colegul și ce am măsurat

| # | Propunerea | Ce am măsurat (90 de zile, comprimat) | Decizia |
|---|---|---|---|
| 1 | `DoubleDelta` + `ZSTD` pe `ts` și `received_at`, „−60–80%” | `ts`: LZ4 12,4 MB · ZSTD(1) 8,2 · Delta + ZSTD(1) 8,0 · **DoubleDelta + ZSTD(1) 9,4**. DoubleDelta iese cu 14% *mai mare* decât ZSTD(1) simplu. Pe disc rândurile stau în ordinea cheii (eveniment, zi, vizitator), nu a timpului, deci `ts` nu crește de la un rând la următorul. Chiar și în ordinea sosirii, DoubleDelta pierde (6,2 MB față de 4,1 cu Delta), pentru că evenimentele vin la intervale neregulate. DoubleDelta e făcut pentru măsurători la interval fix. | **Nu.** Câștigul real e ZSTD(1) în locul LZ4 (−34%). Pe `ts` nu punem un codec special (Delta ar mai da doar 3%). `received_at` devine `lag_ms`: 4,8 MB în loc de 8,4. |
| 2 | `country` ca `FixedString(2)` | `LowCardinality(String)` 0,78 MB · `FixedString(2)` 1,01 MB (+30%) · `LowCardinality(FixedString(2))` 0,78 MB. Plus o capcană: o țară necunoscută iese `"\u0000\u0000"` în JSON. | **Rămâne `LowCardinality(String)`.** |
| 3 | Mai multe coloane în proiecție (`ab`, `device`, `source`, `props`) | Avea dreptate. Cu proiecția v1, o cronologie care cere `ab`, `device` și `source` citește tot tabelul, fără nicio eroare: 41,5 MB în loc de 0,79. Cu toate cele 18 coloane mici, proiecția crește de la 16,6 la 19,7 MB. Cu `props`, ajunge la 57,4 MB. | **Da pentru toate coloanele mici, nu pentru `props`.** Plus o gardă: cu `force_optimize_projection_name = 'by_visitor'`, întrebarea dă eroare în loc să citească tot în tăcere. |
| 4 | `bloom_filter` pe `ab` | Testele A/B împart vizitatorii 50/50, deci fiecare variantă e în fiecare granulă: 270 din 270 citite, cu sau fără index. Indexul sare ceva doar la o variantă de 0,01% (109 din 270). Citirea A/B obișnuită citește oricum 5 granule, prin cheie. Pentru contrast, pe `event_id` (un ac în carul cu fân) citește 3 granule în loc de 270, cu un index de 2,75 MB. | **Nu pe `ab`.** Nici pe `event_id` deocamdată; îl adăugăm când căutăm evenimente după id (`ADD INDEX` merge și mai târziu). |
| 5 | `ttl_only_drop_parts = 1` | Avea dreptate. Fără ea, luna care trece pragul de 13 luni e rescrisă: aici, din 733.333 de rânduri rămân 547.520. Iar ClickHouse repetă rescrierea la fiecare trecere TTL (la 4 ore), cât timp luna trece pragul. Cu ea, luna rămâne întreagă până expiră toată, apoi pleacă dintr-odată. Datele stau 13–14 luni. | **Da.** |

Măsurătorile au scos și trei lucruri care nu erau în listă:
- **Dublurile la reîncercare:** pe un `MergeTree` simplu, `insert_deduplication_token` nu face nimic, pentru că `non_replicated_deduplication_window` e 0 implicit. Politica din partea 1 n-ar fi oprit nicio dublură (secțiunea 2.1).
- **Ștergerea unui vizitator:** pe un tabel cu proiecție, `DELETE` e refuzat implicit (`lightweight_mutation_projection_mode = throw`). Pe v1, o cerere de ștergere a datelor ar fi dat eroare (secțiunea 2.3).
- **Cache-ul de condiții:** cifrele de citire din partea 1 erau măsurate cu el cald. Sunt corectate mai jos, în partea 1.

## 2.1. Bucățile și fuziunile (`system.parts`)

Ritmul de azi e de 0,28 evenimente pe secundă, adică vreo 1.019 pe oră. Am luat o oră (1 decembrie, 14–15) și am inserat-o cum ar face-o motorul, în loturi după ora sosirii:

| Lot la | `INSERT` pe zi | Rânduri pe `INSERT` | Bucăți noi pe oră | Pe disc, înainte de fuziune | După fuziune |
|---|---|---|---|---|---|
| 5 s (partea 1) | 14.592 | 1,7 | 614 | 3,13 MB | 0,08 MB, de 39 de ori mai puțin |
| **30 s** | 2.880 | 8,5 | 126 | 0,77 MB | 0,08 MB, de 10 ori mai puțin |
| 60 s | 1.440 | 17 | 66 | 0,47 MB | 0,08 MB, de 6 ori mai puțin |

- **Fuziunile țin pasul.** Cu fuziunile pornite, după 608 inserări la 5 s erau 4 bucăți active. La ritmul nostru, „Too many parts” nu e un risc; costul e doar scrisul repetat pe disc.
- **O bucată în plus apare când un lot atinge două luni.** Se întâmplă când lotul are un eveniment întârziat din luna trecută (6 din 608 loturi) sau trece de miezul nopții la capăt de lună (34 de rânduri, 2 bucăți).
- **Banda „rest”:** un `INSERT` la **30 de secunde** sau la 5.000 de rânduri. Starea în timp real stă în Redis, deci tablourile din ClickHouse pot întârzia 30 de secunde.
- **Banda „bani”** (vreo 400 de evenimente pe zi): un `INSERT` **sincron** pe eveniment, imediat, cu `insert_deduplication_token = event_id`. Nu mai e nevoie de `async_insert`: la ritmul nostru n-are ce grupa, iar în chDB nu se poate testa.

**Reîncercările:** același lot trimis de mai multe ori.

| Pasul | Implicit (`non_replicated_deduplication_window = 0`) | v2 (`= 1000`) |
|---|---|---|
| un lot de 100 de rânduri, token `b-42` | 100 | 100 |
| același lot, același token | **200** | 100 |
| alte 7 rânduri, fără token | 207 | 107 |
| aceleași 7 rânduri, fără token | **214** | 107 |
| alte 7 rânduri, cu vechiul token `b-42` | 221 | **112** |

- **Fără fereastră, fiecare reîncercare dublează lotul, chiar și cu token.** Tokenul contează doar dacă tabelul ține minte inserările (`non_replicated_deduplication_window`).
- **Un token refolosit pentru alte rânduri le aruncă pe tăcute.** Aici a aruncat 2 din 7: un lot cu rânduri din două luni se împarte în două blocuri, fiecare cu tokenul lui.
- **Regula:**
  - tokenul unui lot e hash-ul `event_id`-urilor din el;
  - o reîncercare retrimite exact aceleași rânduri;
  - un lot nou are alt token.

  Fereastra de 1.000 de inserări acoperă vreo 7 ore la ritmul nostru (vreo 3.300 de `INSERT` pe zi).

## 2.2. Cheia de sortare: ce poate sări indexul

Pe v2, din 274 de granule:

| Filtrul | Granule citite | Citit |
|---|---|---|
| site + eveniment + 7 zile | 1 | 0,12 MB |
| site + eveniment, 90 de zile | 5 | 0,65 MB |
| eveniment fără site, 90 de zile | 13 | 0,97 MB |
| click-urile după poziție (`pos`), 30 de zile | 20 | 1,8 MB |
| toate evenimentele, 7 zile | 22 | 4,1 MB |
| `props` la cererile unui vizitator (site + eveniment + vizitator) | 5 | 1,3 MB |
| `visitor_id` + `session_id` | 4, prin proiecție | 1,1 MB |
| doar `session_id` | **274** (tot) | 35,4 MB |
| doar `source = 'bing'`, 90 de zile | **274** (tot) | 37,4 MB |

- **Indexul ajută și dincolo de prefix, uneori.** Cursul spune că ajută doar pe prefixul cheii. Când coloanele dinaintea filtrului au puține valori (site 2, eveniment vreo 56), ClickHouse le încearcă pe rând (*generic exclusion search*). De aceea „fără site” citește 13 granule, nu 274.
- **`session_id` singur citește tot.** Regula: orice întrebare despre o sesiune dă și `visitor_id`, care e în cookie și pe conversație.
- **`source` sau `campaign` singure citesc tot:** 37 MB în 20 ms pe 90 de zile. Acum e acceptabil. Dacă ajunge întrebare de panou, intră în Modulul 4 (vederi materializate).

**Proiecția** (punctul 3 al colegului), cu ZSTD(1) pe tot tabelul:

| Proiecția | Mărimea | Cronologia: `ts, event, page, pos` | plus `ab, device, source` | plus `props` |
|---|---|---|---|---|
| v1: 7 coloane | 16,6 MB | 0,66 MB | 41,5 MB (tot tabelul) | 57,6 MB (tot tabelul) |
| **v2: 18 coloane** | 19,7 MB | 0,66 MB | **0,79 MB** | 56,6 MB (tot tabelul) |
| v2 plus `props` | 57,4 MB | 0,66 MB | 0,79 MB | 1,45 MB |

`props`-urile unui vizitator se cer rar. Când știm evenimentul, le citim prin cheia principală: 1,3 MB.

**Garda:** întrebările motorului pentru cronologie rulează cu `SETTINGS force_optimize_projection_name = 'by_visitor'`. Dacă cineva adaugă o coloană care nu e în proiecție, ClickHouse refuză întrebarea: `Projection by_visitor is specified in setting force_optimize_projection_name but not used`. Fără gardă, aceeași întrebare citește tot tabelul, fără niciun semn.

## 2.3. Partițiile

**Ce taie filtrul de timp** (datele au 4 luni):

| Filtrul | Luni citite | Citit | Timp |
|---|---|---|---|
| ultimele 7 zile (`ts >= …`) | 1 | 4,1 MB | 11 ms |
| ultimele 30 de zile | 2 | 20,7 MB | 28 ms |
| o lună, după cheia de partiție (`toYYYYMM(ts) = 202611`) | 1 | 17,6 MB | 23 ms |
| o lună, după dată (`toDate(ts)` între două zile) | 1 | 17,6 MB | 27 ms |
| o lună, ca text (`formatDateTime(ts, '%Y-%m') = '2026-11'`) | **4** | 29,3 MB | 64 ms |

**Regula:** filtrele de timp se scriu pe `ts` sau `toDate(ts)`, niciodată pe text.

**Cum pleacă o lună întreagă:**

| | Timp | Rânduri pe disc după |
|---|---|---|
| `ALTER TABLE … DROP PARTITION 202609` | 0,13 s | 1,66 milioane |
| `DELETE FROM … WHERE ts < '2026-10-01'` | 0,11 s | **2,2 milioane**: rândurile sunt doar ascunse până la o fuziune |
| `ALTER TABLE … DELETE WHERE ts < '2026-10-01'` | 0,02 s | 1,66 milioane |

**TTL-ul** (punctul 5 al colegului). Am pus două luni: octombrie 2025, trecută toată de 13 luni, și noiembrie 2025, trecută pe jumătate (la data rulării, 8 decembrie 2026):

| | Octombrie 2025 | Noiembrie 2025 |
|---|---|---|
| `ttl_only_drop_parts = 0` | ștearsă | **rescrisă:** din 733.333 de rânduri rămân 547.520; se repetă la fiecare trecere TTL (la 4 ore) |
| `ttl_only_drop_parts = 1` (v2) | ștearsă | neatinsă până expiră toată |

**Ceasurile greșite din browser:**
- un eveniment din 1970 își face partiția `197001` și **dispare la prima fuziune**, fără urmă (TTL-ul l-a expirat deja);
- unul din 2099 își face partiția `209912` și rămâne acolo pentru totdeauna;
- un lot cu evenimente din peste 100 de luni e **refuzat întreg** (`Too many partitions for single INSERT block`).

**Regula pentru motor:** un `ts` în afara intervalului [sosirea − 7 zile, sosirea + 5 minute] devine ora sosirii. Evenimentul e marcat (`ts_fixed` în `props`) și numărat în `/health`.

**Ștergerea unui vizitator** (o cerere de ștergere a datelor):
- **Pe v1:** `DELETE` e refuzat: `DELETE query is not allowed for table … because it has projections`.
- **Pe v2, `DELETE FROM events WHERE visitor_id = …`:** merge în 0,65 s, dar rândurile doar se ascund. Pe disc rămân 2,2 milioane, până la o fuziune.
- **Pe v2, `ALTER TABLE events DELETE WHERE visitor_id = … SETTINGS mutations_sync = 2`:** 1,4 s. Rândurile pleacă de pe disc, inclusiv cele ascunse înainte.

Pentru o cerere de ștergere folosim varianta cu `ALTER TABLE`.

## 2.4. Tipurile și codec-urile

Fiecare variantă e o coloană în același tabel, sortat ca `events`. Mărimile sunt comprimate, pe 90 de zile, în MB:

| Coloana | Variantele | Alegerea |
|---|---|---|
| `ts` | LZ4 12,4 · ZSTD(1) 8,2 · Delta+ZSTD(1) 8,0 · T64+ZSTD(1) 8,1 · DoubleDelta+ZSTD(1) 9,4 · DoubleDelta 10,0 | ZSTD(1) |
| `received_at` | LZ4 12,5 · ZSTD(1) 8,4 · Delta+ZSTD(1) 9,4 · DoubleDelta+ZSTD(1) 9,6 | înlocuit de `lag_ms` |
| `lag_ms` (Int32) | LZ4 7,0 · ZSTD(1) 4,8 · T64+ZSTD(1) 4,3 | ZSTD(1) |
| `event_id` | UUIDv4 35,3 · v4+ZSTD(1) 35,2 · UUIDv7+ZSTD(1) 33,3 | UUIDv7 |
| `session_id` | v4 25,5 · v4+ZSTD(1) 23,5 · v7+ZSTD(1) 22,1 | UUIDv7 |
| `visitor_id` | UUID 24,9 · UUID+ZSTD(1) 22,9 · ca text 53,4 | UUID |
| `country` | LowCardinality 0,78 · FixedString(2) 1,01 · LowCardinality(FixedString(2)) 0,78 | LowCardinality |
| `page` (854 de valori) | String 17,5 · LowCardinality 4,1 | LowCardinality |
| `campaign` | String 8,2 · LowCardinality 1,9 | LowCardinality |
| `props`, forma v1 | LZ4 178,5 · ZSTD(1) 100,6 · ZSTD(3) 103,5 · ZSTD(6) 92,2 | — |
| `props`, forma v2 | ZSTD(1) 38,9 · ZSTD(3) 39,6 · ZSTD(6) 37,5 | ZSTD(1) |
| ruta (4 coloane) | 0,4 în total | coloane |

- **Ordinea pe disc decide codec-ul,** nu tipul coloanei. Același `ts`, așezat în ordinea sosirii: LZ4 11,0 · ZSTD(1) 4,8 · Delta 4,1 · DoubleDelta+ZSTD(1) 6,2.
- **ZSTD(3) nu bate ZSTD(1) pe `props`,** iar ZSTD(6) câștigă doar 3%. Un singur codec pe tot tabelul e mai simplu și nu pierde nimic care să conteze.
- **Proiecția ignoră codec-urile puse pe coloane.** Cu oricare dintre cele cinci variante, `ts` din proiecție are 11,4 MB. Codec-ul implicit al tabelului ajunge însă în proiecție: `ts` scade la 5,5 MB, iar `session_id` de la 4,2 la 3,3 MB.
- **O cheie din JSON față de o coloană:** top rute pe 30 de zile citește 9,6 MB din `props` și 0,41 MB din `route_from` și `route_to`, cu același răspuns.

**Schimbarea unui tip după ce avem date:**

| | Timp (2,2 milioane de rânduri) | Bucăți rescrise |
|---|---|---|
| `MODIFY COLUMN` (alt tip) | 0,11 s | toate 4 |
| `ADD COLUMN … DEFAULT …` | 0,02 s | niciuna |
| `MATERIALIZE COLUMN` (umple coloana nouă) | 0,28 s | toate 4 |

Timpul unei rescrieri crește odată cu datele, pentru că atinge toate bucățile. **Regula:** tipurile se fixează înainte de primul `INSERT`. O coloană nouă, de exemplu o cheie mutată din `props`, se poate adăuga oricând.

## Regulile pentru motor (din partea 2)

1. **Banda „rest”:** un `INSERT` la 30 s sau la 5.000 de rânduri. Tokenul e hash-ul `event_id`-urilor din lot; o reîncercare retrimite exact aceleași rânduri.
2. **Banda „bani”:** un `INSERT` sincron pe eveniment, imediat, cu `insert_deduplication_token = event_id`.
3. **Ceasul:** un `ts` în afara [sosirea − 7 zile, sosirea + 5 min] devine sosirea, marcat și numărat în `/health`.
4. **Contextul sesiunii** vine o singură dată, pe `session_started`.
5. **Cronologia:** întrebările dau `visitor_id` și rulează cu `force_optimize_projection_name = 'by_visitor'`.
6. **Filtrele de timp** se scriu pe `ts` sau `toDate(ts)`.
7. **Ștergerea unui vizitator:** `ALTER TABLE events DELETE WHERE visitor_id = … SETTINGS mutations_sync = 2`.
8. **Serverul:** ClickHouse 26.x. Un server mai vechi, care nu știe o setare din tabel, refuză `CREATE TABLE`.

## Ce urmează

Modulul 3: agregate, cuantile și tablouri. Pe v2 asta înseamnă funnel-urile și citirea A/B: expuneri, conversii, intervale.

---

# Partea 1: tabelul events v1 (Modulul 1)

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

  Partea 2 a lucrat pe ele: vezi secțiunea 2.4.

## 1.3. Inserarea: loturi, nu rânduri

| | Bucăți create | Timp |
|---|---|---|
| 500 × `INSERT` de câte un rând | **500** | 6,2 s |
| 1 × `INSERT` de 500 de rânduri | **1** | 0,013 s |

Fiecare `INSERT` face o bucată nouă pe disc, iar bucățile se unesc după aceea, în fundal. Cu un `INSERT` pe fiecare eveniment, ClickHouse ar ajunge să refuze inserările („Too many parts”).

> **Înlocuit în partea 2** (secțiunea 2.1): lotul „rest” e la 30 de secunde, banda „bani” face un `INSERT` sincron pe eveniment, fără `async_insert`, iar tokenul de reîncercare are nevoie de `non_replicated_deduplication_window` pe tabel. Mai jos e politica așa cum a fost decisă în partea 1.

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
