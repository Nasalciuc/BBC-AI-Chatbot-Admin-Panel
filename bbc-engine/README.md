# bbc-engine

Motorul de evenimente: primește evenimentele site-ului și ale widgetului pe `/e`, le verifică după contractul de evenimente și le scrie în `bbc.events`, în ClickHouse. Sunt punctele 1.1 și 1.3 din lista de tracking.

| Ce | Unde |
|---|---|
| Serverul ClickHouse, cu schema și cursul (părțile 1–6) | `clickhouse/`, serviciul `ClickHouse` din Railway |
| Verificările contractului: un eveniment intră, iese un rând sau un refuz. Se construiește și pentru WASM | `crates/bbc-core` |
| Serverul din spatele `/e` | `crates/bbc-engine` |
| Contractul de evenimente (registrul și tipurile generate) | `../contracts/events/` |

**Ce nu e făcut încă, și de ce:**
- Serviciul motorului pe Railway nu există. Îl creăm doar cu acordul tău.
- Domeniul `e.buybusinessclass.com` cere CNAME-ul de la IT.
- Paginile `businessclass-tickets.com` nu primesc vizitator până nu au o adresă a motorului pe site-ul lor (vezi cookie-ul, mai jos). Hotărârea e a ta.
- SDK-ul `bbc-track` (1.2) și rularea în umbră față de PostHog (1.4) vin după.
- Până atunci, widgetul trimite la PostHog, ca azi.
- Nicio pagină nu trimite încă la `/e`. Ce spune acest README despre pagină e ce trebuie să facă SDK-ul `bbc-track`: să retrimită un lot primit cu 503 sau a cărui conexiune s-a pierdut fără răspuns, și să împartă un lot primit cu 413. Fără asta, un eveniment refuzat se pierde.

## `/e`

Corpul e JSON. `navigator.sendBeacon` îl poate trimite și ca `text/plain`.

```json
{
  "sent_at": "2026-12-08T09:59:59.500Z",
  "utm": {"source": "google", "medium": "cpc", "campaign": "usa-europe"},
  "events": [
    {"event_id": "0193a9b2-7c3e-7d4f-8a1b-2c3d4e5f6a7b", "ts": "2026-12-08T09:59:58.250Z", "site": "bbc",
     "event": "chat_channel_given", "session_id": "0193a9b2-0000-7000-8000-000000000001",
     "page": "/business-class-flights/frankfurt", "consent": "granted",
     "pos": "route.hero.form", "ab": ["form_left:fl_a"], "props": {"tunnel": "sales", "channel": "email"}}
  ]
}
```

Răspunsul spune ce a fost luat:

```json
{"accepted": 1, "duplicates": 0, "refused": [], "retry": false}
```

| Status | Înseamnă |
|---|---|
| 200 | Lotul a fost citit. `refused` numește fiecare eveniment refuzat și motivul. |
| 503 | Un eveniment „bani”, bufferul plin sau un eveniment nou când motorul ține deja câte id-uri poate n-a fost scris. Pagina trebuie să retrimită lotul; ce s-a scris deja nu se scrie de două ori. |
| 400 | Corpul nu e un lot, sau are 0 ori peste 200 de evenimente. |
| 413 | Corpul are peste 64 KB. Vine cu antetele CORS ale paginii, ca pagina să-l poată citi: pagina trebuie să împartă lotul, nu să-l retrimită la fel. |
| 403 | Pagina nu e în `ENGINE_ALLOWED_ORIGINS`. |
| 204 | Agentul e un robot. Nu se scrie nimic. |

### Ce face cu fiecare eveniment (`bbc_core::check`)

- **Plicul hotărăște.** Un eveniment fără `event_id`, `ts`, `site`, `event`, `session_id`, `page` sau `consent` care să poată fi citit e refuzat și numărat. `ts` e text. Un număr e refuzat, pentru că ClickHouse ar citi milisecundele ca secunde și ar ieși anul 58905 (partea 5).
- **Numele.** Se primesc și numele din PostHog, cât timp widgetul le trimite pe acelea, și se scriu cu numele din contract. Le numărăm separat.
- **Ceasul.** Diferența dintre sosire și `sent_at` corectează ceasul browserului. Un `ts` mai vechi de 7 zile sau cu peste 5 minute în viitor devine ora sosirii și se numără (regula 3 din partea 2).
- **Câmpurile de călătorie.** `route_from`, `route_to`, `cabin` și `passengers` se scriu doar pe evenimentele marcate `trip`. O valoare greșită se golește și se numără, iar evenimentul se păstrează. `passengers` are maximum 9, pentru că 300 ar deveni 44 fără eroare.
- **Props.** Un prop pe care contractul nu-l cunoaște, sau unul de alt tip, se scoate din eveniment și se numără. Evenimentul rămâne: un lead nu se pierde niciodată din cauza unui prop.
- **Datele personale.** Un email oriunde într-un text (și scris codat, `alice%40example.com`, cum îl duce un query string), sau un text care e un număr de telefon, se înlocuiește și se numără. Un număr de telefon în mijlocul unui text mai lung nu e căutat, pentru că o referință ca `Q-2026-120345` arată la fel. Un id (tipul `id` din contract: `lead_id`, `request_id`, `quote_ref`) pierde doar emailul: un id de zece cifre e al cererii, nu un telefon. Contractul ține datele de contact afară din props, iar motorul e plasa de sub el.
- **Pagina.** Rămâne doar calea. Adresa și query string-ul se scot. Din cale se scoate doar un email: o cale din cifre (`/2026/12/08/09`) e o dată sau un id, nu un telefon.

