# ClickHouse pentru bbc-engine

Depozitul de evenimente al motorului, construit pe cursul „ClickHouse за вечер”, aplicat pe datele noastre. Fiecare modul din curs e o parte aici, cu un prototip care măsoară totul.

**Stare:** serverul e descris în `server/` și rulează pe Railway. `schema/001_events.sql` a fost aplicat pe 8 decembrie 2026, la primul deploy reușit al serviciului `ClickHouse` (**APPLIED: da**). Ce e aplicat acum se vede în `bbc._migrations` și în linia `bbc-clickhouse: {...}` din logul fiecărei porniri.

| Fișier | Ce e |
|---|---|
| `Dockerfile`, `server/` | Serverul: imaginea, setările, profilurile, utilizatorii, migrațiile |
| `tests/check_server.py` | Verificarea serverului din CI: migrații, drepturi, dubluri, gardă, întrebări, rânduri imperfecte, rândurile și căutările motorului, un lot într-un singur bloc, întreținerea, mutații |
| `schema/001_events.sql` | Tabelul `events` **v2**, designul de acum, cu motivul fiecărei alegeri |
| `queries/*.sql` | Întrebările pentru motor și panou, cu parametri (partea 3), exportul pentru modele (partea 5) și starea datelor (partea 6) |
| `maintenance/*.sql` | Întreținerea: ștergerea vizitatorilor, ce a rămas de la ea pe disc și starea serverului (partea 6) |
| `prototype/module6.py` | Partea 6 (Modulul 6): TTL-ul, ștergerea vizitatorilor, tabelele de sistem, starea datelor |
| `prototype/results-module6-2026-12-09.json` | Cifrele părții 6 |
| `prototype/module5.py` | Partea 5 (Modulul 5): formatele de inserare, rândurile imperfecte, schema dedusă, exportul |
| `prototype/results-module5-2026-12-08.json` | Cifrele părții 5 |
| `prototype/module4.py` | Partea 4 (Modulul 4): `PREWHERE`, indexuri și proiecții, vederi materializate, motoarele MergeTree |
| `prototype/rollup_hourly.sql` | Rezumatul pe ore (vedere materializată): design testat, **neaplicat** |
| `prototype/results-module4-2026-12-08.json` | Cifrele părții 4 |
| `prototype/module3.py` | Partea 3 (Modulul 3): numărare distinctă, pâlnii, A/B, cuantile, ordine |
| `prototype/results-module3-2026-12-08.json` | Cifrele părții 3 |
| `prototype/module2.py` | Partea 2 (Modulul 2): bucăți, cheia de sortare, partiții, tipuri |
| `prototype/results-module2-2026-12-08.json` | Cifrele părții 2 |
| `prototype/module1.py` | Partea 1 (Modulul 1): rânduri și coloane, cheia de sortare, inserarea |
| `prototype/results-2026-12-08.json` | Cifrele părții 1 |
| `prototype/events_v1.sql` | `events` v1, înghețat, cum l-a măsurat partea 1 |

Rularea, fără server: `pip install chdb && python -I prototype/module6.py` (sau `module4.py`, `module3.py`, `module2.py`, `module1.py`). Partea 5 cere în plus `pyarrow` și `pandas`, iar partea 6 `numpy` și `pyarrow`. Prototipul folosește ClickHouse 26.11, încorporat prin chDB, într-un director temporar. Partea 6 durează vreo 3 minute, partea 5 vreo 25, partea 4 vreo 30, partea 3 vreo 16, partea 2 vreo 3 minute.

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

# Partea 6: întreținerea (Modulul 6)

Modulul 6 e despre ce cere tabelul după ce primește date: cum pleacă rândurile vechi (TTL-ul), cum se șterge un vizitator, ce arată tabelele de sistem și cum afli dimineața că un eveniment a tăcut.

Datele sunt cele din părțile 3–5: 2,4 milioane de evenimente din 160.000 de sesiuni, volumul de azi, cu răspuns cunoscut. Numerele sunt din `prototype/module6.py` (`results-module6-2026-12-09.json`), care rulează în vreo 3,5 minute. chDB n-are `system.query_log` și `system.part_log`. Pe acelea le verifică CI, pe imaginea serverului (`check_maintenance` din `tests/check_server.py`).

## Pe scurt

1. **TTL-ul scoate o lună întreagă, nu rânduri.** Cu `ttl_only_drop_parts = 1`, setarea tabelului, o bucată pleacă abia când și cel mai nou rând al ei are 13 luni. Un rând trăiește deci între 13 și 14 luni.
2. **O ștergere rescrie tot ce atinge.** Pentru un vizitator cu rânduri în 4 luni, `ALTER … DELETE` a rescris toate cele 4 bucăți: 167,6 MB scriși pentru 148 de rânduri. Zece vizitatori deodată costă cât unul; unul câte unul, de zece ori mai mult. Cererile se strâng și se șterg o dată pe zi.
3. **Când `ALTER`-ul se întoarce, nicio întrebare nu mai vede rândurile, dar discul le mai ține câteva minute.** Bucățile înlocuite rămân pe disc până le șterge serverul, la 8–13 minute după. `maintenance/erased_parts_left.sql` spune când au plecat.
4. **`DELETE`-ul ușor nu e o ștergere.** Ascunde rândurile imediat, dar le lasă pe disc până când bucata fuzionează din nou.
5. **Tabelele de sistem arată unde e spațiul:** `props` ține 45% din bytes, iar `event_id` 26%, pentru că un UUID aleator nu se comprimă. Un eveniment ocupă 70 de bytes pe disc.
6. **Starea datelor se judecă pe sesiuni, nu pe evenimente.** Numărată pe evenimente, o zi variază de până la 14 ori mai mult decât prin întâmplare, pentru că o sesiune trimite multe click-uri. `queries/data_health.sql` numără sesiuni. A găsit toate cele cinci defecte puse, inclusiv tăcerea reală a lui `chat_channel_given` din 26 noiembrie, și n-a semnalat nimic în 28 de zile curate. Pe zile simulate, și cu câteva sesiuni foarte grele, semnalează o zi curată sub o dată la 10.000.

## 6.1. TTL-ul

Tabelul e partiționat pe lună, cu `TTL toDateTime(ts) + INTERVAL 13 MONTH DELETE` și `ttl_only_drop_parts = 1`. Am pus câte vreo 20.000 de rânduri în cinci luni în două copii ale tabelului: una cum e tabelul, una cu `ttl_only_drop_parts = 0`. Apoi am lăsat fuziunile de fundal să lucreze. La rulare, pragul de 13 luni era 9 noiembrie 2025, ora 07:33.

| Luna | Rânduri | Peste 13 luni | Tabelul (`ttl_only_drop_parts = 1`) | Cu `ttl_only_drop_parts = 0` |
|---|---|---|---|---|
| septembrie 2025 | 20.064 | toate | bucata ștearsă întreagă | ștearsă |
| octombrie 2025 | 20.002 | toate | ștearsă întreagă | ștearsă |
| noiembrie 2025 | 19.947 | 5.543 | **păstrată întreagă, cu cele 5.543** | rescrisă: 14.404 rânduri |
| decembrie 2025 | 20.124 | 0 | păstrată | păstrată |
| noiembrie 2026 | 19.842 | 0 | păstrată | păstrată |

