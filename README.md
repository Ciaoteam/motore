# Ciao Team — motore turni (FastAPI + OR-Tools)

Il motore è **fisso**: tutto ciò che cambia arriva nella richiesta API.
Persone e disponibilità, fabbisogno (anche "dal 1° gennaio un cameriere in più"),
turni esistenti e **le regole come codice
Python** (vibecoding del titolare e, nei loro limiti, dei dipendenti).

Una regola nuova, anche bizzarra, non richiede modifiche al motore: è un pezzo
di codice in più nella richiesta. La versione precedente (Timefold, Java) è nel
branch e nel tag `timefold-archive`.

## Flusso complessivo

```
messaggio ──► Lovable: parser AI ──► dati strutturati + codice delle regole ──► motore
                   calendario UI ◄── stessi dati strutturati ◄──────────────────┘
```

1. **Fabbisogno.** Regole con validità (`requirement_rules`) + eccezioni per data
   (`requirements`). `POST /requirements/resolve` restituisce il fabbisogno
   effettivo giorno per giorno: lo usano il parser (per capire "sera" = quali
   fasce) e il calendario.
2. **Memoria del titolare.** Ogni frase diventa una `CodeRule` (codice Python +
   frase originale in `label`). Prima di salvarla l'app la prova con
   `POST /rules/validate`: se il codice è sbagliato torna l'errore da correggere.
   `about` dice chi riguarda: una sola persona = regola personale.
3. **Disponibilità prima della generazione.** Il dipendente la manda liberamente;
   l'app la salva come finestre (`availability` / `unavailable`) e chiama subito
   `POST /availability/check`. Si verificano **solo le regole personali** di quella
   persona ("Marco solo mattine", "Marco 5 turni"), non quelle di coppia o generali
   ("Marco mai con Marta" la risolve il motore in generazione). Con
   `compatible=false` l'app avvisa il titolare con `conflicts`.
   `unmatched_windows` = finestre che non toccano nessuna fascia del fabbisogno, da
   chiarire. Se è il titolare a modificare la disponibilità, l'app avvisa il
   dipendente (dopo la conferma del titolare sul testo).
4. **Generazione.** `POST /solve` (o `/jobs` in background) con tutto: persone,
   fabbisogno, turni esistenti, regole. Risposta: assegnazioni (con `fixed` e
   `ref`), posti scoperti, violazioni delle regole, regole scartate per errore, riepilogo per persona.
5. **Dopo la generazione.** I cambi li decide il titolare (o un processo con il
   suo permesso); per trovare chi copre un turno c'è `POST /gaps/candidates`.
6. **Buchi e disponibilità aggiuntiva.** Fabbisogno aumentato, assenze,
   generazione incompleta: `POST /gaps/candidates` con il calendario attuale come
   `fixed_assignments`. Per ogni buco i candidati sono ordinati: prima chi è già
   disponibile (si assegna), poi chi resta nei suoi limiti, poi chi ha lavorato
   meno. Per ognuno, le regole personali che violerebbe. `candidate_filter` sceglie
   a chi chiedere: ruoli, persone, solo tappabuchi o solo dipendenti normali.
7. **Rigenerare solo alcuni giorni.** `plan_dates`: il fabbisogno degli altri giorni
   non entra, i loro turni restano come contesto (ore, riposi, regole).

## API