### Vizitatorul, consimțământul și locul

- **Cookie-ul.** `bbc_vid` e un cookie first-party, `HttpOnly`, `Secure` și `SameSite=Lax`, valabil 400 de zile. Se pune doar când cel mai nou consimțământ din lot e `granted`.
  - **Doar pentru paginile site-ului motorului.** Un browser păstrează și trimite un cookie `SameSite=Lax` doar unei pagini a aceluiași site. `businessclass-tickets.com` trimite la `e.buybusinessclass.com`, un alt site, deci nu poate păstra nici `bbc_vid`, nici `bbc_cw_<ora>`. Până la review, motorul îi făcea un vizitator nou la fiecare lot, iar un vizitator ieșea în atâtea câte loturi trimitea (CodeRabbit #321). Acum, pentru o pagină care nu poate păstra cookie-urile, motorul nu face vizitator și nu pune niciun cookie: rândurile ei pleacă ca ale sesiunii, ca fără consimțământ, iar răspunsurile se numără (`consent.cookies_not_kept`). Retragerile ei se țin după sesiune, ca toate.
  - Cine poate păstra cookie-urile spune browserul, în `Sec-Fetch-Site` (`same-origin` sau `same-site` da, `cross-site` nu). Un browser prea vechi ca să-l trimită e judecat după site-urile motorului (`ENGINE_COOKIE_SITES`): pagina din `Origin` și adresa la care a venit cererea (`Host`) trebuie să fie ale aceluiași site dintre ele. O cerere fără `Origin` (un server), sau la o adresă a niciunui site din listă, nu primește cookie, iar una care aduce deja cookie-ul motorului îl păstrează.
  - Ca paginile `businessclass-tickets.com` să aibă vizitator, au nevoie de o adresă a motorului pe site-ul lor, de exemplu `e.businessclass-tickets.com`, un CNAME către același motor. Browserul spune atunci `same-site`, iar motorul pune cookie-urile fără nicio schimbare de cod sau de setare: lista implicită are deja ambele site-uri, deci și un browser vechi e judecat corect. Fiecare site își are vizitatorii lui. Un cookie `SameSite=None` (third-party) nu e o cale: Safari și Firefox îl blochează, iar un vizitator urmărit de la un site la altul e tocmai ce designul consimțământului evită.
  - Hotărăsc doar evenimentele pe care verificările le primesc, cu un `ts` care poate fi citit și cu un consimțământ pe care contractul îl cunoaște (`unknown`, `granted`, `denied`, `essential`). Ora sosirii ar face un lot vechi să pară nou, iar un eveniment refuzat (un nume pe care contractul nu-l știe, de exemplu) nu pune vizitatorul și nu dă la o parte o retragere. Excepția e refuzul, partea sigură: un `denied` cu ora și consimțământul citibile e o retragere, oricare ar fi evenimentul care îl duce. Un lot fără niciunul nu schimbă niciun cookie.
  - „Cel mai nou” e după ceasul paginii, nu după locul în lot. La aceeași oră decide cel mai prudent: refuzul înaintea oricărui alt consimțământ, oricare altul înaintea lui `granted`.
  - Când consimțământul e retras, cookie-ul se șterge, iar un cookie `bbc_cw_<ora>` ține ora retragerii, după ceasul paginii, în numele lui (doar ora, niciodată vizitatorul). Un lot cu consimțământ dat înainte de cea mai nouă dintre ele, trimis din nou mai târziu, nu mai pune cookie-ul. Un consimțământ dat după ea îl pune din nou.
  - Cel mai nou refuz din lot e o retragere orice ar veni după el, și un `granted` mai nou. Rândurile date înaintea lui care încă așteaptă (în buffer, pe o căutare) pierd vizitatorul, iar `granted`-ul mai nou pune cookie-ul, alături de cookie-ul retragerii.
  - Fiecare rând cu consimțământ dat e judecat la ora lui, nu la cea a celui mai nou consimțământ din lot: după o retragere la :55, un lead dat la :50 e doar al sesiunii, iar unul dat la :58 păstrează vizitatorul. Cookie-ul răspunsului urmează tot cel mai nou consimțământ.
  - Câte un cookie pe retragere, nu unul a cărui valoare se schimbă: browserul aplică răspunsurile în ordinea în care îi sosesc, iar un răspuns întârziat ar pune o oră mai veche peste una mai nouă. Așa, un răspuns întârziat doar își adaugă cookie-ul lui, iar cea mai nouă oră rămâne.
  - Fiecare răspuns care hotărăște cookie-urile le șterge pe cele mai vechi decât cea mai nouă pe care o primește. Pe aceea n-o șterge niciun consimțământ. Motorul citește cel mult 16, pe cele mai noi.
  - Cookie-urile răspunsului se hotărăsc după scrieri. Un lot cu consimțământ dat poate încă aștepta `INSERT`-ul unui lead când pagina retrage consimțământul. Răspunsul retragerii ajunge primul, iar al lead-ului, venit ultimul, ar pune cookie-ul la loc. De aceea motorul ține minte 5 minute retragerile auzite, după vizitator și după sesiune. Un lot e căutat după vizitatorul lui și după fiecare sesiune pe care o numesc evenimentele lui, nu doar după cea a celui mai nou consimțământ: o retragere trimisă fără cookie e știută doar după sesiunea ei, iar un lot poate ține două sesiuni ale aceluiași browser.
  - Înainte de scrieri: un consimțământ dat înaintea unei retrageri auzite nu contează, iar rândurile lotului sunt doar ale sesiunii. Așa e prins și un lot trimis din nou cât răspunsul retragerii n-a ajuns în browser, sau dacă nu ajunge deloc.
  - Înaintea fiecărui `INSERT`: niciun `INSERT` nu pornește cu vizitatorul unei retrageri pe care motorul a auzit-o. Un rând dat cu consimțământ poate aștepta: în buffer până la lotul următor (la fiecare `ENGINE_BATCH_SECONDS`, implicit 30 de secunde, cel mult 240), și mai mult cât timp un lot din fața lui se reîncearcă; pe căutarea dinaintea unui lead; pe reîncercarea unui lot; sau după un alt `INSERT` al aceleiași cereri. De aceea fiecare rând își ține minte consimțământul pe care stă (ora lui și cheile lotului), iar motorul întreabă din nou chiar când `INSERT`-ul e admis. Un rând al cărui consimțământ a fost retras între timp se scrie doar ca al sesiunii. Coloana `consent` rămâne ce a spus pagina atunci.
  - Admiterea și retragerile trec prin aceeași poartă. Rândurile unui `INSERT` sunt întrebate ultima oară sub poartă; o retragere se notează doar când niciun `INSERT` nu e admis chiar atunci. Deci o retragere vine fie înaintea întrebării, și rândurile pierd vizitatorul, fie după admitere, și `INSERT`-ul e deja în curs. Niciodată între două rânduri ale aceluiași `INSERT`. Poarta se lasă înainte ca `INSERT`-ul să plece, așa că o retragere nu așteaptă niciodată după ClickHouse, doar câteva milisecunde.
  - Rândurile date cu consimțământ și trimise doar ca ale sesiunii, pentru că motorul a auzit retragerea înainte (cât au așteptat sau înainte să vină cererea lor), se numără (`rows_visitor_withheld`) abia după ce ClickHouse confirmă `INSERT`-ul care le-a dus așa. Nu se numără un rând refuzat (503), nici unul găsit deja în tabel la o reîncercare, care nu mai trimite nimic. Un lot mai vechi decât cookie-ul de retragere al browserului nu intră aici: acolo browserul știa de retragere, nu motorul.
  - Contorul numără ce a trimis motorul și a confirmat ClickHouse, nu ce a păstrat tabelul. Dacă o încercare de dinainte, trimisă cu vizitatorul, a expirat și a ajuns în tabel abia după căutarea reîncercării, ClickHouse ia reîncercarea drept dublură (același token) și păstrează prima copie, cu vizitator. Cazul e rar, iar răspunsul nu i-l arată motorului.
  - Cât așteaptă, și când ClickHouse e căzut: motorul uită o retragere după 5 minute, iar ClickHouse poate lipsi mai mult. De aceea banda „rest” întreabă toate rândurile care așteaptă, din lot și din buffer, înaintea fiecărei întrebări către ClickHouse: înaintea fiecărei părți din căutarea unui lot (câte 1.000 de id-uri, oricât de mare e lotul) și când `INSERT`-ul e admis. Într-o încercare, două întrebări sunt la cel mult un răspuns distanță (15 s, timpul de așteptare al clientului); între încercări, la ultimul răspuns al încercării plus un `ENGINE_BATCH_SECONDS`. Retragerea ajunge deci pe rând cu mult înainte să fie uitată. De aceea `ENGINE_BATCH_SECONDS` e cel mult 240; cu mai mult, motorul nu pornește. Iar motorul nu se construiește dacă 240 de secunde, două răspunsuri și încă 10 secunde pentru munca lui ajung la cele 5 minute. `ENGINE_BATCH_ROWS` nu mai contează aici: un lot de 50.000 de rânduri înseamnă 50 de căutări, dar rândurile sunt întrebate înaintea fiecăreia.
  - Rândurile scrise, sau al căror `INSERT` e deja în curs, păstrează vizitatorul: au fost date cu consimțământ. Scoaterea lor din tabel e ștergerea vizitatorului (partea 6 a cursului), nu treaba motorului.
  - După scrieri: un consimțământ dat înaintea unei retrageri auzite între timp nu pune cookie-ul.
  - În toate cazurile, răspunsul adaugă cookie-ul celei mai noi retrageri auzite și se numără (`cookies_held_back`). Registrul ține pentru un singur proces de motor.
  - Ștergerea cookie-ului `bbc_vid` nu poate fi ordonată. Răspunsul unei retrageri de la :55, aplicat de browser după răspunsul unui `granted` de la :58 trimis între timp, șterge și cookie-ul acestuia, iar următorul `granted` al vizitatorului face unul nou. Ies doi vizitatori din unul, niciodată un vizitator păstrat peste o retragere.
  - Limitele registrului. O retragere e ținută 5 minute de când a fost auzită (până la 6, pentru că registrul uită câte un minut întreg). Dacă răspunsul ei nu ajunge niciodată în browser, un consimțământ mai vechi trimis din nou după aceea poate pune `bbc_vid` la loc. Registrul ține cel mult 100.000 de vizitatori și sesiuni. Când e plin, o retragere a unui vizitator sau a unei sesiuni noi nu e ținută (`withdrawals_not_kept`), iar un lot cu consimțământ dat care încă își așteaptă scrierea poate pune `bbc_vid` chiar în cele 60 de secunde. Protecția rămâne atunci cookie-ul `bbc_cw_<ora>`, de îndată ce răspunsul retragerii a ajuns în browser.
  - Fără consimțământ, vizitatorul e doar sesiunea lui: nimic nu-i leagă două sesiuni.
  - Safari scurtează la 7 zile cookie-urile puse de un subdomeniu care trimite la alt IP decât site-ul. E o limită a lui `e.buybusinessclass.com` pe Railway, nu a codului.
- **Țara și orașul.** Vin din antetele de geolocalizare ale gazdei (`cf-ipcountry`, `cf-ipcity` și altele, configurabile). Orașul ajunge doar pe `session_started`. IP-ul nu se păstrează nicăieri.
- **Campania.** `utm` e la nivel de lot: textul se curăță de spații și trece la litere mici. Așa, „google ” și „Google” sunt aceeași sursă. O valoare care e un email, scris simplu sau codat ca într-un link (`alice%40example.com`), sau un număr de telefon scris ca atare (cu „+”, spații sau liniuțe), se scoate. Un șir simplu de cifre rămâne, pentru că e id-ul campaniei.
- **Dispozitivul și roboții.** Se citesc din user agent.

### Benzile (regulile din părțile 2 și 5)

- **„bani”** (`category: money`: un lead sau drumul spre el).
  - Un `INSERT` pe eveniment, imediat, cu `insert_deduplication_token = event_id`.
  - Pagina primește răspunsul abia după ce rândul e scris.
  - Înainte de `INSERT`, motorul întreabă tabelul dacă are deja evenimentul. Așa, un rând pe care ClickHouse l-a luat, dar al cărui răspuns s-a pierdut, nu se scrie a doua oară când pagina îl trimite din nou. Tokenul singur nu ajunge: ClickHouse ține ultimele 1.000 de blocuri ale tabelului (vreo șapte ore la ritmul nostru) și doar în aceeași partiție lunară. Dacă întrebarea eșuează, `INSERT`-ul nu pleacă: pagina primește 503 și trebuie să trimită din nou.
  - Căutarea (`crates/bbc-engine/sql/money_lookup.sql`) nu are limită de timp. O copie trimisă după zile poate primi altă oră decât prima scriere: un `ts` mai vechi de 7 zile devine ora sosirii. Caută după primele două coloane ale cheii de sortare (site, eveniment), apoi după id, în toate lunile pe care le ține tabelul. Jobul CI `clickhouse` rulează același fișier pe serverul adevărat, cu `force_primary_key`.
  - O copie sosită cât primul `INSERT` încă așteaptă răspuns primește 503 („trimite din nou”), nu „luat”: scrierea aceea poate încă să eșueze. Dacă cererea primului se întrerupe (pagina s-a închis), evenimentul nu rămâne „în scriere”, iar copia lui se scrie.
  - O cerere are cel mult 60 de secunde pentru evenimentele ei „bani” (o căutare și un `INSERT` fiecare, cel mult 15 s fiecare). Cele rămase primesc 503 („trimite din nou”) și se numără (`money.out_of_time`). Unul tăiat cât aștepta poate să fi fost scris; copia lui e căutată întâi, ca oricare. Retragerile se țin 5 minute, mult peste cele 60 de secunde, deci fiecare răspuns își hotărăște cookie-urile cât ele sunt încă știute. Excepția e registrul plin (vezi limitele registrului, mai sus).
- **„rest”.**
  - Un lot la fiecare `ENGINE_BATCH_SECONDS` (implicit 30 de secunde) sau la `ENGINE_BATCH_ROWS` rânduri (implicit 5.000), ce vine întâi. Tokenul e hash-ul `event_id`-urilor.
  - Un buffer plin se scrie lot după lot, și după un lot găsit deja în tabel la o reîncercare: runda pornită de bufferul plin nu se oprește acolo, ca să aștepte următoarea bătaie.
  - Un lot care n-a intrat se retrimite cu aceleași rânduri și același token, așa că ajunge o singură dată. Singurul lucru care se poate schimba la o reîncercare e vizitatorul unui rând, dacă a fost retras între timp (vezi consimțământul, mai sus); tokenul e făcut din id-uri, deci rămâne.
  - **Un lot pe care ClickHouse îl refuză mereu ține banda pe loc, cu bună știință.** Motorul nu aruncă rânduri pe care ClickHouse le refuză. Cauza realistă e tabelul ieșit din pas cu contractul motorului: un motor nou pornit înaintea migrației lui, o coloană schimbată. Atunci ClickHouse refuză orice lot la fel, deci și următorul. Rândurile aruncate s-ar pierde toate, până la reparare. Un rând refuzat singur, deși a trecut verificările, ar fi un defect al verificărilor: ele dau doar rânduri pe care tabelul le păstrează așa cum sunt (în CI, `check_engine_rows` și cazurile din `check_input`).
    - Lotul și rândurile din spatele lui așteaptă deci reparația, oricât ar dura: bufferul mărginește câte rânduri ține, nu cât așteaptă. Peste `ENGINE_BUFFER_ROWS`, rândurile noi primesc 503 și se numără (`rest.rows_refused_full`). Pagina trebuie să le retrimită mai târziu: e o cerință pentru SDK-ul `bbc-track`, iar până la el nicio pagină nu trimite la `/e` (vezi mai sus). Un rând ținut se pierde dacă motorul se oprește înainte de reparare, iar mesajul de ieșire spune câte.
    - Se vede: `status` e `degraded` cât ultima scriere a benzii a eșuat, oricât ar scrie între timp banda „bani”, iar `rest.failing_since_ms` spune de când. Ce anume spun `clickhouse.last_error` și logul, acolo cu mesajul lui ClickHouse.
    - Operatorul aduce tabelul și motorul în pas: aplică migrația sau repune motorul de dinainte. Lotul intră atunci, iar restul îl urmează. Un restart scapă de rândurile ținute: pleacă odată cu procesul, iar mesajul de ieșire spune câte (CodeRabbit #321).
  - Un lot ține rândurile unei singure luni, partiția tabelului, și cel mult 8 MiB (și cel mult 100.000 de rânduri), deci încape într-un singur bloc al `INSERT`-ului. ClickHouse parsează un `INSERT` în bucăți de 10 MiB (`min_chunk_bytes_for_parallel_parsing`; parsarea în paralel e pornită implicit) și promite un singur bloc doar sub o bucată. Motorul nu se construiește dacă lotul ar putea trece de ea. Jobul CI `clickhouse` citește setările serverului așa cum le are `bbc_engine` și trimite un lot de aproape 8 MiB, care trebuie să iasă o singură parte dintr-un singur bloc (`check_one_block`). ClickHouse îl scrie astfel ca o singură parte, întreg sau deloc. Un lot pe două luni ar fi două părți: una putea intra abia după căutarea reîncercării, cât cealaltă era găsită, iar rândurile rămase plecau cu un token nou și se scriau de două ori. Rândurile altei luni, și cele peste mărimea lotului, își păstrează locul în buffer pentru loturile următoare.
  - O scriere eșuată poate să fi intrat totuși, cu răspunsul pierdut, iar tokenul ține doar cât îl păstrează ClickHouse. Nimic nu limitează câte alte scrieri vin până la reîncercare. De aceea, un lot încercat deja e căutat întâi în tabel, la fiecare reîncercare. Un rând e căutat după copia lui: id-ul cu `ts`-ul și `lag_ms`-ul cu care a venit, deci clipa în care a ajuns la motor (`sql/batch_lookup.sql`). Pe aceasta o scrie doar o încercare a lotului. O copie a aceluiași eveniment adusă de o cerere mai veche (pagina l-a trimis din nou după o zi, când motorul îi uitase id-ul) a venit la altă oră: nu e rândul lotului și nu e găsită. Luată drept lotul, ar fi ținut pe loc pentru totdeauna celelalte rânduri ale lui. Un singur rând găsit înseamnă tot lotul scris, pentru că lotul e o singură parte: lotul se încheie și nu mai pleacă nimic. Niciun rând găsit: lotul pleacă din nou exact cum era, aceleași rânduri cu același token, așa că o încercare care intră abia acum e păstrată o singură dată. Căutarea numește câte 1.000 de rânduri (vreo 80 KB de interogare), ca să rămână mult sub `max_query_size`, iar încercarea veche poate intra între două părți ale ei: primele nu găsesc nimic, o parte de mai târziu găsește rândurile ei. Lotul e tot întreg în tabel; a lua doar rândurile găsite și a trimite restul cu un token nou le scria pe acelea de două ori. Prima parte care găsește rânduri încheie căutarea. Dacă o parte a căutării eșuează înainte, lotul așteaptă următoarea încercare.
  - La oprire (SIGTERM), motorul are `ENGINE_SHUTDOWN_SECONDS` de la semnal pentru tot: răspunde cererilor în curs (un lead își așteaptă `INSERT`-ul), apoi scrie ce e în buffer și încearcă din nou dacă ClickHouse nu-l ia.
  - Fiecare încercare, și runda obișnuită în curs când vine semnalul, se taie la termen. La termen sau după el nu mai pornește nicio scriere, nici după o căutare care se termină chiar atunci.
  - După ce serverul a răspuns cererilor în curs, sau la termen, bufferul nu mai primește rânduri. Rândurile unei cereri care încă rulează se refuză și se numără (`rest.rows_refused_stopping`). Ce e în buffer atunci e tot ce mai e de scris.
  - O cerere care încă rulează la termen nu primește neapărat 503: procesul poate ieși înainte să-i răspundă. Pagina trebuie să retrimită orice lot a cărui conexiune s-a pierdut fără răspuns, la fel ca după un 503.
  - Ce rămâne nescris: motorul scrie în log câte rânduri n-au fost confirmate, câte n-au plecat deloc și câte erau într-un lot încercat deja (acelea pot fi totuși în tabel, cu răspunsul pierdut), și iese cu cod de eroare, nu cu 0. Rândurile găsite în tabel de o parte a căutării nu se mai numără, chiar dacă o parte de după ea eșuează. Pe Railway, `RAILWAY_DEPLOYMENT_DRAINING_SECONDS` trebuie să fie cu câteva secunde peste `ENGINE_SHUTDOWN_SECONDS`, altfel procesul e oprit înainte.
  - Peste `ENGINE_BUFFER_ROWS`, rândurile noi se refuză și se numără (`rest.rows_refused_full`), iar pagina primește 503.
- **Dublurile.** Motorul ține minte fiecare `event_id` luat cel puțin o zi. Un eveniment trimis de două ori se scrie o singură dată.
  - Id-urile stau pe ora în care au venit, iar o oră pleacă abia când și ultima ei milisecundă are o zi întreagă. Un id e ținut deci între 24 și 25 de ore. Cu ora scoasă la 24 de ore de la începutul ei, un id venit la 00:59 pleca după 23 de ore, iar o copie retrimisă în ziua lui se scria a doua oară.
  - Ține cel mult 1.000.000 de id-uri deodată (vreo 70 MB). Peste, un eveniment nou nu e luat: primește 503 și se numără (`ids_full`), iar pagina trebuie să-l retrimită după ce trece cea mai veche oră. Un id ținut nu e scos niciodată înainte de ziua lui, pentru că o copie retrimisă s-ar scrie de două ori.

`INSERT`-ul trimite `input_format_skip_unknown_fields = 0`: un câmp pe care tabelul nu-l are dă eroare și nu se pierde fără urmă. Nu folosim niciodată `input_format_allow_errors_*`.

## `/health`

Totul se numără: cererile, evenimentele luate și dublurile, evenimentele noi nepreluate pentru că motorul ține deja câte id-uri poate (`ids_full`), roboții, paginile refuzate, corpurile greșite (și cele peste 64 KB), refuzurile pe motive și ce s-a schimbat. Benzile au contoarele lor:
- „bani”: rânduri scrise și eșuate, rânduri găsite deja în tabel (`already_written`), căutări eșuate (`lookups_failed`), copii sosite cât primul `INSERT` aștepta (`resent_while_writing`), evenimente rămase după cele 60 de secunde ale cererii (`out_of_time`) și de când eșuează scrierile benzii (`failing_since_ms`, `null` cât ultima a reușit);
- „rest”: rânduri și loturi scrise, loturi eșuate, rânduri refuzate pentru că bufferul era plin (`rows_refused_full`) sau la oprire (`rows_refused_stopping`), rânduri găsite deja în tabel (`rows_already_written`), căutări eșuate (`lookups_failed`), rânduri în buffer (`buffered`) și în lotul încă nescris (`pending`, și cât ClickHouse n-a răspuns), clipa în care motorul a primit cel mai vechi rând pe care îl mai ține, în buffer sau în acel lot (`oldest_waiting_ms`, ms din 1970, UTC; `null` când nu ține niciunul), și de când eșuează scrierile benzii (`failing_since_ms`, `null` cât ultima a reușit). Ștergerea unui vizitator o așteaptă: rulează abia când e `null` sau după începutul ei (`clickhouse/README.md`, 6.2). Niciunul dintre cele două contoare de refuz nu numără rânduri pierdute: un rând refuzat n-a fost luat, iar pagina îl trimite din nou. `buffered` și `pending` se citesc împreună, sub lacătul bufferului, așa că un lot tăiat chiar atunci nu e numărat de două ori;
- consimțământul: răspunsuri cu consimțământ dat care n-au pus cookie-ul pentru că motorul auzise o retragere a vizitatorului sau a sesiunii, înainte de cerere sau cât era în curs (`cookies_held_back`; un consimțământ oprit doar de cookie-ul de retragere al browserului nu intră aici), retrageri nepăstrate, la un șuvoi de peste 100.000 (`withdrawals_not_kept`), răspunsuri cu un consimțământ către o pagină a altui site decât al motorului, care nu poate păstra cookie-urile, deci fără vizitator (`cookies_not_kept`), și rânduri date cu consimțământ, dar trimise doar ca ale sesiunii, pentru că motorul a auzit retragerea înainte să le fie admis `INSERT`-ul (`rows_visitor_withheld`, numărate abia după ce ClickHouse confirmă `INSERT`-ul; vezi mai sus ce nu se numără).

`status` spune, pentru fiecare bandă, dacă ClickHouse a răspuns ultima dată când banda l-a întrebat ceva, nu doar dacă a scris:
- `degraded`: ultimul rezultat al uneia dintre benzi e un eșec, al unui `INSERT` sau al unei căutări (cea dinaintea unui lead, ori cea a unui lot încercat deja). Fiecare bandă își ține rezultatul: un lead scris nu ascunde un lot care tot eșuează, nici un lot scris un lead care eșuează. Înainte, ambele benzi notau într-un singur loc, iar un lead scris arăta `ok` cu lotul încă refuzat (CodeRabbit #321). `money.failing_since_ms` și `rest.failing_since_ms` spun de când eșuează fiecare;
- `ok`: ultimul rezultat al fiecărei benzi e o reușită, adică un `INSERT` luat sau o căutare care a găsit rândurile deja în tabel și n-a mai scris nimic. Deci `ok` nu înseamnă neapărat „s-a scris acum”; câte rânduri s-au scris se vede în `written`, `rows_written` și în contoarele `already_written`.
- `ok` e și starea de la pornire, înainte ca vreo bandă să fi întrebat ClickHouse ceva: atunci `clickhouse.last_ok_ms` și `clickhouse.last_error` sunt amândouă `null`. Deci `ok` nu e o verificare a legăturii cu ClickHouse. Un motor proaspăt pornit spune `ok` și cu ClickHouse oprit, până la primul rezultat.

O căutare reușită care nu găsește nimic nu schimbă `status`: îl schimbă `INSERT`-ul care urmează. Fiecare rezultat se notează întreg, sub un singur lacăt, în ordinea în care scrierile îl publică.

`clickhouse.last_error.error` spune ce întrebare a eșuat și cum, în cuvinte fixe: de exemplu `money lookup: clickhouse unreachable` sau `batch insert: clickhouse status 503`. Un `INSERT` e confirmat doar de un răspuns 2xx citit întreg și fără text (spațiile albe nu contează ca text): ClickHouse poate scrie o eroare după un 200 deja trimis, iar un răspuns tăiat pe drum nu dovedește nimic. Atunci eroarea e `clickhouse error after its 200` sau `clickhouse answer cut`, iar lotul așteaptă reîncercarea, a cărei căutare știe dacă a intrat. Textul erorii numește adresa ClickHouse, interogarea și, la o căutare, id-ul evenimentului: el merge doar în log, la eșec. `/health` răspunde oricui întreabă.

## Setările

| Variabila | Implicit | Ce e |
|---|---|---|
| `CLICKHOUSE_URL` | (obligatorie) | interfața HTTP, de exemplu `http://clickhouse.railway.internal:8123`: doar adresa. Un utilizator, o parolă sau un query în ea opresc pornirea, fără ca mesajul să arate URL-ul; utilizatorul și parola vin în `CLICKHOUSE_USER` și `CLICKHOUSE_PASSWORD` |
| `CLICKHOUSE_USER` / `CLICKHOUSE_PASSWORD` | `bbc_engine` / (obligatorie) | utilizatorul cu `INSERT` și `SELECT` pe `bbc.*`. Parola se citește întocmai, cu spațiile de la capete: serverul o ia la fel din `CH_ENGINE_PASSWORD` |
| `ENGINE_TABLE` | `bbc.events` | |
| `ENGINE_ALLOWED_ORIGINS` | cele patru adrese ale BBC și BCT | paginile care pot trimite din browser |
| `ENGINE_COOKIE_SITES` | `buybusinessclass.com,businessclass-tickets.com` | site-urile motorului: pentru un browser care nu trimite `Sec-Fetch-Site`, o pagină își păstrează cookie-urile doar când adresa motorului e pe site-ul ei |
| `ENGINE_BATCH_SECONDS`, `ENGINE_BATCH_ROWS` | 30, 5.000 | banda „rest”; cel mult 240 de secunde (vezi consimțământul) și cel mult 100.000 de rânduri (un lot e un singur bloc al `INSERT`-ului) |
| `ENGINE_BUFFER_ROWS` | 200.000 | maximum de rânduri care așteaptă |
| `ENGINE_SHUTDOWN_SECONDS` | 20 | toată oprirea, de la semnal: cererile în curs și scrierea bufferului |
| `ENGINE_COUNTRY_HEADERS`, `ENGINE_CITY_HEADERS` | `cf-ipcountry,…`, `cf-ipcity,…` | antetele de geolocalizare, în ordine |
| `PORT` | 8080 | |

O setare care nu poate fi citită oprește pornirea, pentru că un motor care pornește cu o setare greșită pierde evenimente fără niciun semn. La fel când nici SIGTERM, nici SIGINT nu pot fi urmărite: motorul n-ar mai putea să se oprească scriindu-și bufferul. Unul care nu poate fi urmărit e scris în log, iar celălalt rămâne; eșecul lui nu e luat drept oprire. Parola ClickHouse nu apare în nicio afișare a setărilor, iar din `CLICKHOUSE_URL` se arată doar schema, gazda și portul. Logurile sunt JSON, cu nivelul real, forma pe care o citește Railway.

## Testele

```
cargo test                                                   # 43 bbc-core + 1 rânduri de referință + 25 dubluri, retrageri, setări, /health și erorile ClickHouse + 1 semnalele de oprire + 77 /e + 6 răspunsuri tăiate, confirmarea unui INSERT și căutarea unui lot
cargo build -p bbc-core --target wasm32-unknown-unknown      # în CI
BBC_WRITE_FIXTURES=1 cargo test -p bbc-core --test golden    # rescrie rândurile de referință
```

- **`crates/bbc-core/tests/golden.rs`** păstrează în `clickhouse/tests/fixtures/engine_rows.jsonl` rândurile pe care le construiesc verificările.
- **Jobul CI `clickhouse`** le trimite serverului adevărat exact cum le trimite motorul (`check_engine_rows`). Le citește înapoi valoare cu valoare și verifică că lotul trimis de două ori cu același token e păstrat o singură dată. Tot acolo rulează căutarea „bani” a motorului (`sql/money_lookup.sql`) ca `bbc_engine`, cu `force_primary_key`: găsește un lead scris în altă lună decât copia lui și nimic pentru un id nescris. Și căutarea unui lot (`sql/batch_lookup.sql`), completată cum o completează motorul: găsește rândurile după copiile lor (id, `ts`, `lag_ms`), nu aceleași evenimente aduse o zi mai târziu, și nimic pentru un id nescris. `check_one_block` citește `BATCH_BYTES` și `MAX_BATCH_ROWS` din `config.rs` și verifică două lucruri: setările serverului nu taie un asemenea lot în mai multe blocuri, iar un lot de aproape 8 MiB iese o singură parte dintr-un singur bloc.
- **Jobul CI `engine`** rulează formatul, clippy, testele, compilarea WASM și imaginea Docker.