- **Bucata din noiembrie 2025 pleacă pe 30 decembrie 2026,** când și ultimul ei rând are 13 luni (`delete_ttl_info_max` din `system.parts`). Până atunci, primul ei rând ajunge la aproape 14 luni.
- **O fuziune care rescrie bucata oricum scoate rândurile expirate, oricare ar fi setarea.** După `OPTIMIZE … FINAL`, noiembrie 2025 are 14.404 rânduri și în tabel. O lună veche nu mai primește rânduri noi, deci în viață asta se întâmplă rar.
- **Serverul se uită la TTL-ul unei partiții cel mult o dată la 4 ore** (`merge_with_ttl_timeout = 14400`). Prototipul a pus 1 secundă pe copii, ca să nu aștepte.
- **Cum rulează prototipul acum.** Corpusul cursului (septembrie–decembrie 2026, fix) nu mai are TTL: o fuziune i-ar șterge lunile de îndată ce au 13 luni, înainte ca lecțiile să le citească. Copiile pentru retenție își pun singure TTL-ul din schemă. Lecția socotește un rând expirat după regula TTL-ului însuși: `toDateTime(ts) + INTERVAL 13 MONTH` a ajuns la `now()` (chDB arată că o fuziune din chiar secunda aceea ia rândul). `ts < now() - INTERVAL 13 MONTH` nu spune același lucru la capăt de lună: pe 31 decembrie ar ține jumătate din noiembrie 2025 drept neexpirată, deși TTL-ul a luat-o toată pe 30. În luna pragului, fiecare rând primește întâi clipa în care îl ia TTL-ul, iar `ts` e clipa aceea minus 13 luni: jumătate între începutul lunii curente și acum, deci expirate, și jumătate de la 70 de secunde după `INSERT` până la ultima clipă a lunii pragului, deci încă acolo la capătul lecției. Așa luna e pe jumătate expirată și pe 1 la 00:00:00 (CodeRabbit #321). În ultimele 80 de secunde ale unei luni, lecția așteaptă luna următoare. Când TTL-ul a luat deja toată luna pragului (pe 31 după o lună de 30 de zile, pe 29–31 martie după un februarie de 28), nicio lună nu poate fi pe jumătate expirată: lecția o spune și verifică, în locul celor două verificări ale lunii pe jumătate, că nicio copie nu păstrează un rând expirat. O verificare în plus trece plasarea prin 14 momente de la marginile calendarului. Cifrele din tabel sunt ale rulării din 9 decembrie 2026, cu rândurile răspândite pe toată luna.

**De ce rămâne `ttl_only_drop_parts = 1`:** o bucată ștearsă întreagă nu cere nicio scriere. Cu 0, bucata unei luni ar fi rescrisă cât timp rândurile ei expiră, cel mult o dată la 4 ore. Prețul e o lună în plus de păstrare, deci politica spune „13–14 luni”. TTL-ul nu e o ștergere la cerere; pentru asta e 6.2.

## 6.2. Ștergerea unui vizitator

`maintenance/erase_visitors.sql` rulează, ca `bbc_admin`, `ALTER TABLE bbc.events DELETE WHERE visitor_id IN {visitors:Array(UUID)}` cu `mutations_sync = 2`. Întrebarea se întoarce abia când mutația s-a terminat; din clipa aceea, nicio întrebare nu mai vede rândurile. De pe disc pleacă mai târziu.

**Întâi motorul.** Motorul poate ține încă rânduri ale vizitatorului: în buffer până la lotul următor, într-un lot pe care ClickHouse nu l-a luat și pe care îl reîncearcă, ori într-o cerere încă în lucru (una are cel mult 60 de secunde pentru evenimentele ei „bani”, plus un răspuns). Un asemenea rând scris după `DELETE` l-ar aduce înapoi pe vizitator. De aceea ștergerea își notează începutul, T, și așteaptă motorul. `/health` dă în `rest.oldest_waiting_ms` clipa în care motorul a primit cel mai vechi rând pe care îl mai ține (`null` când nu ține niciunul). `erase_visitors.sql` rulează când acesta e `null` sau după T, și la cel puțin două minute după T. Din clipa aceea, orice rând primit înainte de T e în tabel, iar `DELETE`-ul îl ia. Cât motorul nu poate scrie (ClickHouse îi refuză `INSERT`-urile), ștergerea așteaptă: un `DELETE` dat înainte ar fi anulat de rândurile pe care le ține. Un rând trimis de pagină după T e o cerere nouă: poartă vizitatorul doar cu consimțământul cu care vine, iar retragerea consimțământului, în browser, îl ia de pe rânduri.

Am șters vizitatori cu rânduri în toate cele 4 luni ale datelor, cazul cel mai scump. Fiecare test a rulat pe o copie a tabelului: 2.402.158 de rânduri, 168 MB, o bucată pe lună.

| Cum | Timp | Bucăți | Scris | Rândurile, după |
|---|---|---|---|---|
| `ALTER … DELETE`, un vizitator (148 de rânduri) | 1,32 s | 4 din 4 rescrise | 167,6 MB | 0 în tabel și prin proiecție; pe disc, în bucățile înlocuite, încă 25 s |
| `DELETE` ușor, un vizitator (137 de rânduri) | 0,57 s | 4 marcate | — | 0 în tabel și prin proiecție, **dar toate încă în bucățile active** |
| … după o fuziune (`OPTIMIZE … FINAL`) | 1,7 s | | | scoase din bucățile active; bucățile vechi pleacă de pe disc ca după `ALTER` |
| `ALTER … DELETE`, zece vizitatori, unul câte unul | 14,4 s | 40 rescrise | 1,68 GB | 0 |
| `ALTER … DELETE`, zece vizitatori deodată | 1,39 s | 4 rescrise | 167,6 MB | 0 |

- **O mutație rescrie, cu toate coloanele, fiecare bucată în care e vizitatorul:** câte una pe lună de-a lui. Aici a însemnat tot tabelul, pentru 148 de rânduri.
- **Zece deodată costă cât unul.** Cererile de ștergere se strâng și se rulează o dată pe zi, cu toată lista.
- **Rândurile pleacă de pe disc abia când serverul șterge bucățile înlocuite.** Imediat după `ALTER`, toate bucățile de dinainte erau încă pe disc, inactive: 13 bucăți cu 4,8 milioane de rânduri (cele 4 înlocuite, plus resturile fuziunilor de la copierea tabelului). chDB nu ține deloc bucățile vechi (`old_parts_lifetime = 0`) și le-a șters după 25 s, la prima curățenie. O curățenie venită chiar între `ALTER` și citirea de imediat după le-ar fi luat înainte, iar verificarea ar fi picat fără nicio greșeală. De aceea prototipul pune acum pe copia aceasta `old_parts_lifetime = 20` (CodeRabbit #321). La rularea de verificare din 10 decembrie, toate 13 erau încă acolo imediat după, iar chDB le-a șters după 30 s; toate cele 45 de verificări au trecut. Serverul așteaptă `old_parts_lifetime` (480 s), apoi următoarea curățenie (la 30 s–5 min), deci 8–13 minute, și mai mult cât timp o întrebare încă citește o bucată veche.
- **`maintenance/erased_parts_left.sql` numără, cu numele lor, bucățile prin care ștergerea n-a trecut încă și care sunt pe disc.** Sunt cele cu `data_version` sub numărul de bloc luat de ștergere, oricând au fost scrise. 0 înseamnă că rândurile șterse au plecat și de pe disc.
- **Fără nicio ștergere în `system.mutations`, fișierul dă eroare, nu 0.** Serverul ține doar ultimele 100 de mutații terminate (`finished_mutations_to_keep`). După încă 100, intrarea ștergerii dispare, și odată cu ea numărul de bloc cu care se compară, iar o bucată înlocuită poate fi încă pe disc.
- **Drept ștergere contează doar mutația pe care o trimite `erase_visitors.sql`:** un `DELETE` a cărui condiție începe cu coloana `visitor_id` (`system.mutations` o ține ca `(DELETE WHERE visitor_id IN …)`). Un `UPDATE` care numește `visitor_id` în `WHERE`, sau un `DELETE` după altă coloană, nu-i ține locul. Găsit în review: înainte, orice mutație care pomenea `visitor_id` trecea drept ștergere, iar fișierul răspundea 0 după numărul ei de bloc (reprodus pe schema noastră, cu un `UPDATE`). O ștergere scrisă altfel, de mână, nu e găsită nici ea, iar fișierul dă atunci eroare, ca fără niciuna.
- **O mutație începută înaintea ștergerii poate scrie bucăți după ea.** Prototipul a rulat cazul: o mutație încetinită (un `UPDATE` care numește și el `visitor_id`, deci și cazul de mai sus) încă lucra când a plecat ștergerea și a scris 3 bucăți după aceea, iar ștergerea le-a înlocuit și pe ele. Fișierul le-a numărat pe toate 6; un filtru după ora bucății le-ar fi ratat pe cele 3.
- **`DELETE`-ul ușor nu e o ștergere.** Rândurile nu se mai văd, dar rămân în bucățile active până când bucata fuzionează din nou.
- **Dovada, după ștergere:** 0 rânduri la cele două întrebări din fișier, din tabel și din proiecția `by_visitor`. Proiecția e citită direct, cu `mergeTreeProjection`, nu cu `force_optimize_projection_name`. Setarea aceea pică atunci când ClickHouse alege tabelul, ceea ce face pe un tabel mic și după ce rândurile au plecat („the read selects no parts”), deci putea da eroare tocmai când ștergerea reușise. A ieșit la iveală când CI-ul a rulat verificarea de două ori pe același server. Apoi, după un sfert de oră, 0 bucăți la `erased_parts_left.sql`.
  - Prototipul (`gone()` din `module6.py`) citește proiecția la fel. Înainte de fiecare ștergere verifică întâi că ea ține toate rândurile vizitatorilor: citită direct, o proiecție fără ele ar da tot 0. Cifrele din tabelul de mai sus sunt din rularea de dimineață, când prototipul o citea încă prin setare (atunci n-a picat).
- **CI rulează fișierul pe imaginea serverului.** Șterge un vizitator cu rânduri în două luni și păstrează altul. Apoi găsește mutația terminată în `system.mutations`, bucățile rescrise în `system.part_log` și `ALTER`-ul în `system.query_log`. Imediat după, `erased_parts_left.sql` listează fiecare bucată pe care `part_log` spune că ștergerea a înlocuit-o. Pe o copie goală a tabelului, deci fără nicio ștergere, același fișier trebuie să dea eroarea lui de trei ori: fără nicio mutație, după un `UPDATE` care numește `visitor_id` și după un `DELETE` după altă coloană. Copia ține verificarea rulabilă din nou pe același server, unde `system.mutations` păstrează ștergerea rulării dinainte.
- Toate cele 15 mutații din prototip s-au terminat; niciuna n-a eșuat.

## 6.3. Tabelele de sistem

chDB are `system.parts`, `parts_columns`, `mutations`, `disks`, `merges` și `merge_tree_settings`. Serverul are în plus `query_log` și `part_log`, păstrate 30 de zile.

**Unde e spațiul** (`system.parts_columns`):

| Coloana | Comprimat | Din total | Raport de compresie |
|---|---|---|---|
| `props` | 66,4 MB | 44,6% | 4,8 |
| `event_id` | 38,4 MB | 25,8% | 1,0 |
| `session_id` | 11,4 MB | 7,6% | 3,4 |
| `visitor_id` | 10,7 MB | 7,2% | 3,6 |
| `ts` | 8,8 MB | 5,9% | 2,2 |
| `lag_ms` | 5,2 MB | 3,5% | 1,8 |

- Coloanele au 523 MB necomprimate și 149 MB comprimate (de 3,5 ori mai puțin). Cu proiecția și indexurile, tabelul ocupă pe disc 167,7 MB, adică 70 de bytes pe eveniment.
- `event_id` e un UUID aleator, deci nu se comprimă deloc. `session_id` și `visitor_id` se repetă în rândurile vecine și se comprimă de 3,4–3,6 ori.

**Limitele pentru inserări** (valorile implicite din 26.11, în `system.merge_tree_settings`):
- o partiție cu peste 1.000 de bucăți încetinește inserările (`parts_to_delay_insert`), iar peste 3.000 le refuză (`parts_to_throw_insert`);
- motorul face un lot la 30 de secunde, adică 2.880 de bucăți pe zi, iar fuziunile le țin la câteva. După `OPTIMIZE … FINAL` rămâne o bucată pe lună.

**`maintenance/server_health.sql`,** rulat ca `bbc_admin`, dă starea serverului: un rând pe verificare, cu „ok” sau „look”.

| Verificarea | Limita | De ce |
|---|---|---|
| `parts_in_a_partition` | sub 300 | inserările încetinesc de la 1.000 |
| `mutations_running_over_1h` | 0 | o ștergere care nu s-a terminat |
| `mutations_failing` | 0 | o mutație care eșuează; motivul e în `latest_fail_reason` |
| `disk_free_share` | cel puțin 20% | spațiul liber pe volumul de date |
| `engine_inserts_failed` | 0 | rânduri care n-au intrat (le numără și `/health`-ul motorului) |
| `queries_over_10s` | 0 | panoul le așteaptă (partea 4) |
| `oldest_row_months` | cel mult 14 | TTL-ul păstrează 13–14 luni (6.1) |

CI îl rulează pe imaginea serverului. Cele trei `INSERT`-uri ale motorului refuzate în `check_input` apar acolo ca `engine_inserts_failed`, cu „look”.

## 6.4. Starea datelor: a tăcut vreun eveniment?

`queries/data_health.sql` răspunde dimineața, pentru ziua de ieri, la o întrebare: a venit fiecare eveniment cum vine de obicei? Pornește de la un incident real: `chat_channel_given`, eticheta apelului, a tăcut din 26 noiembrie 2026 și n-a observat nimeni.

**De ce sesiuni, nu evenimente.** Pe 28 de zile curate, am împărțit variația zilnică la medie. Dacă ziua variază doar prin întâmplare (Poisson), raportul e 1.

| Evenimentul | Sesiuni pe zi | Variație / medie | Evenimente pe zi | Variație / medie |
|---|---|---|---|---|
| `element_clicked` (bct) | 207 | 1,04 | 1.661 | 13,84 |
| `element_clicked` (bbc) | 1.481 | 0,55 | 11.766 | 4,83 |
| `field_changed` (bbc) | 396 | 0,65 | 1.974 | 4,73 |
| `field_changed` (bct) | 55 | 0,93 | 270 | 3,63 |
| `page_viewed` (bbc) | 1.571 | 0,51 | 4.715 | 1,93 |
| `chat_channel_given` (bbc) | 13,6 | 0,47 | 13,6 | 0,47 |

- **Pe evenimente,** ziua variază de 3,6–14 ori mai mult decât prin întâmplare, pentru că o sesiune trimite 1–15 click-uri și 2–8 câmpuri schimbate.
- **Pe sesiuni,** raportul e în jur de 1 sau sub (mediana pe 23 de evenimente: 0,79). Ziua variază deci cel mult cât întâmplarea, iar o limită pusă după întâmplare ține alarmele false rare.
- **Cât e întâmplarea:** un număr de sesiuni se abate de la o zi la alta cu aproximativ √număr. O diferență de peste 4 × √ din numărul mai mare e peste întâmplare.
- **Pentru `repeated` nu ajunge abaterea standard.** Câteva sesiuni foarte grele mută media mai mult decât arată ea. Cazul găsit în review: 95% din sesiuni trimit un eveniment și 5% trimit 100. Cu o limită de 4 abateri standard, 0,1% din zilele curate erau semnalate, la 20–50 de sesiuni pe zi. Limita de acum e a lui Bernstein, la 1 din 10.000. Ea ține pentru o medie și o varianță cunoscute și pentru sesiuni care nu trec de un plafon.
  - Interogarea estimează media și varianța din cele 28 de zile, așa că `repeated` cere un istoric de cel puțin 10 ori sesiunile zilei.
  - Plafonul vine tot din istoric: dublul celei mai grele sesiuni de atunci, pentru că un handler legat de două ori dublează și sesiunea cea mai grea. Fiecare sesiune a zilei se numără cel mult până la el. Așa, o sesiune foarte grea din ziua judecată nu mai poate lărgi limita, iar media o mută cel mult cât o sesiune aflată la plafon. Cazul din review: o sesiune care trimitea 1.000 ascundea o dublare a tuturor celorlalte. O dublare trece întreagă de plafon oriunde sesiunea nu trimitea, înaintea ei, mai mult decât cea mai grea din istoric.
  - Prima variantă, cu plafonul chiar la cea mai grea sesiune, tăia tocmai dublarea căutată: la 50–300 de sesiuni pe zi, o dublare se mai vedea în cel mult 16% din zile la 5 din cele 6 evenimente ale noastre. Cu dublul, 83–100%, ca înainte de plafon.
  - „1 din 10.000” e rata măsurată pe simulări, nu o demonstrație pentru orice distribuție.

**Verdictele:**

| Verdict | Când |
|---|---|
| `duplicates` | un `event_id` e scris de două ori în ziua aceea |
| `silent` | niciuna de la ultima, iar o tăcere atât de lungă vine prin întâmplare sub o dată la 10.000: sesiunile celor 29 de zile, fiecare la fel de probabilă în oricare zi, au căzut toate înaintea ei (`quiet_by_chance`) |
| `low` / `high` | sub jumătate / peste dublul sesiunilor zilei obișnuite, și peste întâmplare. Ziua obișnuită e mediana aceleiași zile a săptămânii din ultimele 4 săptămâni |
| `repeated` | sesiunea tipică l-a trimis de cel puțin 1,75 ori mai des decât în ultimele 28 de zile, și peste întâmplare (limita lui Bernstein), de la 20 de sesiuni în sus și cu un istoric de cel puțin 10 ori sesiunile zilei. „Tipică” e media geometrică, cu fiecare sesiune a zilei numărată cel mult până la plafonul din istoric, deci o sesiune foarte activă o mută cel mult cât una aflată la plafon |
| `ok` | niciuna dintre ele |

**Pe zile simulate.** Prototipul trage istorii întregi de 29 de zile, cu sesiunile fiecărei zile din Poisson, la o rată constantă. Ziua judecată, cele 4 zile din aceeași zi a săptămânii, totalul celor 28 și tăcerea de la urmă vin toate din același istoric, ca în interogare. Le judecă expresia verdictului citită din fișier: 1.000.000 de zile curate pe volum și 200.000 pentru fiecare defect. Aici se judecă numărul de sesiuni (`silent`, `low`, `high`); `repeated` are tabelul lui, mai jos.

| Sesiuni pe zi | 0,05–0,7 | 1–5 | 10 | 20 | 30 | 50 | 100 | 300 și 1.000 |
|---|---|---|---|---|---|---|---|---|
| o zi curată semnalată | 0,001–0,0065% | 0,0025–0,0059% | 0,0033% | 0,0005% | 0,0026% | 0,003% | 0,0001% | 0 |
| prima zi tăcută, găsită | 0 | 0 | 85% | 100% | 100% | 100% | 100% | 100% |
| de 3 ori mai multe sesiuni, găsite | — | 0,002–1,6% | 32% | 93% | 99,63% | 99,98% | 100% | 100% |
| o tăiere de 70%, găsită | — | 0,009–0,12% | 4,2% | 7,3% | 41% | 92% | 99,9% | 100% |

- **O zi curată e semnalată sub o dată la 10.000,** la orice volum, de la o sesiune la 20 de zile la 1.000 pe zi: cel mult 0,0065%, la 0,4 sesiuni pe zi. Un rezumat cu 60 de rânduri pe zi greșește cel mult o dată sau de două ori pe an.
- **„Prima zi tăcută” e chiar prima:** în simulare, ziua de dinaintea ei are cel puțin o sesiune. Înainte, ziua aceea era lăsată la întâmplare, iar la un eveniment rar „prima zi” era adesea capătul unei tăceri mai lungi, mai ușor de văzut (de acolo veneau cele 0,015–0,47% de la 1–5 sesiuni pe zi; găsit în review). La 20 de sesiuni pe zi sau mai mult, fiecare dintre cele 200.000 de zile a primit chiar verdictul `silent`, nu alt semnal.
- **`silent` e calculat și exact.** La o rată constantă și cu N sesiuni în cele 29 de zile, fiecare sesiune e la fel de probabilă în oricare zi. Șansa ca toate să cadă înaintea unei tăceri de q zile e ((29 − q)/29)^N și nu depinde de rată.
  - Pe o grilă: am adunat exact cota zilelor curate semnalate la 258 de rate, de la 0,01 la 19,9 sesiuni pe zi, din 3% în 3%. Cel mult 0,0068%, la 0,41 pe zi. Simularea, prin fișier, dă aceleași cote, în limita întâmplării.
  - Pentru orice rată, grila nu e o dovadă; argumentul este. Cu N sesiuni în fereastră, verdictul semnalează tăcerile de la o anumită lungime în sus, iar șansa uneia atât de lungi e sub 1 la 10.000 prin chiar regula lui. Rata hotărăște doar câte sesiuni sunt. Prototipul verifică asta număr cu număr, de la 1 la 100.000 de sesiuni: cel mult 0,0099%, la 129 de sesiuni. De la 263 în sus e semnalată prima zi tăcută, iar șansa ei, (28/29)^N, doar scade.
- **Regula de dinainte greșea la evenimentele rare** (găsit în review). „Zilele active promiteau peste 9 sesiuni” semnala 4,3% din zilele unui eveniment văzut o dată la 20 de zile și 0,023% la o sesiune pe zi. Ziua de dinaintea tăcerii are sigur o sesiune, așa că zilele active promiteau mai mult decât trimite evenimentul. Simularea veche judeca doar prima zi tăcută, deci nu vedea asta.
- **O tăiere parțială cere volum.** Una de 70% se vede într-o singură zi de la vreo 50 de sesiuni pe zi; sub asta, o zi nu ajunge.
- **Tăcerea unui eveniment rar se vede mai târziu,** abia când o tăcere atât de lungă devine improbabilă. Hotărăsc sesiunile văzute în cele 28 de zile dinainte, nu o rată:

  | Sesiuni în cele 28 de zile | 263 | 129 | 85 | 49 | 34 | 14 | 8 | 3 | 1–2 |
  |---|---|---|---|---|---|---|---|---|---|
  | semnalat din a câta zi tăcută | 1 | 2 | 3 | 5 | 7 | 14 | 21 | 28 | niciodată |

  - Cu 3 sesiuni, doar dacă toate au venit cu 28 de zile înainte (șansa 0,0041%).
  - Cât de repede se vede o tăcere e deci o șansă, nu o promisiune. O medie de 9,4 sesiuni pe zi dă 263 în 28 de zile doar în jumătate din cazuri. La 10 pe zi, prima zi tăcută e găsită în 85% din cazuri (95% cu regula veche); de la 20 în sus, în toate cele simulate; la 5 sau mai puțin, în niciuna, pentru că acolo e nevoie de o tăcere mai lungă.
  - `chat_channel_given`, cu 13,6 sesiuni pe zi, a fost semnalat din prima zi. La 1,7 sesiuni pe zi (același prototip, cu `--sessions 20000`, unde trec toate cele 43 de verificări), din a cincea.

**`repeated`, pe zile simulate.** Fiecare zi are un număr Poisson de sesiuni. Fiecare sesiune își ia numărul de evenimente fie dintr-o sesiune a aceluiași eveniment din cele 28 de zile ale datelor (12 evenimente), fie dintr-una din patru cozi grele pe care datele sintetice nu le au: 5% din sesiuni trimit 100, 1% trimit 1.000, 20% trimit 10, 10% trimit 1.000. Istoricul e tras la fel, ca media, varianța și cea mai grea sesiune să fie estimate ca în interogare: 28 de zile pentru un eveniment constant, 10 zile pentru unul nou. Sesiunile zilei sunt plafonate ca în fișier. Într-o zi cu defect, fiecare sesiune trimite de 2 sau de 3 ori mai mult (un handler legat de două sau de trei ori). 200.000 de zile curate pe volum (50.000 la 300) și 20.000 cu defect, cu semințe fixe:

| Sesiuni pe zi | 20 | 30 | 50 | 100 | 300 |
|---|---|---|---|---|---|
| o zi curată semnalată, oricare sesiuni și oricare istoric | 0 | 0 | 0,0005% | 0 | 0,002% |
| de 3 ori, găsit: evenimentele noastre, 28 de zile | 39–54% | 90–98% | 99,95–100% | 100% | 100% |
| de 2 ori, găsit: evenimentele noastre, 28 de zile | 4,9–53% | 30–98% | 83–100% | 95,4–100% | 99,8–100% |
| de 3 ori, găsit: cozile grele, 28 de zile | 0,01–7,9% | 0,17–46% | 1,8–98% | 35–100% | 100% |
| de 2 ori, găsit: cozile grele, 28 de zile | 0,01–0,45% | 0,02–4,5% | 0,14–37% | 2,9–93% | 79–100% |

- **O zi curată e semnalată cel mult o dată la 50.000** (o zi din cele 50.000 de la 300 de sesiuni), și cu cozile grele, și cu un istoric de doar 10 zile. Limita promite sub o dată la 10.000.
- **De ce cere un istoric de 10 ori ziua.** Limita lui Bernstein ia media istoricului drept cunoscută. Cazul găsit în review: 100 de sesiuni în istoric, 50 în zi, 10% din ele trimițând 1.000. Fără cerere, verdictul din fișier a semnalat 0,016% din 1.000.000 de zile curate; cu ea, niciuna.
- **Un eveniment nou se judecă mai rar.** Cu 10 zile de istoric, cam jumătate din zile au în istoric mai puțin de 10 ori sesiunile lor și nu sunt judecate: o triplare se vede atunci în vreo 50% din zile, de la 50 de sesiuni.
- **Prețul e volumul.** La un eveniment constant, o triplare se vede de la 50 de sesiuni pe zi la evenimentele noastre și de la 300 cu cozile grele, iar o dublare în peste 95% din zile la 100 de sesiuni. Cea mai grea coadă (10% trimit 1.000) cere cele mai multe sesiuni: o triplare a ei se vede în 35% din zile la 100.
- **Cel mai greu de prins dintre ale noastre e `element_clicked`,** pentru că o sesiune trimite 1–15 click-uri: o dublare a lui se vede în 83% din zile la 50 de sesiuni.
- **La 20 de sesiuni pe zi, cam jumătate din zile au sub 20 și nu sunt judecate deloc,** de unde procentele mici din prima coloană.
- **O sesiune grea nu mai ascunde o repetare.** Cazul din review, judecat de fișierul întreg: 200 de sesiuni în istoric, fiecare cu un eveniment, iar în zi 20 de sesiuni care trimit câte 2. Verdictul e `repeated`, și tot `repeated` când una dintre ele trimite 1.000; înainte de plafon era `ok`. O zi curată și sesiunea grea singură rămân `ok`.
- **Ce nu face plafonul:** nu scoate sesiunea grea din medie, doar o limitează la cât adaugă una aflată la plafon. Judecat de același fișier: o zi chiar sub prag (16 din cele 20 de sesiuni trimit câte 2, deci de 1,74 ori mai des) e `ok`. Dacă una dintre celelalte patru trimite 1.000, e numărată ca 2, raportul ajunge la 1,8 și ziua devine `repeated` (găsit în review).

**Defectele puse** pe 7 decembrie, într-o copie a tabelului:

| Defectul | Evenimentul | În ziua aceea | De obicei | Verdict |
|---|---|---|---|---|
| tăcut din 26 noiembrie (incidentul real) | `chat_channel_given` | 0 sesiuni, a 12-a zi; prin întâmplare, o tăcere atât de lungă ar avea șansa 2 × 10⁻⁵³ | 11,5 | `silent` |
| oprit în 70% din sesiuni | `quote_form_opened` | 111 sesiuni | 417,5 | `low` |
| un val de roboți: două sesiuni noi pentru fiecare | `page_viewed` | 4.749 de sesiuni | 1.587 | `high` |
| fiecare click trimis de 3 ori | `element_clicked` | 17,51 pe sesiune (cu plafonul) | 6,36 | `repeated` |
| 50 de rânduri scrise de două ori | `rd_web_vitals` | 50 de dubluri | 0 | `duplicates` |

- **Fiecare defect a fost găsit, și nimic altceva în ziua aceea.**
- **În cele 12 zile tăcute,** `chat_channel_given` a fost semnalat în fiecare dimineață, din prima (șansa 1,8 × 10⁻⁶), și nimic altceva.
- **În 28 de zile curate** (672 de rânduri judecate) n-a fost semnalat nimic.
- Întrebarea durează 0,8 s pe zi, pe 2,4 milioane de evenimente.

**Ce nu vede:**
- un eveniment tăcut de peste 28 de zile iese din raport, pentru că întrebarea se uită doar la ultimele 28 de zile. Până atunci apare ca `silent` în fiecare dimineață în care fereastra mai ține destule sesiuni pentru lungimea tăcerii (tabelul de mai sus);
- un eveniment cu una sau două sesiuni în cele 28 de zile nu e semnalat ca tăcut, oricât ar tăcea. Cu trei, doar dacă toate au venit în ziua cea mai veche a ferestrei;
- la un eveniment rar, o tăcere lungă e semnalată doar cât timp zilele lui active sunt încă în fereastră: pe măsură ce ies, rămân prea puține sesiuni. La o sesiune pe zi, în medie, cam din a 13-a zi tăcută până într-a 23-a.

## Regulile de întreținere (din partea 6)

1. **Ștergerea la cerere se face cu `maintenance/erase_visitors.sql`, ca `bbc_admin`, o dată pe zi, cu toate cererile zilei,** abia după ce motorul nu mai ține niciun rând primit înaintea începutului ei: `rest.oldest_waiting_ms` din `/health` e `null` sau după acel început, și au trecut cel puțin două minute (6.2). Apoi urmează dovada: 0 rânduri din tabel și prin proiecție. După un sfert de oră, `maintenance/erased_parts_left.sql` trebuie să dea 0 bucăți: abia atunci rândurile au plecat și de pe disc. Dacă dă eroare, intrarea ștergerii a ieșit deja din `system.mutations`, ori ștergerea n-a fost făcută cu `erase_visitors.sql` (fișierul recunoaște doar `DELETE`-ul lui). Fișierul se rulează atunci mai devreme, înainte de alte 100 de mutații.
2. **Pentru o ștergere nu folosim `DELETE`-ul ușor și nici nu ne bazăm pe TTL.** Primul lasă rândurile pe disc, iar al doilea le păstrează până la 14 luni.
3. **`ttl_only_drop_parts = 1` rămâne.** O lună pleacă întreagă, fără nicio rescriere, iar politica de păstrare spune „13–14 luni”.
4. **Starea serverului: `maintenance/server_health.sql`, zilnic.** Orice „look” se citește în aceeași zi.
5. **Starea datelor: `queries/data_health.sql` pentru ziua de ieri, în rezumatul de dimineață** (0.9 din lista de tracking).
   - Numără sesiuni, nu evenimente.
   - O limită nouă se verifică, înainte să intre, pe zile simulate și pe zile curate (`prototype/module6.py`).

## Ce urmează

Cursul se termină aici. Ce urmează e motorul, descris în `../README.md`.

---

# Partea 5: datele care intră și ies (Modulul 5)

Modulul 5 e despre formate: în ce format trimite motorul rândurile, ce face tabelul cu un rând imperfect, ce tipuri ghicește ClickHouse singur și cum iese un set de date pentru modele.

Datele sunt cele din părțile 3 și 4: 2,4 milioane de evenimente, cu răspuns cunoscut. Numerele sunt din `prototype/module5.py` (`results-module5-2026-12-08.json`), care rulează în vreo 25 de secunde.

**Serverul răspunde la fel ca prototipul.** chDB citește datele cu valorile implicite ale serverului: nu schimbă niciuna dintre setările de intrare folosite aici, iar prototipul verifică asta. În plus, CI trimite cazurile pe care le poate întâlni motorul serverului construit din imagine (`check_input` din `tests/check_server.py`) și pică dacă vreun răspuns diferă de tabelul de mai jos.

## Pe scurt

1. **Formatul contează doar la loturi mari.** Lotul motorului (10 rânduri la 30 de secunde) intră în 6–10 ms în orice format. La 5.000 de rânduri, JSON e cel mai lent (61 ms), iar Native cel mai rapid (14 ms). Motorul trimite `JSONEachRow`.
2. **Tabelul nu păzește datele.** Din 26 de rânduri imperfecte, 9 au fost refuzate și 17 primite. Dintre cele primite, 8 au ajuns în tabel greșit, fără nicio eroare. Trei dintre ele aveau ora greșită, iar TTL-ul le-a șters apoi, tot fără eroare. Motorul trebuie deci să verifice fiecare rând înainte de lot.
3. **Un singur rând greșit refuză tot lotul.** Cu `input_format_allow_errors_num`, lotul intră, iar rândul greșit se pierde fără urmă. Nu folosim setarea.
4. **Schema dedusă nu e schema noastră.** ClickHouse ghicește `String` pentru UUID-uri și liste de valori, `Int64` pentru `UInt8` și `Nullable` peste tot. Tabelele se fac doar din `schema/`.
5. **Exportul pentru modele e Parquet.** Fișierul are 6,8 MB, față de 30 MB în CSV și 55 MB în JSON. pandas primește tipurile înapoi, iar un fișier tăiat pe drum nu se deschide. Etichetele exportate sunt exact cele adevărate.

## 5.1. Inserarea: formatul lotului

Am scris același lot în șase formate și l-am inserat înapoi în tabel. Inserarea e un `INSERT … SELECT` din fișier, cu structura tabelului dată explicit; timpul e mediana a 5 rulări, fără rețea.

| Format | 10 rânduri: bytes (gzip) | Inserare | 5.000 de rânduri: MB (gzip) | Inserare |
|---|---|---|---|---|
| `JSONEachRow` | 7.094 (1.766) | 9,0 ms | 3,52 (0,42) | 61 ms |
| `TabSeparated` | 4.254 (1.527) | 7,7 ms | 2,10 (0,38) | 42 ms |
| `CSV` | 4.934 (1.586) | 9,2 ms | 2,44 (0,39) | 44 ms |
| `RowBinary` | 3.209 (1.456) | 6,3 ms | 1,58 (0,34) | 31 ms |
| `Native` | 8.904 (2.195) | 7,4 ms | 1,07 (0,30) | 14 ms |
| `Parquet` | 11.833 (5.003) | 10,0 ms | 0,36 (0,35) | 16 ms |

- **La lotul nostru, formatul nu contează:** 3–12 KB și 6–10 ms, oricare ar fi.
- **Motorul trimite `JSONEachRow`.** Fiecare câmp are nume, deci ordinea coloanelor nu contează, iar o coloană nouă cu valoare implicită nu strică inserarea. Un lot se poate citi direct în log. `RowBinary` și `Native` depind de ordinea și de tipul exact al fiecărei coloane.
- **Compresia nu merită** pe rețeaua privată din Railway: lotul trece de la 7 KB la 2 KB.

## 5.2. Rândurile imperfecte

Am luat un rând valid și am schimbat un singur lucru în el, de 26 de ori. Fiecare rând a fost trimis separat, într-o copie a lui `events` fără TTL, ca valoarea stocată să poată fi citită.

| Ce primește tabelul | Ce face ClickHouse |
|---|---|
| **Refuzate, cu tot lotul** | |
| `ts` care nu e o oră (`"yesterday"`) | `41 CANNOT_PARSE_DATETIME` |
| `event_id` care nu e UUID; `visitor_id` gol | `376 CANNOT_PARSE_UUID` |
| o valoare din afara listei: `category` sau `cabin` cu majusculă, `device` „smartphone” | `691 UNKNOWN_ELEMENT_OF_ENUM` |
| `passengers` −1; `passengers` 2,7 | `72 CANNOT_PARSE_NUMBER`; `27 CANNOT_PARSE_INPUT_ASSERTION_FAILED` |
| `ab` ca text, nu ca listă | `130 CANNOT_READ_ARRAY_FROM_TEXT` |
| **Primite corect** | |
| `ts` în ISO 8601 cu `Z` sau cu `+02:00`; `ts` fără milisecunde; milisecundele epoch ca **text** | ora corectă, în UTC |
| `category` ca număr (2); `lag_ms` ca text; `ab` null; `props` ca obiect | `money`; 120; `[]`; textul obiectului |
| un câmp lăsat afară (`country`) | valoarea implicită, `''`, cum e gândit |
| **Primite greșit, fără nicio eroare** | |
| milisecundele epoch ca **număr** | citite ca secunde: anul 58905, afișat `9999-12-31 23:59:59` |
| `ts` null sau lăsat afară | `1970-01-01 00:00:00` |
| `passengers` 300 | **44** (300 − 256: `UInt8` se rotește) |
| `site` null | `''` |
| un câmp pe care tabelul nu-l are (`utm_term`) | rândul intră, câmpul se pierde |
| `site` „BBC”; `page` cu `?gclid=…` | păstrate cum au venit, deși regulile noastre cer `bbc` și calea fără query |

**TTL-ul face lucrurile și mai rele.** TTL-ul tabelului e `toDateTime(ts) + 13 luni`. Pentru cele trei rânduri cu ora greșită (număr, null, lăsat afară), această dată e deja în trecut: 1970, iar anul 58905 trece prin `toDateTime` ca 2015. La prima fuziune, TTL-ul le-a șters pe toate trei, fără eroare. Rândul bun, trimis în același lot, a rămas.

**Un rând greșit într-un lot de 100** (al 38-lea, cu `cabin` „Business”):
- Fără setări, tot lotul e refuzat (`691`) și nu se scrie niciun rând. Motorul primește eroarea, deci nimic nu se pierde fără să știe.
- Cu `input_format_allow_errors_num = 5`, intră 99 de rânduri și nu apare nicio eroare. Rândul greșit dispare fără ca cineva să afle.

## 5.3. Schema dedusă

Pentru un fișier fără structură, ClickHouse ghicește tipurile din primele rânduri. Pe rândurile noastre, a ghicit:

| Coloanele | Ghicit | În tabel |
|---|---|---|
| `event_id`, `visitor_id`, `session_id` | `Nullable(String)` | `UUID` |
| `ts` | `Nullable(DateTime64(9))` | `DateTime64(3, 'UTC')` |
| `lag_ms`, `passengers` | `Nullable(Int64)` | `Int32`, `UInt8` |
| `category`, `device`, `consent`, `cabin` | `Nullable(String)` | `Enum8(...)` |
| `site`, `event`, `page` și celelalte texte | `Nullable(String)` | `LowCardinality(String)` |
| `ab` | `Array(Nullable(String))` | `Array(LowCardinality(String))` |
| `props`, trimis ca obiect | `Nullable(Tuple(el Nullable(String), seq Nullable(Int64)))` | `String` |

Cu `schema_inference_make_columns_nullable = 0` dispare doar `Nullable`; restul rămâne la fel.

**Regula:** nu facem tabele din schema dedusă. Când citim un fișier, dăm structura explicit, ca în 5.1.

## 5.4. Exportul pentru modele

`queries/export_sessions.sql` dă un rând pe sesiune:
- cum a început vizita: pagina de intrare, sursa, dispozitivul, țara, variantele A/B;
- ce a făcut: evenimente, pagini, durata;
- cum s-a terminat: cardul văzut sau folosit, cât a mers în formular (`windowFunnel`, ca în 3.3), contactul lăsat;
- al cui e: vizitatorul din cookie doar când toate evenimentele sesiunii îl poartă. O sesiune în care consimțământul a fost dat sau retras pe parcurs, ori n-a fost dat deloc, iese cu id-ul ei. Așa, niciun eveniment dat fără consimțământ nu e legat de vizitator, iar un export repetat dă același vizitator. Înainte, `any(visitor_id)` putea da oricare dintre ei (CodeRabbit #321). CI verifică regula pe server (`check_export_visitor`).

Pe toate datele (sesiunile din 90 de zile), întrebarea citește 2,1 milioane de rânduri (155 MB) în 0,84 s și dă 140.659 de sesiuni. Câmpurile de intrare vin toate din primul eveniment al sesiunii, ales o singură dată; două evenimente din aceeași milisecundă se despart după `event_id`, deci un export repetat dă același rând.

| Format | Mărime | Scriere | Citire în pandas |
|---|---|---|---|
| **`Parquet`** | **6,8 MB** | 0,80 s | 0,37 s |
| `Arrow` | 12,4 MB | 0,82 s | 0,43 s |
| `CSVWithNames` | 29,6 MB | 0,96 s | 0,52 s |
| `JSONEachRow` | 55,3 MB | 0,87 s | 1,19 s |
| `Native` | 18,9 MB | 0,82 s | — (pandas nu-l citește) |

**Tipurile:**
- Din Parquet, pandas primește ora cu fusul ei (`datetime64[ms, UTC]`), UUID-urile ca UUID, `ab` ca listă, indicatorii ca `bool`, iar numerele ca numere.
- Din CSV, ora, UUID-urile și `ab` vin ca text, care trebuie citit din nou.
- La prima rulare, `device` (un `Enum`) ieșea din Parquet ca bytes, iar indicatorii ca 0 și 1. Întrebarea le dă acum ca text și ca `Bool`.

**Un fișier tăiat pe drum** (o conexiune căzută). Am tăiat ultimii 1.000 de bytes, apoi, pentru formatele text, aceeași tăietură mutată la capătul unui rând:

| Tăietura | Parquet | CSV | JSON |
|---|---|---|---|
| în mijlocul unui rând | nu se deschide | nu se deschide | nu se deschide |
| la capătul unui rând | — | **se deschide: 140.654 din 140.659 de sesiuni, fără eroare** | **140.656, fără eroare** |

Parquet își scrie la sfârșit cuprinsul (schema și numărul de rânduri), deci un fișier fără sfârșit nu se deschide niciodată. Un fișier text tăiat între rânduri arată ca unul întreg.

**Etichetele exportate sunt exact cele adevărate:** 1.169 de sesiuni cu contact lăsat, 3.678 cu cardul folosit, 12.449 cu formularul trimis în 30 de minute.

**Cum se ia:** de pe server, ca `bbc_reader`, cu `FORMAT Parquet` la capătul întrebării. Profilul lui `bbc_reader` oprește o întrebare după 30 de secunde și refuză un rezultat de peste un milion de rânduri, nu-l taie. Pe 90 de zile sunt 140.659 de sesiuni, deci încape.

## Regulile pentru motor (din partea 5)

1. **Motorul trimite `JSONEachRow`,** un lot la 30 de secunde, cu `insert_deduplication_token`, ca un lot trimis din nou să se scrie o singură dată.
2. **Motorul verifică fiecare rând înainte să-l pună în lot,** pentru că tabelul primește fără eroare rânduri greșite:
   - `ts` e mereu prezent, ca text `YYYY-MM-DD hh:mm:ss.fff` în UTC, niciodată ca număr;
   - valorile din liste (`category`, `device`, `consent`, `cabin`) sunt exact cele din tabel, cu litere mici;
   - `passengers` are o limită (`UInt8` ține 0–255, iar 300 devine 44 fără eroare);
   - `site` e cu litere mici, iar `page` e doar calea, fără query string;
   - rândul are doar câmpurile tabelului, pentru că un câmp scris greșit se pierde fără eroare.
3. **Un rând care nu trece verificarea nu intră în lot.** Se pune deoparte și se numără în `/health`, ca orice eșec pe calea banilor.
4. **Nu folosim `input_format_allow_errors_num` și nici `input_format_allow_errors_ratio`.**
5. **Tabelele se fac doar din `schema/`,** niciodată din schema dedusă.
6. **Exportul pentru modele e `queries/export_sessions.sql`, ca Parquet.**

## Ce urmează

Modulul 6, întreținerea, e partea 6, mai sus.

---

# Partea 4: când o întrebare e lentă (Modulul 4)

Modulul 4 e despre ce faci când o întrebare citește prea mult. Am măsurat patru unelte: `PREWHERE`, indexurile de sărit și proiecțiile pentru întrebările pe care cheia nu le servește, vederile materializate și ceilalți membri ai familiei MergeTree.

Datele sunt cele din partea 3: 2,4 milioane de evenimente, cu răspuns cunoscut. `props` are aici mărimea reală, în medie 125 de bytes. Numerele sunt din `prototype/module4.py` (`results-module4-2026-12-08.json`), care rulează în vreo 30 de secunde.

## Pe scurt

1. **`PREWHERE` lucrează singur:** ClickHouse mută filtrul acolo fără să-i cerem. Cât câștigă depinde de câte granule conțin rânduri potrivite, deci de cheia de sortare. `PREWHERE` scris de mână n-a citit niciodată mai puțin.
2. **O întrebare pe o pagină** citește tot tabelul, dar durează doar 13–16 ms. Un index de sărit ajută doar paginile rare. O proiecție servește orice pagină, pentru 5% din disc. Nu adăugăm nimic acum.
3. **Rezumatul zilnic dintr-un tabel pe ore** (vedere materializată) dă exact aceleași cifre și e de 3,5–3,7 ori mai rapid. Are însă trei capcane și cere ștergerea unui vizitator în două locuri. **Nu-l aplicăm încă.** Designul testat stă în `prototype/rollup_hourly.sql`, iar mai jos e pragul de la care îl aplicăm.
4. **`SummingMergeTree` și `ReplacingMergeTree`** își fac treaba doar la fuziune. Până atunci, o citire fără `sum()` sau fără `FINAL` greșește: aici, de 28 de ori, respectiv cu +45%.

## 4.1. `PREWHERE`

Întrebarea citește `props`, cea mai mare coloană, doar pentru rândurile care trec un filtru pe o coloană mică. Fără `PREWHERE`, ClickHouse citește `props` pentru toate cele 2,1 milioane de rânduri ale lui `bbc` (260 de granule).

| Filtrul | Rânduri potrivite | Granule cu potrivire | Citit fără `PREWHERE` | Citit cu `PREWHERE` (automat) | Timp, fără / cu |
|---|---|---|---|---|---|
| `pos LIKE '%.form.%'` | 77.953 | **13** din 260 | 277 MB | **15 MB (−94%)** | 234 / **23 ms** |
| `country = 'MD'` | 3.465 | 238 din 260 | 277 MB | 214 MB (−23%) | 228 / 167 ms |
| `device = 'tablet'` | 210.644 | 260 din 260 | 277 MB | 275 MB (−1%) | 238 / 193 ms |

- **ClickHouse mută filtrul singur** (`optimize_move_to_prewhere`, pornit implicit). Scris de mână, `PREWHERE` a citit la fel sau mai mult decât cel automat, niciodată mai puțin.
- **Câștigul nu vine de la raritatea rândurilor, ci de la câte granule le conțin.**
  - Rândurile formularului stau împreună în 13 granule, pentru că cheia începe cu evenimentul.
  - Moldova e de 22 de ori mai rară, dar vizitatorii ei trec prin toate evenimentele, deci apar în 238 de granule.
- **Regula:** o întrebare care citește `props` are un filtru pe cheie sau unul care se potrivește în puține granule.

## 4.2. O întrebare pe care cheia nu o servește

„Ce se întâmplă pe pagina X” nu are pagina în cheie, deci citește toate granulele lui `bbc`. Am încercat trei pagini (din 854): cea mai vizitată (`/`, 194.051 de evenimente), una de pe locul 86 (3.259) și ultima (168).

| Varianta | Pe disc | `/` | Locul 86 | Ultima |
|---|---|---|---|---|
| Nimic | — | 260 de granule, 16 ms | 260, 13 ms | 260, 14 ms |
| Index `bloom_filter` | 174 KB | 260, 13 ms | 248, 13 ms | **53**, 13 ms |
| Index `set` | 862 KB | 260, 34 ms | 248, 32 ms | 51, 23 ms |
| **Proiecție** `ORDER BY site, page, ts` | 7,8 MB (5% din tabel) | **25, 7 ms** | **5, 5 ms** | **4, 5 ms** |

- **Un index de sărit ajută doar o pagină rară.** O pagină obișnuită apare în aproape fiecare granulă. Indexul `set` mai și încetinește întrebarea.
- **Proiecția servește orice pagină,** pentru 5% din disc.
- **Azi nu adăugăm nimic,** pentru că citirea completă durează 13–16 ms. Când vine un raport pe pagini, adăugăm o proiecție (`ADD PROJECTION`, apoi `MATERIALIZE PROJECTION`, ambele măsurate aici).

## 4.3. Rezumatul zilnic dintr-un tabel pe ore

**Designul** e în `prototype/rollup_hourly.sql`:
- un tabel `AggregatingMergeTree` cu un rând pe site și oră, care ține stări `uniqExact` (partea 3.1) și sume;
- o vedere materializată care îl ține la zi la fiecare `INSERT` în `events`.

E pe ore, nu pe zile, ca să se poată tăia zilele în orice fus orar cu ore întregi (UTC, New York, Chișinău).

| | Tabelul brut | Tabelul pe ore |
|---|---|---|
| Rânduri, pe disc | 2.402.158, 149 MB | 4.322, 5,7 MB |
| Rezumatul pe 90 de zile, UTC | 91 MB citiți, 97 ms | 5,8 MB, **26 ms** |
| Rezumatul pe 90 de zile, New York | 102 ms | **29 ms** |
| Un `INSERT` la 30 s (10,5 rânduri) | 17,8 ms | 22,0 ms (+4 ms, pentru vedere) |

**Cifrele sunt identice,** zi cu zi, în ambele fusuri: `queries/daily_summary.sql` pe tabelul brut față de citirea din tabelul pe ore.

**Trei capcane, toate măsurate:**
1. **Istoricul:** o vedere vede doar rândurile inserate după ce există. Creată peste date, tabelul pe ore are 0 rânduri. Umplerea se face o dată, cu `SELECT`-ul vederii, și durează 0,22 s. Un rând inserat între crearea vederii și umplere s-ar număra de două ori: o dată prin vedere, o dată prin umplere. De aceea umplerea stă în același fișier de migrație, imediat după vedere. Migrațiile rulează la pornire, cât serverul ascultă doar pe localhost, deci niciun lot al motorului nu poate ajunge între ele. Prototipul n-a avut inserări în paralel, deci n-a măsurat acest caz.
2. **Rânduri parțiale:** până la o fuziune, o oră are câte un rând pentru fiecare `INSERT` (120 pe oră la ritmul motorului). Primul rând citit arată 3 evenimente din 1.126. Orice citire are deci `GROUP BY`, `sum()` și `uniqExactMerge()`. Așa, ora dă exact 1.126 de evenimente și 85 de vizitatori.
3. **Ștergerea unui vizitator:** `ALTER TABLE events DELETE` scoate rândurile, dar stările pe ore îl numără în continuare. Aici, 7 zile au ieșit greșite. Reconstruirea celor 9 ore ale lui durează 0,14 s și le repară. Cine șterge un vizitator trebuie să reconstruiască și orele lui, în același job. Întâi așteaptă motorul, ca în 6.2, până nu mai ține niciun rând primit înaintea ștergerii. Apoi oprește inserările motorului de dinainte de citirea orelor vizitatorului până se scrie reconstruirea. Un rând inserat între citire și `DELETE` poate cădea într-o oră necitită: `DELETE`-ul îl scoate din `events`, dar starea orei îl păstrează. Unul inserat într-o oră citită, între ștergerea ei și reconstruire, s-ar număra o dată prin vedere și încă o dată prin reconstruire, care îl citește din `events`. Rândurile ținute în pauză au venit toate după începutul ștergerii, deci sunt cereri noi, ca în 6.2. Cât stă, motorul ține rândurile „rest” în buffer și le reîncearcă, iar un lead primește 503. Pagina trebuie să-l retrimită: nicio pagină nu trimite încă la `/e`, iar SDK-ul `bbc-track`, care o va face, trebuie să retrimită orice lot primit cu 503. Fără asta, un lead refuzat în pauză se pierde. Bufferul e doar în memorie: un motor oprit în pauză pierde ce nu apucă să scrie în `ENGINE_SHUTDOWN_SECONDS` (și scrie în log câte), iar peste `ENGINE_BUFFER_ROWS` rândurile noi se refuză cu 503, cu aceeași cerință pentru pagină. Pauza nu e deci o oprire sau un deploy al motorului, și se ține scurtă.

**De ce nu-l aplicăm acum:**
- Pe tabelul brut, rezumatul pe 90 de zile ia 0,1 s.
- Pe 13 luni (cât ține TTL-ul) ar lua vreo 0,4 s, socotit liniar.
- Pe intervalele obișnuite ale panoului (7–30 de zile), ia 15–40 ms.
- În schimb, tabelul pe ore adaugă o scriere la fiecare `INSERT` și un al doilea loc din care trebuie șters un vizitator.

**Pragul:** îl aplicăm când rezumatul pe cel mai lung interval al panoului trece de o secundă pe tabelul brut, sau când ceva îl cere la câteva secunde. Atunci fișierul se copiază în `schema/` cu numărul următor, cu umplerea istoricului în același fișier, după vedere (capcana 1), precedată de `TRUNCATE TABLE events_hourly`. Așa fișierul poate rula din nou fără să numere de două ori: rulatorul de migrații notează un fișier doar după ce a rulat tot, deci o pornire oprită după umplere, sau la o instrucțiune de după ea, rulează iar tot fișierul. Dacă cineva îl aplică de mână pe serverul pornit, oprește întâi inserările motorului, până se termină umplerea.

## 4.4. Ceilalți din familia MergeTree

Ambele motoare își fac treaba la fuziune, iar fuziunea vine când vrea ea.

| | `SummingMergeTree` | `ReplacingMergeTree` |
|---|---|---|
| Ce ține | numărul de evenimente pe site, zi și eveniment, scris în 24 de `INSERT`-uri pe zi | starea fiecărei sesiuni, scrisă din nou la fiecare pas |
| Înainte de fuziune | 24 de rânduri pe cheie; un singur rând citit arată 171 din 4.816 | 231.574 de rânduri pentru 159.993 de sesiuni; `count()` dă 203.465 în loc de 140.652 (+45%) |
| Citirea corectă | `sum(n)` sau `FINAL`: 4.816 | `FINAL` (19 ms) sau `GROUP BY` (23 ms) în loc de 4 ms: 140.652 |
| După `OPTIMIZE … FINAL` | 1 rând pe cheie | 140.652 |

**Regula:** pe aceste motoare, orice citire agregă (`sum`, `GROUP BY`) sau folosește `FINAL`. Altfel, rezultatul depinde de cât a apucat ClickHouse să fuzioneze.

Nu folosim niciunul acum: `events` rămâne un tabel în care doar se adaugă, iar întrebările îl citesc direct. `SummingMergeTree` s-ar potrivi pentru contoare. `ReplacingMergeTree` s-ar potrivi pentru un tabel cu starea vizitelor, dacă îl mutăm vreodată din Supabase.

## Cum vezi de ce o întrebare e lentă

- **`EXPLAIN indexes = 1`** arată, pentru fiecare index (partiție, cheie, index de sărit, proiecție), câte bucăți și granule rămân. Așa au fost numărate granulele de mai sus.
- **Bytes citiți și timpul** vin din statisticile întrebării. Pe server sunt în `system.query_log` (`read_rows`, `read_bytes`, `ProfileEvents`), cu întrebările din ultimele 30 de zile. Partea 6 le folosește pentru verificările de sănătate.

## Ce urmează

Modulul 5, datele care intră și ies din ClickHouse, e partea 5, mai sus.

---

# Partea 3: întrebările analitice (Modulul 3)

Modulul 3 e despre cum pui întrebările: numărarea distinctă, multe cifre într-o singură trecere, pâlniile, citirea unui test A/B, cuantilele și ordinea din interiorul unui grup.

Le-am rulat pe date al căror răspuns îl știm dinainte. Rezultatul sunt cele șase fișiere din `queries/`: întrebările pentru motor și panou. Prototipul (`prototype/module3.py`) le rulează așa cum sunt și le compară cu adevărul. CI le rulează pe imaginea serverului, ca `bbc_reader`.

## Pe scurt

1. **Vizitatori unici: `uniqExact`.** Pe 90 de zile costă cât `uniq` (25 față de 24 ms) și e exact. Totalul pe o perioadă nu e suma zilelor (aici, suma dă de 1,88 ori mai mult). Se adună din stările zilnice (`uniqExactState` și `uniqExactMerge`), care dau exact.
2. **O întrebare pe ecran:** opt cifre cu `countIf` într-o singură trecere merg de aproape patru ori mai repede decât opt întrebări. Lista de evenimente pusă în `WHERE` citește de 3,3 ori mai puțin.
3. **Pâlniile: `windowFunnel` pe milisecunde,** pe sesiune. Dă exact adevărul. Numărarea evenimentelor greșește cu până la +45%. Sesiunile distincte pe fiecare pas greșesc cu +5%, pentru că ignoră fereastra.
4. **A/B: câte un experiment, vizitatorul o dată pe variantă.** Efectul pus de noi (4% față de 5% pe card afișat) iese: +1,07 puncte, interval [0,67; 1,47]. Numărați pe toate experimentele deodată, vizitatorii ies de 1,33 ori.
5. **Cuantilele întârzierii: `quantileExact`.**
   - `quantileTiming` taie totul la 30 s: p99 iese −98%.
   - `quantile` dă alt p99 de la o rulare la alta (aici 0,40 sau 0,49 milioane de ms), iar cel adevărat e 1,38 milioane.
6. **Ordinea dintr-o sesiune: se sortează perechile (`ts`, `event`).** Un `groupArray` după `ORDER BY` a păstrat ordinea aici, dar ClickHouse nu o promite.

## Datele cu răspuns cunoscut

Sunt 160.000 de sesiuni în 90 de zile (9 septembrie – 8 decembrie), cu 2,4 milioane de evenimente, adică 15 pe sesiune. PostHog are vreo 53.000 de sesiuni și 735.000 de evenimente pe lună, deci volumul e cel de azi. Site-ul `bbc` are 140.659 de sesiuni și 74.692 de vizitatori.

Fiecare sesiune își primește rezultatul înainte să existe evenimentele, iar rezultatul rămâne în tabelul `truth`:

| Ce | Regula din generator |
|---|---|
| Cardul proactiv | afișat în 60% din sesiuni; acceptat de 4% cu `card_v1` și de **5% cu `card_v2`** (efectul pus de noi); un mesaj de la 70% dintre ei; un contact de la 45% dintre aceștia |
| Formularul de preț | deschis în 25% din sesiuni (45% îl redeschid după un minut); trimiterea începe la 38% dintre ei, iar **5% o încep abia după 40–120 de minute** |
| Trimiterea | `quote_form_submitted` vine la 0,3–4 s după `quote_form_submitting`, în 99% din cazuri; 3% îl trimit de două ori |
| Restul | 1–5 pagini, 0–15 clicuri, câmpuri completate când formularul e deschis, 1–3 măsurători web, câte o eroare în 4% din sesiuni |
| Experimentele | fiecare vizitator are `card_v1` sau `card_v2`; o treime are și `offer_a` sau `offer_b` |
| Întârzierea | aceeași presupunere ca în partea 2: 60% sub o secundă, 35% în 1–15 s, 4% în 15 s – 5 min, 1% până la 48 de ore |

Evenimentele intră în `events` v2, sub numele de pe server (`bbc.events`). Prototipul rulează în vreo 16 secunde.

## 3.1. Numărarea distinctă

Vizitatorii lui `bbc` în 90 de zile și pe fiecare din cele 91 de zile (mediana: 1.566 pe zi):

| Funcția | 90 de zile | Eroarea pe 90 de zile | Cea mai mare eroare pe o zi | Starea | Timp |
|---|---|---|---|---|---|
| `uniqExact` | 74.692 | 0 | 0 | 1,2 MB | 25 ms |
| `uniq` | 74.209 | −0,65% | 0 | 148 KB | 24 ms |
| `uniqCombined` | 74.565 | −0,17% | 0 | 82 KB | 16 ms |
| `uniqHLL12` | 73.142 | −2,1% | 3,1% (41 de zile peste 1%) | 2,6 KB | 16 ms |

- **`uniq` e exact pe o zi.** Eșantionul lui ține 65.536 de hash-uri și începe să aproximeze doar peste atât de multe valori. Pe 90 de zile, cu 74.692 de vizitatori, greșește cu 0,65%.
- **La mărimea noastră, `uniqExact` costă cât `uniq`:** 25 față de 24 ms.
- **Starea** e memoria unui grup și mărimea unei celule într-un tabel pre-agregat (Modulul 4). `uniqExact` ține 16 bytes pe vizitator.
- **Totalul nu e suma zilelor.** Suma vizitatorilor zilnici dă 140.717, de 1,88 ori mai mult decât cei 74.692 reali, pentru că un vizitator vine în mai multe zile. Stările zilnice adunate cu `uniqExactMerge` dau exact 74.692.

## 3.2. Multe cifre într-o singură trecere

Opt cifre pentru ecranul panoului (pașii formularului, ai chatului și paginile văzute), pe 90 de zile, pe 2,1 milioane de rânduri ale lui `bbc`:

| Cum | Rânduri citite | Bytes citiți | Timp |
|---|---|---|---|
| 8 întrebări, câte una pe eveniment (`WHERE event = …`) | 385.027 | 0,69 MB | 31,8 ms în total |
| **1 întrebare cu 8 `countIf`, lista de evenimente în `WHERE`** | 647.168 | 1,29 MB | **8,2 ms** |
| 1 întrebare cu 8 `countIf`, fără listă în `WHERE` | 2.129.920 | 4,26 MB | 9,5 ms |

- **Cele opt întrebări citesc cel mai puțin, dar durează de aproape patru ori mai mult.** Fiecare plătește separat drumul, planul și pornirea.
- **Lista din `WHERE` citește de 3,3 ori mai puțin** decât `countIf` singur. Aici timpul iese la fel, pentru că datele sunt mici și stau în cache. Pe disc rece sau pe mai multe luni, bytes citiți decid.

## 3.3. Pâlniile

Formularul de preț, pe 90 de zile: câte sesiuni ajung cel puțin la fiecare pas, într-o fereastră de 30 de minute de la deschidere.

| Metoda | Deschis | Trimitere începută | Trimis |
|---|---|---|---|
| **Adevărul** (`truth`) | **35.303** | **12.587** | **12.449** |
| `countIf` pe evenimente | 51.191 (+45%) | 13.246 (+5,2%) | 13.516 (+8,6%) |
| `uniqExactIf` pe sesiuni, pas cu pas | 35.303 | 13.246 (+5,2%) | 13.101 (+5,2%) |
| **`windowFunnel` pe milisecunde** | **35.303** | **12.587** | **12.449** |
| `windowFunnel` pe secunde (`toDateTime(ts)`) | 35.303 | 12.587 | 12.449 |
| `windowFunnel` pe secunde, cu `strict_increase` | 35.303 | 12.578 | 11.708 (−6,0%) |

- **Evenimentele umflă pâlnia:** redeschiderile (+45% la pasul 1) și trimiterile duble.
- **Sesiunile distincte pe fiecare pas** nu văd nici ordinea, nici fereastra. Cele 659 de trimiteri începute după 40–120 de minute intră toate (+5,2%).
- **`windowFunnel` nu primește `DateTime64`.** Eroarea e „Illegal type DateTime64(3, 'UTC') of first argument of aggregate function windowFunnel”. Timpul intră ca număr: `toUInt64(toUnixTimestamp64Milli(ts))`, cu fereastra în milisecunde. Costă 14 ms pe 90 de zile.
- **Secundele ascund o capcană.** La 807 din cele 12.449 de trimiteri (6,5%), `submitting` și `submitted` cad în aceeași secundă.
  - Modul implicit le ia în orice ordine. Pe un exemplu mic, cu „trimis” la 400 ms înainte de „început”, pe secunde tot ajunge la pasul 3; pe milisecunde se oprește, corect, la pasul 2.
  - `strict_increase` le pierde (−6%).
  - Pe milisecunde, ambele moduri dau adevărul.

`queries/funnel.sql` face asta pentru 3 sau 4 pași și dă un rând pentru fiecare pas, și acolo unde nu s-a oprit nimeni. Pe chatul proactiv dă tot adevărul: 84.644 de sesiuni → 3.678 → 2.572 → 1.169.

## 3.4. Tablourile și citirea unui test A/B

`ab` e un tablou: o sesiune poate fi în mai multe experimente deodată. `ARRAY JOIN ab` face din fiecare eveniment câte un rând pe variantă. Citirea ia doar variantele unui experiment (`startsWith(arm, 'card_')`) și numără fiecare vizitator o dată pe variantă.

| Varianta | Expuși (au văzut cardul) | Au acceptat cardul | Rata | Interval Wilson 95% |
|---|---|---|---|---|
| `card_v1` | 28.251 | 1.650 | 5,84% | 5,57–6,12% |
| `card_v2` | 28.411 | 1.963 | 6,91% | 6,62–7,21% |

- **`queries/ab_readout.sql` dă exact adevărul,** iar intervalul calculat în SQL e cel din formula scrisă separat în Python.
- **Efectul pus de noi se vede.** Diferența e +1,07 puncte, cu intervalul 95% [0,67; 1,47], adică +18% relativ. Pe vizitator ratele sunt mai mari decât pe card (3,96% și 4,73% aici), pentru că un vizitator vede cardul în mai multe sesiuni.
- **Împărțirea e echilibrată:** 37.196 față de 37.496 de vizitatori (p = 0,27). Un dezechilibru aici ar însemna că atribuirea e stricată, nu că o variantă e mai bună.
- **Capcana:** numărați pe toate experimentele deodată, 56.662 de vizitatori dau 75.460 de perechi vizitator–variantă (de 1,33 ori), pentru că o treime e și în testul `offer`.
- **Ce nu face fișierul:** testul statistic. Acela e în modulul A/B al API-ului; fișierul dă cifrele de la care pornește.

## 3.5. Cuantilele întârzierii

Întârzierea dintre eveniment și sosirea lui la motor, pe 90 de zile, pe `bbc`. 4,8% din evenimente vin după mai mult de 30 de secunde, iar cel mai târziu după 48 de ore.

| Funcția | p50 | p95 | p99 | Timp |
|---|---|---|---|---|
| **`quantileExact`** (adevărul) | **763 ms** | **16.167 ms** | **1.378.559 ms** (23 min) | 30 ms |
| `quantile` | 756 | 14.874 (−8%) | 487.211 (−65%) | 17 ms |
| `quantileTDigest` | 763 | 18.521 (+15%) | 2.474.556 (+80%) | 41 ms |
| `quantileTiming` | 763 | 16.166 | **30.000 (−98%)** | 22 ms |
| `quantileBFloat16` | 760 | 16.128 | 1.376.256 (−0,2%) | 18 ms |

- **`quantileTiming` e făcut pentru timpi de încărcare.** Tot ce trece de 30 de secunde devine 30.000, iar coada noastră merge până la două zile.
- **`quantile` alege un eșantion la întâmplare.** Pe aceleași date, șase rulări au dat două valori diferite pentru p99, 404.789 și 487.211 (de cinci ori), ambele cu peste 60% sub cel adevărat.
- **`quantileBFloat16` a greșit cu cel mult 0,4%,** cât îi permit cei 8 biți de precizie. Nu ne trebuie încă: `quantileExact` durează 30 ms pe 90 de zile.

## 3.6. Ordinea dintr-o sesiune

Cum încep sesiunile: primele patru evenimente din fiecare din cele 140.659 de sesiuni, fără clicuri, câmpuri și evenimente tehnice.

| Cum | Sesiuni greșite | Timp |
|---|---|---|
| `groupArray(event)` după o subîntrebare cu `ORDER BY session_id, ts` | 0 (cu 1, 2, 8 și 16 fire) | 165 ms |
| **`arraySort(groupArray((ts, event)))`, apoi primele 4** | 0 | **103 ms** |
| `groupArraySorted(4)((ts, event))` | 0 | 344 ms |

- **`groupArray` a păstrat ordinea aici,** la orice număr de fire, dar documentația ClickHouse nu promite asta în general.
- **Sortarea perechilor nu depinde de nicio promisiune a lui ClickHouse și e și cea mai rapidă.** `groupArraySorted` a fost de 3,3 ori mai lent.
- **Două evenimente din aceeași milisecundă** ies ordonate după nume, nu după ordinea în care s-au întâmplat, pentru că `ts` are doar milisecunde. Dacă ordinea lor exactă contează, sortarea trebuie să includă și un număr de ordine trimis de SDK.
- **Pe primul loc** sunt sesiunile „pagină → card → pagină → pagină” (35.462), apoi patru pagini la rând (21.590).
- **Timpul dintre doi pași:** `minIf(ts, …)` pe fiecare pas și `dateDiff('millisecond', …)` între ele. De la deschiderea formularului la începutul trimiterii, mediana e de 483.300 ms (8 minute), pe 13.246 de sesiuni, exact ca în `truth`.

## Fișierele din `queries/`

Fiecare fișier primește parametri (`{site:String}`, `{from:Date}`, …) și are în antet o valoare de exemplu pentru fiecare: `-- param nume = valoare`. Motorul și panoul trimit parametri, nu text lipit în SQL.

| Fișier | Ce răspunde | Verificat | O săptămână | Toate datele (91 de zile calendaristice) |
|---|---|---|---|---|
| `daily_summary.sql` | vizitatori, sesiuni, evenimente și sesiunile cu pașii de bani, pe zi, în fusul orar cerut | totalul de evenimente | 16 ms | 79 ms |
| `funnel.sql` | până unde ajung sesiunile, pe 3 sau 4 pași, într-o fereastră | formularul și chatul, exact | 10 ms | 23–29 ms |
| `ab_readout.sql` | pe variantă: expuși, convertiți, rata, intervalul Wilson | exact; intervalul = Python | 38 ms | 33 ms |
| `arrival_lag.sql` | întârzierea pe zi: p50, p95, p99 exacte, câte peste 5 minute | rulează | 15 ms | 73 ms |
| `session_paths.sql` | cum încep sesiunile | = secțiunea 3.6 | 19 ms | 111 ms |
| `visitor_timeline.sql` | cronologia unui vizitator, prin proiecție, cu garda | 148 din 148 de evenimente, în ordine | — | 9 ms |

## Regulile pentru întrebări (din partea 3)

1. **Vizitatori și sesiuni unice: `uniqExact`.** O perioadă nu se adună din zile; se adună din stări (`uniqExactState`, `uniqExactMerge`).
2. **Un ecran, o întrebare:** `countIf` și `uniqExactIf` într-o singură trecere, cu lista de evenimente în `WHERE`.
3. **Pâlnii: `windowFunnel` pe sesiune,** cu timpul în milisecunde și fereastra în milisecunde. Nu numărăm evenimente și nu numărăm sesiuni pas cu pas.
4. **A/B: un experiment pe rând** (`startsWith(arm, prefix)`), vizitatorul o dată pe variantă, intervalul lângă fiecare rată. Testul statistic e în API.
5. **Cuantile: `quantileExact`.** Niciodată `quantileTiming` pentru întârzieri și niciodată `quantile` într-un raport care trebuie să iasă la fel de două ori.
6. **Ordinea:** se sortează perechile (`ts`, `event`). Nu ne bazăm pe `ORDER BY`-ul unei subîntrebări. La aceeași milisecundă, perechile ies după nume.
7. **Parametri, nu text lipit.** Fiecare fișier nou din `queries/` are antetul de parametri; CI îl rulează pe server ca `bbc_reader`.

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
