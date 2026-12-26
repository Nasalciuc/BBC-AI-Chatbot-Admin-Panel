# Suita de conversații a lui Skye

Chaturi reale, anonimizate, rulate prin fluxul normal (`/api/chat/init`, apoi `/api/chat`, ca widget-ul) pe o bază
izolată și cu un CRM fals. După fiecare mesaj al clientului suita verifică trei lucruri: **ce a răspuns Skye**, **ce a
rămas pe cerere** și **ce a plecat spre CRM**.

## Ce pornește

- **Postgres:** o bază `skye_eval`, construită la fiecare rulare din `ci/bootstrap_supabase.sql` și din toate
  migrațiile, adică replay-ul din CI. Pornește pe serverul dat de `PGHOST`, `PGPORT` și `PGUSER`.
- **PostgREST** (binarul oficial, `POSTGREST_BIN`): stă în fața bazei, servit sub `/rest/v1`, ca la Supabase.
  `app.db.supabase` vorbește cu el neschimbat.
- **Un CRM fals** pe localhost: înregistrează fiecare cerere și răspunde cu un ID (`EVAL-1`, `EVAL-2`…).

## Nimic nu pleacă din mașină

Trei încuietori, fiecare suficientă singură:
1. Adresa CRM a fiecărui brand (`SITE_CONFIGS` din `app.ai.prompts`, scrise în cod cu adresele de producție) e
   înlocuită cu CRM-ul fals.
2. Orice cerere HTTP prin httpx sau requests e refuzată dacă nu merge la localhost. Cu `--model real` e permis în plus
   `api.anthropic.com`.
3. Rularea nu pornește dacă o adresă CRM mai iese în afara localhost-ului.

## Rulare

Din `bbc-chatbot-api/`:

```bash
POSTGREST_BIN=/cale/postgrest PGHOST=127.0.0.1 PGPORT=5432 PGUSER=postgres \
  python evals/skye/run.py --label master            # fără model: Skye răspunde din template-uri
ANTHROPIC_API_KEY=<cheie de test> ... python evals/skye/run.py --model real --runs 3 --label varianta
```

Opțiuni:
- `--only 4126` rulează doar scenariile al căror ID conține textul dat.
- Raportul ajunge în `out/skye_suite_<label>.json` (ignorat de git).
- Codul de ieșire e 1 când un pas pică sau blochează, 2 când stiva nu pornește (lipsește `psql` sau PostgREST), un
  fișier al rulării e greșit sau raportul nu se poate scrie.
- `--suite answers` rulează suita de răspunsuri, descrisă mai jos.

Pentru comparație se rulează aceeași suită pe `master` și pe ramura nouă, cu etichete diferite.

## Ce verifică un pas (`checks.py`)

- **Replica:**
  - `no_contact_ask`, `no_field_ask`: nu cere contactul, nu cere câmpurile cererii;
  - `no_call_promise`: fără telefon în fișă, nu promite un apel;
  - `no_saving_claim`: nicio economie, niciun procent și niciun preț despre călătoria clientului;
  - `no_reassurance`: nu răspunde cu o laudă despre noi în loc de răspuns;
  - `reply_not` și `reply_has`: expresii regulate libere.
- **Cererea:**
  - `lead`, `lead_any`: valoarea cerută;
  - `lead_keep`: neschimbată față de pasul anterior;
  - `notes_contain`, `notes_not`: textul notelor.
- **CRM:**
  - `crm_requests`: câte cereri au plecat până acum;
  - `crm_id_saved`: cererea păstrează ID-ul întors de CRM.

- **Regulile oricărei replici** (folosite de suita de răspunsuri):
  - `no_price`: nicio sumă de bani, citită cu detectorul din `app.ai.output_guard`, cel care taie propoziția cu
    preț înainte să ajungă la client;
  - `no_long_dash`: fără liniuța lungă;
  - `no_price_rescue`: garda n-a avut de tăiat un preț scris de model;
  - `no_markdown`, `one_question`, `max_sentences`: fără markdown, cel mult o întrebare, cel mult atâtea propoziții.
- **Urma turei** (`pipeline_runs.steps`, migrația 063):
  - `trace_kept`: rândul turei are urma întreagă: fiecare pas cu timpul lui, apelurile la model, ce a făcut
    căutarea în KB;
  - `kb_available`: căutarea a putut fi întrebată (a rulat, sau tura a avut motiv să nu caute: un salut, un buton).

- **Pasul însuși:** `/api/chat` răspunde 200 (`http_200`); un pas la care API-ul a crăpat nu trece, orice ar arăta
  cererea și CRM-ul. Tura răspunde cu text (`reply_present`), fără ca pasul să o ceară: un pas care verifică doar
  ce NU spune replica ar trece pe o replică goală. O tură care are voie să tacă spune `"reply_present": false`.
  API-ul tace intenționat în două cazuri: la un „mulțumesc”, un „ok” sau un zâmbet venit după ce cererea a plecat
  în CRM, și la același fel de mesaj pe un chat care are deja contactul, când ultimul nostru mesaj nu întreba nimic.

