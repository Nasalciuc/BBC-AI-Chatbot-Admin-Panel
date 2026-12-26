# Evaluarea căutării în KB

Un test spune că codul face ce a fost scris să facă. Evaluarea asta spune cât de bine găsește căutarea ce întreabă
clienții cu adevărat, și ce parte din ce întreabă ei există de fapt în KB.

## Ce citește

- **`kb_snapshot.json`**: KB-ul din baza de date, adică ce arată panoul de admin, așa cum îl avea producția într-o
  zi: toate intrările active, cuvânt cu cuvânt. Este exact ce întoarce `snapshot.sql`, salvat neschimbat.
- **`scripts/seed_faq.py`**: 29 de răspunsuri FAQ pe care un script le-a scris direct în indexul de căutare, pe
  4 mai 2026. Nu sunt în nicio tabelă și nu apar în panoul de admin, dar căutarea din producție le livrează ca pe
  orice intrare. Evaluarea le citește din lista scriptului (îl parsează, nu îl rulează) și caută peste amândouă.
- **`questions.jsonl`**: mesaje, câte unul pe linie, fiecare cu intrările care îi răspund. Trei surse:
  - `chat`: un eșantion aleator din întrebările scrise de clienți, citite una câte una;
  - `prod_hit`: ce scrisese clientul când căutarea din producție a pus o intrare în fața modelului;
  - `written`: câte două întrebări directe pentru fiecare intrare, scrise pentru acest fișier.

Pe fiecare linie: `expect` (intrările care răspund; una găsită ajunge), `allow` (intrări despre același subiect: nu
se pun nici la plus, nici la minus), `topic` (despre ce e mesajul, ca să numărăm ce întreabă clienții și n-are
intrare) și, unde se știe, `prod_delivered`: câte intrări a livrat căutarea din producție la exact aceste cuvinte.

## Ce nu intră în fișiere

Niciun e-mail, niciun telefon, niciun link, niciun număr de trei cifre sau mai mult într-un mesaj de client:
`dataset.py` le refuză și un test ține ambele fișiere curate. Un nume nu se vede cu o regulă: fiecare mesaj real a fost
citit înainte să fie scris aici, iar cele care numeau o persoană sau o împrejurare personală au rămas afară. Un mesaj
nou se citește la fel.

## Rulare

Din `bbc-chatbot-api/`:

```bash
python evals/kb/run.py --engine none        # ce se întreabă față de ce conține KB-ul; nu cere niciun model
pip install -r evals/kb/requirements.txt
python evals/kb/run.py                      # modelul din producție, rulat aici; prima rulare îl descarcă (~90 MB)
```

Pagina (Markdown) apare în terminal, iar raportul complet în `out/kb_eval_<label>.json` (ignorat de git). Codul de
ieșire: 0; 1 dacă s-a dat `--baseline` și rularea e mai slabă decât el, și doar atunci; 2 dacă n-a putut rula sau un
fișier al ei e greșit. Orice eroare dă 2, și una neprevăzută (modelul care cade la jumătate, un bug aici), cu
traceback-ul ei: lăsată în seama lui Python ar ieși cu 1, iar CI ar citi o cădere drept „căutarea a slăbit”.
Un `--baseline` numit care nu există, care nu e JSON sau căruia îi lipsește o cifră dă 2, nu „nicio
diferență”; doar rularea care îl scrie (`--write-baseline` pe același fișier) îl poate numi înainte să existe. La
fel o opțiune pe care rularea n-o poate onora: `--baseline`, `--write-baseline` sau `--compare` cu `--engine none`
(fără căutare nu există cifre) și `--dump-index` fără `--engine qdrant`.

În CI rulează workflow-ul `evals`, la fiecare PR care atinge API-ul, migrațiile sau fișierele de aici, și în fiecare
noapte.
Pagina apare în sumarul rulării.

## Cele două motoare

- **`local`** (implicit): modelul numit de producție (`app.db.qdrant._EMBEDDING_MODEL`), rulat pe mașina asta prin
  fastembed. Fără secrete, fără apel în producție. Măsoară căutarea cum ar fi cu textele de azi ale KB-ului.
- **`qdrant`**: indexul din producție, întrebat cu cererea pe care o trimite producția (`app.db.qdrant.query_body`).
  Cere `QDRANT_URL` și `QDRANT_API_KEY`, doar citește, o cerere pe întrebare. Arată în plus ce diferă între index și
  instantaneu. Pentru CI se pune o cheie Qdrant numai de citire. Cere scorul fiecărui punct din colecție, nu doar al
  primelor câteva, ca un punct necunoscut aici să nu scoată din listă o intrare cunoscută. Rândurile lui spun cât
  punctează **intrările cunoscute**: un punct din index care nu e în niciun fișier poate lua în producție unul din
  cele trei locuri, iar pagina nu are cum să arate asta (o spune singură, sub titlu).

Că cele două dau aceleași scoruri e o presupunere, verificată în două feluri. Fără nicio cheie: pagina are secțiunea
„Does this engine search as production does”, care compară, pentru mesajele la care se știe, câte intrări livrează
motorul cu câte a livrat producția. Cu cheie: `--engine qdrant --label live`, apoi
`python evals/kb/run.py --compare out/kb_eval_live.json`.