| Metodo | Percorso | A cosa serve |
|---|---|---|
| GET | `/health` | stato del servizio (senza chiave) |
| POST | `/solve` | genera e risponde a calcolo finito |
| POST | `/jobs` → GET `/jobs/{id}` | come `/solve`, in background (job tenuti un'ora) |
| POST | `/availability/check` | disponibilità di una persona contro le sue regole personali |
| POST | `/gaps/candidates` | buchi, con chi potrebbe coprirli |
| POST | `/requirements/resolve` | fabbisogno effettivo per data |
| POST | `/rules/validate` | prova le regole (anche di fabbisogno) senza generare |
| POST | `/requirements/preview` | fabbisogno effettivo con regole di fabbisogno in Python ed eventi, più gli errori |
| POST | `/schedule/check` | il calendario così com'è contro regole e fabbisogno: violazioni e posti scoperti |

Schemi completi e prova interattiva su `/docs`. Se è impostata la variabile
`API_KEY`, ogni chiamata (salvo `/health`) vuole `x-api-key: <chiave>` oppure
`Authorization: Bearer <chiave>`.

### Esempio minimo

```json
{
  "week_start": "2026-12-28",
  "employees": [
    {"id": "marco", "name": "Marco Rossi", "roles": ["Cameriere"], "skills": ["Responsabile"],
     "availability": [{"date": "2026-12-28"}, {"date": "2026-12-29", "start": "17:00", "end": "23:59"}]},
    {"id": "marta", "name": "Marta Bianchi", "roles": ["Cameriere"], "max_shifts_per_day": 1}
  ],
  "requirement_rules": [
    {"role": "Cameriere", "start": "19:00", "end": "23:00", "headcount": 2},
    {"role": "Cameriere", "start": "19:00", "end": "23:00", "mode": "add", "headcount": 1, "valid_from": "2027-01-01"}
  ],
  "fixed_assignments": [
    {"employee_id": "marta", "date": "2026-12-28", "start": "19:00", "end": "23:00", "role": "Cameriere",
     "ref": "turno-123"}
  ],
  "rules": [
    {"id": "m-mattine", "label": "Marco solo mattine", "about": ["marco"],
     "code": "hard(works('Marco', category=EVENING) == 0)"}
  ]
}
```

### Regole sempre attive (fatti, non preferenze)

- il ruolo del turno è fra i ruoli della persona; la competenza "required" è posseduta;
- il turno è interamente dentro `availability` (null = sempre disponibile, `[]` = mai) e fuori da `unavailable`; con `settings.short_shift_min_minutes` > 0 (lo sceglie il titolare) chi è disponibile solo per una parte di un posto può prenderne la parte più lunga, se dura almeno tanto: vale la parte che copre, chi lo copre intero vince, e l'assegnazione esce con l'orario vero (`start`/`end`) e quello del posto (`slot_start`/`slot_end`);
- niente turni sovrapposti, salvo `allow_overlap` (per tutti in `settings` o per persona);
- riposo minimo (`min_rest_minutes`, per tutti o per persona) **fra una giornata e la successiva**, e anche dentro la giornata: dall'inizio del primo turno alla fine dell'ultimo al massimo 24 ore meno il riposo (11 ore → 13: uno spezzato 11-15 + 19-23 sì, 07-15 + 15-23 no);
- al massimo `max_shifts_per_day` turni al giorno (default 2 = spezzato ammesso; 1 per chi non lo fa). `split_shift_weight` dice come lo vuole il titolare: positivo lo evita (default 30), 0 indifferente, negativo lo cerca (solo gli spezzati veri, con almeno un'ora di pausa: due turni attaccati sono una giornata lunga);
- i turni esistenti restano alla loro persona; `auto_assign: false` (tappabuchi) = mai assegnato dal motore.

Se le regole `hard` non stanno insieme, il motore risolve di nuovo trattandole
come preferenze fortissime: `relaxed_hard: true`, e `violations` dice quali non è
riuscito a rispettare.

## Libreria delle regole

Il codice di una regola è Python, ma solo un sottoinsieme sicuro: niente
`import`, `def`/`class`/`lambda`, `while`, `try`/`with`, niente nomi o attributi che
iniziano con `_`, niente `format`, al massimo 200.000 passi. Ogni regola viene
provata prima su un modello di prova: se fallisce non tocca il calcolo e finisce in
`rule_errors`. Builtins ammessi: `len sum min max abs any all sorted enumerate zip
list set dict tuple int round str bool range date timedelta`.

**Dati:** `shifts` (posti: `id date start end role skill category minutes weekday
fixed held_by`), `employees` (`id name roles skills hourly_cost_cents
auto_assign`), `dates` (giorni pianificati), `week_start`, `MORNING`, `EVENING`.

**Filtri** (in tutte le funzioni che li accettano): `date`, `dates`, `days`
(0=lunedì … 6=domenica), `start`/`end` (fascia: conta il turno che la tocca),
`role`, `skill` (competenza richiesta dal turno), `category`.

**Persone:** un id, un nome ("Marco"), `emp("Marco")`, una lista, oppure niente = tutti.

| Funzione | Restituisce |
|---|---|
| `emp(chi)`, `employees_where(role=, skill=)`, `shifts_where(**filtri)` | persone / posti |
| `works(chi, **filtri)` | numero di turni assegnati |
| `minutes(chi, **filtri)`, `cost(chi, **filtri)` | minuti lavorati, costo in centesimi |
| `works_on(chi, giorno, **filtri)` | 1 se lavora quel giorno (nella fascia) |
| `days_worked(chi, **filtri)` | giorni con almeno un turno |
| `together(a, b, **filtri)` | turni sovrapposti fatti insieme |
| `assigned(posto, chi)`, `covered(posto)` | 0/1 |
| `new_bool()`, `new_int(lo, hi)` | variabili libere |
| `any_of(lista)`, `all_of(lista)`, `max_of(lista)`, `min_of(lista)`, `abs_of(expr)` | combinazioni |
| `hard(cond, msg)`, `soft(cond, peso, msg)` | obbligo / preferenza |
| `hard_if(quando, cond, msg)`, `soft_if(quando, cond, peso, msg)` | obbligo / preferenza condizionata |
| `prefer(expr, peso)`, `avoid(expr, peso)` | più alto è meglio / peggio |
| `balance(lista, peso)` | avvicina i valori (equità) |
| `max_streak(chi, n, msg, weight=None, already=0)` | al massimo n giorni di fila |

### Esempi (frase del titolare → codice)

```python
# "Marco solo mattine"
hard(works("Marco", category=EVENING) == 0)

# "Giulia fa 2 mattine e 3 sere"
hard(works("Giulia", category=MORNING) == 2)
hard(works("Giulia", category=EVENING) == 3)

# "Marco almeno 30 ore (se si può), mai più di 40"
soft(minutes("Marco") >= 30 * 60, 40, "Marco sotto le 30 ore")
hard(minutes("Marco") <= 40 * 60)

# "Marco e Marta mai insieme"; "il nuovo sempre con un senior"
hard(together("Marco", "Marta") == 0)
hard(together("Nuovo", "Anna") + together("Nuovo", "Paolo") >= works("Nuovo"))

# "a cena sempre almeno un responsabile in sala"
for d in dates:
    hard(works(employees_where(skill="Responsabile"), date=d, start="19:00", end="23:00") >= 1)

# "massimo 2 domeniche al mese per Giorgia" (ne ha già fatta 1)
hard(days_worked("Giorgia", days=[6]) <= 2 - 1)

# "un giorno libero a settimana per tutti" / "mai più di 5 giorni di fila"
for e in employees:
    hard(days_worked(e) <= 6)
max_streak(None, 5)

# "se Marco chiude il venerdì, il sabato non apre"
chiude = works_on("Marco", week_start + timedelta(days=4), start="22:00", end="23:59")
hard_if(chiude, works("Marco", date=week_start + timedelta(days=5), category=MORNING) == 0)

# "weekend distribuiti in modo equo, contando chi ne ha fatti di più il mese scorso"
storico = {"marco": 3, "marta": 1, "luca": 2}
balance([works(e, days=[5, 6]) + storico.get(e.id, 0) for e in employees], 30)

# "budget personale della settimana 4.000 €"
hard(cost() <= 400000)
```

**Validità:** `valid_from` / `valid_to` su una regola le fanno vedere solo i giorni (e i
turni) del suo periodo: `dates`, `shifts`, `works()`, `days_worked()`… sono già filtrati.

**Storico** (`history`: turni già lavorati prima del periodo, sola lettura):
`past(chi, since=, until=, **filtri)`, `past_minutes(...)`, `past_days(...)`.
**Altro:** `can_work(chi, **filtri)` = quanti posti potrebbe prendere (per non
chiedere l'impossibile), `is_holiday(d)`, `holiday_name(d)`, `easter(anno)`,
`week_of_month(d)`, `is_last_of_month(d)`, `month_start(d)`, `month_end(d)`,
`ceil_div(a, b)`.

```python
# "massimo 2 domeniche al mese per Giorgia" (con lo storico; ogni mese a sé: una settimana può stare a cavallo di due mesi)
for m in {month_start(d) for d in dates if d.weekday() == 6}:
    domeniche = [d for d in dates if d.weekday() == 6 and month_start(d) == m]
    hard(past("Giorgia", since=m, days=[6]) + days_worked("Giorgia", dates=domeniche) <= 2)

# "Marco almeno 4 turni, se la disponibilità lo permette"
hard(works("Marco") >= min(4, can_work("Marco")))
```

### Fabbisogno in Python (`need_rules`)

Girano dopo `requirement_rules` e prima delle eccezioni per data. Vedono `dates`,
`week_start`, `events` (`date start end kind title guests note weekday`), le
funzioni del calendario qui sopra e:

| Funzione | Effetto |
|---|---|
| `need(giorno, inizio, fine, ruolo, n, skill=None, skill_n=1, strength="required", mode="add", weight=None)` | n persone in più (`add`) o in tutto (`set`); con `weight` sono posti «se possibile»: valgono quanto una preferenza di quel peso, vuoti non sono buchi (`optional` nell'anteprima, `optional: true` nelle assegnazioni) |
| `close(giorno, start=None, end=None, role=None)` | nessuno serve (tutto il giorno, una fascia, un ruolo) |
| `base(giorno, ruolo=None)` | fasce già calcolate (`start end role headcount skill`) |
| `events_on(giorno)` | eventi di quel giorno |

Una regola che fallisce non tocca nulla (le modifiche si applicano solo a fine
regola) e finisce in `rule_errors`.

```python
# "quando ho gli eventi mi serve 1 cameriere ogni 15 persone"
for e in events:
    if e.kind == "evento" and e.guests:
        need(e.date, e.start or "19:00", e.end or "23:00", "Sala", ceil_div(e.guests, 15))

# "il sabato sera un terzo cameriere, se c'è qualcuno libero"
for d in dates:
    if d.weekday() == 5:
        need(d, "18:00", "23:00", "Sala", 1, weight=30)

# "nei festivi siamo chiusi"
for d in dates:
    if is_holiday(d):
        close(d)

# "il primo venerdì del mese inventario: uno in più la mattina"
for d in dates:
    if d.weekday() == 4 and week_of_month(d) == 1:
        need(d, "08:00", "12:00", "Magazzino", 1)
```

**Regole dei dipendenti** (`author: "employee"`): vedono e vincolano solo i propri
turni (`me`), non possono usare `together`, e le loro condizioni sono preferenze
con peso massimo 50 finché il titolare non le approva (`approved: true`).

```python
# "il lunedì preferirei riposare"
soft(works(me, days=[0]) == 0, 30)
```

## Casi coperti (bar / ristorante)

| Situazione | Come |
|---|---|
| Fabbisogno stagionale, eventi, "dal 1° gennaio +1" | `requirement_rules` con `valid_from`/`valid_to`, `mode: add` |
| Serata speciale, chiusura per ferie o festività | eccezione in `requirements` (`set` 0 oppure `add`) |
| Picchi orari (12-14 in quattro, 14-15 in due) | più fasce nel fabbisogno |
| Spezzato pranzo + cena, chi non lo fa | `max_shifts_per_day` |
| Turni dopo mezzanotte | fine ≤ inizio = giorno dopo |
| Riposo fra giornate, diverso per persona | `min_rest_minutes` |
| Part-time, ore min/max, straordinari, budget | `minutes`, `cost` |
| Minori o apprendisti (niente notte, massimo ore al giorno) | `works(..., start=, end=)`, `minutes(..., date=)` |
| Giorno libero settimanale, giorni di fila | `days_worked`, `max_streak` |
| Responsabile o chiavi sempre presenti | `works(employees_where(skill=...), ...)` |
| Affiancamento o incompatibilità | `together` |
| Equità su weekend, chiusure, domeniche (anche con lo storico) | `balance` |
| Limiti mensili | costanti nel codice (già fatto nel mese) |
| Disponibilità parziale, ferie, malattia | `availability`, `unavailable` |
| Tappabuchi o personale a chiamata | `auto_assign: false` + `/gaps/candidates` |
| Turni messi a mano | `fixed_assignments` |
| Rifare solo alcuni giorni | `plan_dates` |
| Cambiare una settimana già fatta, col minor numero di cambi | `current_assignments` (con `move_cost`) → `changes`, `current_employee_id` (un turno senza posto nel fabbisogno resta fisso) |
| Scenari da confrontare | `alternatives: 1-3` → ognuno rinuncia ad almeno un cambio dei precedenti |
| Chiedere a chi non ha dato disponibilità (solo se deciso) | `ask_windows` + `settings.ask_weight` → `asked: true` |
| Nessuna soluzione rispetta tutto | `relaxed_hard: true`, le regole da allentare in `violations` |
| Malattia dell'ultimo minuto, buchi | `/gaps/candidates` |

**Non ancora supportato:** turni a orario flessibile, dove il motore sceglie anche
l'orario d'inizio (oggi le fasce le dà il fabbisogno), e sedi distinte (si può
rappresentare la sede nel ruolo, es. "Cameriere Centro").

## Sviluppo locale

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
.venv/bin/uvicorn app.main:app --reload
```

Con Docker:

```bash
docker build -t ciaoteam-motore . && docker run --rm -p 8000:8000 -e API_KEY=prova ciaoteam-motore
```

## Deploy su Railway

`Dockerfile` nella radice; le impostazioni del servizio su Railway (non più un
file nel repo: Railway smette di leggere `railway.json` il 2027-01-01) mettono il
controllo di salute su `/health` (60 s) e il riavvio in caso di errore. Variabili: `API_KEY` (consigliata), `SOLVER_WORKERS` (job in parallelo,
default 2), `SOLVER_THREADS` (thread CP-SAT per calcolo, default 4). Railway passa la
porta in `PORT`. Memoria: un job si cancella appena letto (al massimo dopo 10 minuti,
non più di 50 in memoria) e dopo ogni calcolo la memoria torna al sistema.