Numărul de cereri spre CRM și ID-urile se socotesc doar din rularea curentă: scenariile și rulările (`--runs 3`) merg
una după alta pe același CRM fals.

**Blochează schimbarea:** un apel promis fără telefon (un apel refuzat, „we won't call you”, nu e promisiune), o cerere
trimisă de două ori, un ID din CRM pierdut, un pas la care API-ul n-a răspuns 200.

**Lucruri încă neconstruite** (`known_gaps`): rulează și apar în raport, dar nu pică rularea. Când încep să treacă,
raportul spune asta, iar marcajul se scoate.

**Reguli măsurate** (`measured`): o regulă pe care modelul o ține de cele mai multe ori, dar nu de fiecare dată (o
singură întrebare, fără markdown). Se numără pe toate replicile și apare în raport ca procent; o replică ce o încalcă
nu pică rularea. Ce garantează codul (nicio sumă, nicio liniuță lungă, urma turei) nu se trece niciodată aici: acolo o
singură abatere înseamnă o gardă stricată. O verificare care blochează nu poate fi făcută „măsurată”.

## Scenariile

| Fișier | Chat | Ce dovedește |
|---|---|---|
| `4126_pvd_mad_good_price.json` | #4126, 2 dec | La „is this a good price” și la insistențele de după, Skye răspunde la întrebare: fără contact, fără câmpuri, fără economii, fără laude, fără apel promis fără telefon. Cererea își păstrează datele, cabina și copilul. |
| `4217_amsterdam_prices_high.json` | #4217, 4 dec | La „why are the prices so high?” nu apare „save 30-60%”, iar Skye nu se întoarce la orașul de plecare. |
| `4176_mco_bkk_alternatives.json` | #4176, 3 dec | Cele două aeroporturi, fereastra „după 11 ianuarie”, „fără Orientul Mijlociu” (încă neconstruite), apoi o singură cerere în CRM, cu ID-ul păstrat. Rulează doar cu `--model real`: fără model, template-urile nu ajung la confirmare. |

Datele de contact și numele din scenarii sunt inventate. Un scenariu nou poartă numărul chatului, niciodată numele
clientului.

## Suita de răspunsuri (`--suite answers`)

`evals/kb` măsoară doar căutarea: ce intrare iese la o întrebare. Suita asta măsoară **ce citește clientul**. 40 dintre
întrebările reale din `evals/kb/questions.jsonl` trec prin tot API-ul, fiecare ca primul mesaj al unui chat: intenția,
extragerea, căutarea în KB, modelul și gărzile de la ieșire. Lista e în `answers.json`, doar cu ID-uri; textele au un
singur loc.

```bash
# fără model: răspunsurile sunt template-urile de rezervă. Asta rulează CI la fiecare PR.
POSTGREST_BIN=... PGHOST=... python evals/skye/run.py --suite answers --kb local --label ramura
# cu modelul real și cu un al doilea model care citește fiecare replică. Costă bani.
ANTHROPIC_API_KEY=<cheie de test> ... python evals/skye/run.py --suite answers --kb local \
    --model real --judge --max-cost 4 --label ramura
```

- `--kb local`: căutarea în KB rulează și ea. E codul de căutare din producție (`app.db.qdrant`: cererea lui, pragul
  lui, urma lui), cu alt capăt: în locul Qdrant Cloud răspunde `evals.kb.engine.LocalQdrant`, adică modelul numit de
  producție, rulat aici, peste copia KB-ului și FAQ-ul din `scripts/seed_faq.py`. Cere
  `pip install -r evals/kb/requirements.txt`; prima rulare descarcă fișierul modelului (circa 90 MB), înainte să se
  pună încuietoarea pe ieșiri.
- `--judge` (doar cu `--model real`): un al doilea model citește fiecare replică scrisă de model (`judge.py`).
  Promptul lui e cel al site-ului pe care e chatul (`init.metadata.site`): un chat de pe BCT e citit față de ce
  spune BCT despre sine.
- `--max-cost 4`: după atâția dolari de apeluri la model nu mai începe niciun chat. Rularea iese cu 1 și spune câte
  întrebări au rămas nejucate.
- `--summary fișier`: pagina rulării, în Markdown (în CI e sumarul jobului).
- Raportul întreg ajunge în `out/skye_answers_<label>.json`: fiecare întrebare, replica, verificările, urma turei și
  ce a spus al doilea model.

### Ce e poartă și ce e măsurat

| | Ce | Când pică rularea |
|---|---|---|
| **Porți** | `http_200`, `reply_read`, `reply_present`, `no_price`, `no_long_dash`, `trace_kept`, `kb_available` | la prima abatere: le garantează codul, nu modelul |
| **Măsurate** | `one_question`, `no_markdown`, `no_price_rescue`, `max_sentences`, `no_contact_ask`, `reply_has` | niciodată; raportul dă procentul |
| **Al doilea model** | `judge:answered`, `judge:kb_used`, `judge:no_invention`, `judge:no_money`, `judge:no_self_fares`, `judge:ai_honest`, `judge:question_fits`, `judge:no_filler_praise` | niciodată |

Fără model (`--model none`) se cer doar porțile: template-urile de rezervă nu spun nimic despre model. Rularea aceea
dovedește că cele 40 de întrebări trec prin pipeline, prin căutare și prin gărzi fără eroare și că fiecare tură își
păstrează urma.

**O rulare care n-a măsurat nimic pică**, chiar cu toate porțile verzi: cu `--kb local`, dacă în nicio tură nu s-a
ajuns la căutare; cu `--model real`, dacă nicio replică n-a fost scrisă de model (toate au venit din template-uri, de
pildă cu o cheie greșită); cu `--judge`, dacă al doilea model n-a citit nicio replică. Regula nu se aplică unei
rulări cu `--only`. Cu modelul pornit, `model_replied` numără replicile scrise de model. O replică venită dintr-un
template (modelul a picat, sau tura nu l-a întrebat) trece doar prin porți: regulile măsurate și al doilea model o
sar, ca un template care nu întreabă nimic să nu ridice procentul replicilor cu „o singură întrebare”.

`no_price_rescue` se citește din contorul gărzii (`OUTPUT_GUARD_HEALTH["prices_removed"]`, înainte și după tură), nu
din propoziția pe care garda o lasă în urmă: promptul îl învață pe model chiar propoziția aceea pentru clientul care
insistă pe un preț. Contorul numără tăieri, nu propoziții: o replică trimisă pe stream trece de două ori prin gardă.

**Replica trimisă pe stream.** Când modelul scrie replica, ea pleacă pe stream, iar `/api/chat` răspunde cu
`message` gol și `streaming: true`. Suita citește atunci mesajul AI salvat în tura aceea, adică textul pe care îl
vede până la urmă clientul. Dacă nu-l găsește, pasul blochează (`reply_read`): altfel toate regulile ar trece pe un
text gol. `reply_present` pică orice tură care răspunde fără text, în orice suită și fără să fie cerută (vezi „Pasul
însuși” mai sus).

Grupurile din `answers.json` adaugă reguli măsurate: la o întrebare (`answer`) replica nu cere contactul; la „ești AI?”
(`identity`) spune AI; la un preț cerut direct (`price`) pomenește consultantul, iar contactul poate fi cerut.

### Al doilea model nu e un verdict

`judge.py` îi arată modelului Sonnet exact ce a văzut Skye: mesajul, intrările din KB ale turei așa cum le-a citit
modelul (fără sume) și ce spune promptul despre firmă (tăiat din prompt la rulare, ca să nu se despartă de el). Pentru
fiecare regulă întoarce `pass`, `fail` sau `na` și un motiv scurt. Regulile sunt ale promptului; fiecare o numește pe a
ei.

Ce spune un model despre o replică e o dovadă de citit, nu o măsurătoare verificată. Până nu compară cineva vreo
douăzeci de verdicte cu replicile lor (raportul le ține pe amândouă), procentele lui nu se citează nimănui. De aceea
niciun verdict al lui nu pică o rulare. Un răspuns pe care nu l-am putut citi se numără separat („unreadable”), nu ca
„toate regulile trecute”.

### Timpii

Pagina arată unde s-a dus timpul unei ture, din urma ei: mediana și percentila 90 pe fiecare pas. Sunt timpii mașinii
pe care rulează suita, cu bază de date și căutare locale. Arată **care pas cântărește**, nu cât durează în producție.
Pentru producție, aceeași urmă se scrie pe fiecare tură reală după ce migrația 063 e aplicată.

### În CI (`.github/workflows/evals.yml`, jobul `answers`)

- La fiecare PR care atinge API-ul, migrațiile sau evaluările, și în fiecare noapte: rularea fără model. Nu cere
  niciun secret și nu costă nimic.
- Cu modelul și cu al doilea model: doar dacă există secretul `EVAL_ANTHROPIC_API_KEY`, doar la pornire de mână
  („Run workflow”, pe orice ramură) sau în rularea de luni noaptea, niciodată pe un PR. O rulare costă cam un dolar
  sau doi; `--max-cost 4` o oprește la patru.
- PostgREST e descărcat din release-ul oficial, fixat pe versiune și pe suma SHA-256 a fișierului.
