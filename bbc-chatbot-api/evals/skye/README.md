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
- Codul de ieșire e 1 când un pas pică sau blochează, 2 când stiva nu pornește.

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

- **Pasul însuși:** `/api/chat` răspunde 200 (`http_200`); un pas la care API-ul a crăpat nu trece, orice ar arăta
  cererea și CRM-ul.

Numărul de cereri spre CRM și ID-urile se socotesc doar din rularea curentă: scenariile și rulările (`--runs 3`) merg
una după alta pe același CRM fals.

**Blochează schimbarea:** un apel promis fără telefon (un apel refuzat, „we won't call you”, nu e promisiune), o cerere
trimisă de două ori, un ID din CRM pierdut, un pas la care API-ul n-a răspuns 200.

**Lucruri încă neconstruite** (`known_gaps`): rulează și apar în raport, dar nu pică rularea. Când încep să treacă,
raportul spune asta, iar marcajul se scoate.

## Scenariile

| Fișier | Chat | Ce dovedește |
|---|---|---|
| `4126_pvd_mad_good_price.json` | #4126, 2 dec | La „is this a good price” și la insistențele de după, Skye răspunde la întrebare: fără contact, fără câmpuri, fără economii, fără laude, fără apel promis fără telefon. Cererea își păstrează datele, cabina și copilul. |
| `4217_amsterdam_prices_high.json` | #4217, 4 dec | La „why are the prices so high?” nu apare „save 30-60%”, iar Skye nu se întoarce la orașul de plecare. |
| `4176_mco_bkk_alternatives.json` | #4176, 3 dec | Cele două aeroporturi, fereastra „după 11 ianuarie”, „fără Orientul Mijlociu” (încă neconstruite), apoi o singură cerere în CRM, cu ID-ul păstrat. Rulează doar cu `--model real`: fără model, template-urile nu ajung la confirmare. |

Datele de contact și numele din scenarii sunt inventate. Un scenariu nou poartă numărul chatului, niciodată numele
clientului.