## Ce e în index și nu e în niciun fișier

Verificarea de mai sus a arătat că indexul din producție conține mai mult decât baza de date. Sigur: cele 29 de
răspunsuri FAQ din `scripts/seed_faq.py` (cu ele, motorul local livrează cât producția la 49 din 62 de mesaje, față
de 41 fără ele). Cel mai probabil, și pagini ale site-ului, tăiate în bucăți de `scripts/auto_learn.py`: producția
a livrat câte o intrare la mesaje ca „amman jordan” sau „See Salzburg”, de care nicio intrare cunoscută nu e nici pe
departe aproape. Partea asta e o deducție, nu ceva văzut: aceeași imagine ar da-o și o intrare al cărei text era
altul în ziua în care a răspuns producția.

Bucățile de site, dacă sunt acolo, nu sunt în niciun fișier. Se citesc doar din index, și tot așa se lămurește:

```bash
QDRANT_URL=... QDRANT_API_KEY=... python evals/kb/run.py --engine qdrant --dump-index out/kb_index.json
```

Fișierul are fiecare punct din index, cu id, titlu, text, tunnel și sursă. E text al firmei (intrări de KB,
răspunsuri FAQ, pagini proprii), fără date de clienți.

## Ce înseamnă rândurile

Căutarea din producție are trei lucruri fixate în cod: caută doar în intrările din tunnel-ul chatului, cere un scor
de cel puțin `SCORE_THRESHOLD` și lasă cel mult 3 intrări să ajungă în răspuns. Pagina arată întâi căutarea exact
așa, apoi aceeași căutare peste toate intrările, apoi fiecare prag.

Pentru o întrebare la care o intrare răspunde:

| În pagină | Ce înseamnă |
|---|---|
| found | o intrare care răspunde a fost livrată |
| hidden by the filter | intrările care răspund stau în alt tunnel decât chatul; filtrul le ascunde |
| under the threshold | intrarea e printre primele 3, dar sub prag |
| outranked | intrarea e căutată, dar alte 3 sunt mai aproape |
| not searched | mesajul e un buton sau un „ok thanks”; pe el nu se caută deloc |

Pentru o întrebare la care nicio intrare nu răspunde, `false hit` înseamnă că în răspuns ajunge o intrare fără
legătură.

## Când se schimbă KB-ul

1. Se rulează `snapshot.sql` în editorul SQL din Supabase (doar citește) și celula întoarsă se salvează ca
   `kb_snapshot.json`, neschimbată. Fișierul poartă o amprentă a intrărilor, calculată în baza de date; un instantaneu
   corectat de mână nu trece. O greșeală dintr-o intrare se repară în KB, de unde li se răspunde clienților.
2. `python evals/kb/run.py --engine none` spune ce reguli nu mai sunt respectate: etichete care numesc o intrare
   dispărută, intrări noi fără cele două întrebări scrise.
3. Dacă cifrele se schimbă cu bună știință, baseline-ul se rescrie:
   `python evals/kb/run.py --write-baseline evals/kb/baseline.json`.

Baseline-ul se scrie ultimul, după raport și sumar: o rulare care se termină cu 2 n-a înlocuit nimic. Cu
`--baseline` și `--write-baseline` pe același fișier, fișierul e rescris doar dacă nicio cifră a rulării nu e sub a
lui. O rulare mai slabă nu-și scrie cifrele peste reperul la care e ținută (următoarea ar trece), și nici una
iertată de toleranță: scrisă înapoi de fiecare dată, toleranța ar coborî reperul pas cu pas. Cifre mai mici se
acceptă doar scriind baseline-ul fără comparație, ca la punctul 3.

O cifră poate diferi de baseline fără să fie socotită regres doar acolo unde o întrebare atârnă de un scor aflat la
0,002 de prag: aritmetica modelului diferă în ultimele zecimale de la un procesor la altul. Toleranța se numără
separat pentru fiecare fel de întrebare, fiecare căutare și fiecare cifră; un scor pe prag la întrebările scrise nu
scuză nimic la cele din chaturi.

## Ce nu măsoară

- **Răspunsul lui Skye.** Aici se vede doar ce intrări ajung în fața modelului. Ce spune modelul cu ele se vede în
  `evals/skye`: suita de răspunsuri (`run.py --suite answers`) joacă 40 dintre întrebările de aici prin tot API-ul,
  cu aceeași căutare, și citește replica.
- **Mesajele care nu sunt întrebări.** Eșantionul `chat` are doar mesaje cu formă de întrebare; `prod_hit` arată
  restul doar acolo unde producția a livrat ceva.
- **Dacă o intrare spune adevărul.** O intrare veche, găsită perfect, e tot veche. Pagina arată vârsta intrărilor,
  intrările de test, cele care conțin sume și perechile care spun aproape același lucru; textele le revede un om.
- **Bucățile de site din index.** Până nu sunt citite din index (vezi mai sus), cifrele descriu căutarea peste
  intrările cunoscute: baza de date și FAQ-ul scriptului.
