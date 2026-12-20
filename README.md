# 🛡️ Cruscotto Anti-Spennamento Auto

Sistema automatico che ogni **domenica alle 08:00 (ora italiana)** cerca le vere promozioni di
**auto nuove** in Italia acquistabili **in contanti**, senza obbligo di finanziamento, fino a
**30.000 €**, **escludendo 100% elettriche (BEV) e plug-in hybrid (PHEV)**.

Oltre alle promozioni, raccoglie anche i **prezzi di listino ufficiali (senza promozione)** delle
auto nuove sotto 30.000 €, tenendoli **distinti** con il campo `tipo_offerta`:
- `"promozione"` → sconto/prezzo promozionale dichiarato nel testo, valido in contanti;
- `"listino"` → nessuna promozione attiva, ma prezzo di listino ufficiale chiavi in mano
  (in questo caso `prezzo_listino` = `prezzo_contanti_senza_rottamazione`,
  `prezzo_contanti_con_rottamazione` = `null`, `rottamazione_obbligatoria` = `false`).

Se la stessa auto (`marca|modello|alimentazione`) compare sia come promozione sia a listino,
vince **sempre la promozione** (recuperando il `prezzo_listino` dalla voce di listino se mancava).

Produce tre cose:

1. `docs/offerte.json` — le offerte valide della settimana (letto dalla dashboard);
2. `docs/storico.json` — storico settimanale dei prezzi (max 52 settimane per modello);
3. una email sintetica via Resend con il link alla dashboard.

Obiettivi: **zero false offerte, zero EV/plug-in, zero chiamate API quando si apre la dashboard, zero crash**.

---

## 1. Come funziona (catena di filtri)

```
Tavily (22 query: 15 promozioni con time_range=month + 7 listini con time_range=year)
        ↓  fonti uniche; articoli > 4.500 caratteri dei portali riepilogativi spezzati
        ↓  in chunk da 5.000 (sovrapposizione 300, max 5 chunk = 25.000 caratteri)
DeepSeek (JSON mode, temperatura 0.0, batch da 4 documenti)
        ↓  prompt severissimo: solo auto nuove, solo prezzi in contanti espliciti
Doppio filtro in Python (anti-bufala)
        ↓  blocco EV/PHEV · blocco finanziamenti · obbligo citazione+URL
        ↓  prezzi < 7.000 € scartati · tetto 30.000 € · scadenze superate
Storico prezzi (docs/storico.json)
        ↓  nuova / prezzo_sceso / prezzo_salito / invariata · minimo storico
docs/offerte.json + docs/storico.json + email Resend
```

Il filtro programmatico in Python è la seconda barriera: anche se il modello sbaglia, un'offerta
senza prezzo in contanti credibile, senza citazione letterale o con alimentazione elettrica
non arriva mai in dashboard.

### Cosa viene scartato sempre

| Categoria | Regola |
|---|---|
| Auto usate / km0 / ex-noleggio / N1 | scartate |
| BEV e plug-in hybrid | scartate (alimentazioni ammesse: Benzina, Mild Hybrid, Full Hybrid, GPL, Diesel, Metano) |
| Offerte con rate, TAN, TAEG, maxirata | scartate |
| Prezzi sotto 7.000 € | scartati (sono rate o anticipi) |
| Prezzi sopra 30.000 € | scartate |
| Offerte senza citazione letterale + URL fonte | scartate |
| Offerte scadute (`scadenza_iso` < oggi) | scartate |
| Prezzi di listino ufficiale senza promozione | **inclusi** ma taggati `LISTINO` (mai spacciati per promozioni) |

---

## 2. Struttura del progetto

```
aggiorna_offerte.py                  motore Python (ricerca, estrazione, filtri, storico, email)
requirements.txt                     dipendenze (openai, requests, python-dotenv)
.env.example                          template delle variabili d'ambiente
.env                                 segreti reali — NON committare (è in .gitignore)
docs/index.html                      dashboard statica a 3 schede (HTML+CSS+JS, zero build)
docs/offerte.json                    offerte della settimana (generato)
docs/storico.json                    storico prezzi (generato)
preview_email.html                   anteprima email locale (ignorata da git)
.github/workflows/aggiorna_promo.yml cron domenicale + commit automatico dei JSON
```

---

## 3. Configurazione

### 3.1 Variabili d'ambiente (`.env` in locale, Secrets su GitHub)

| Variabile | Dove si ottiene | Note |
|---|---|---|
| `DEEPSEEK_API_KEY` | https://platform.deepseek.com | obbligatoria |
| `DEEPSEEK_MODEL` | — | opzionale, default `deepseek-flash` |
| `TAVILY_API_KEY` | https://app.tavily.com | obbligatoria |
| `RESEND_API_KEY` | https://resend.com | obbligatoria |
| `EMAIL_DESTINATARIO` | la tua email | obbligatoria |
| `DASHBOARD_URL` | URL di GitHub Pages | opzionale (aggiunge il pulsante all'email) |

Copia il template e compila i valori:

```bash
cp .env.example .env
# apri .env e inserisci le chiavi
chmod 600 .env
```

Il file `.env` è già in `.gitignore`: non finirà mai nel repository.

### 3.2 Installazione

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

---

## 4. Comandi

| Comando | Cosa fa |
|---|---|
| `python aggiorna_offerte.py` | ciclo completo: ricerca, estrazione, filtri, JSON, **invio email** |
| `python aggiorna_offerte.py --dry-run` | come sopra ma **senza inviare email**; salva `preview_email.html` |
| `python aggiorna_offerte.py --no-email` | aggiorna i JSON, non salva la preview e non invia nulla |
| `python aggiorna_offerte.py --test-email` | invia solo una email di prova con Resend (nessuna chiamata Tavily/DeepSeek) |

```bash
python aggiorna_offerte.py --test-email    # verifica Resend
python aggiorna_offerte.py --dry-run       # popola i JSON e genera preview_email.html
```

All'avvio c'è un **preflight**: se manca una variabile obbligatoria per la modalità scelta,
lo script stampa in italiano cosa manca ed esce con codice 1.

---

## 5. Dashboard locale

La dashboard legge solo `./offerte.json` con una singola `fetch()`: **nessuna chiamata API**.
Se apri `docs/index.html` con doppio clic (`file://`) il browser può bloccare la lettura del JSON;
in quel caso avvia:

```bash
python -m http.server 8000 --directory docs
# poi apri http://localhost:8000/
```

### Le 3 schede

1. **Offerte & Filtri** — parametri personali (valore usato, km/anno, calcolatore Bonifico Reale),
   filtro rapido **Tipo offerta** (Tutte / Solo Promozioni / Solo Listino senza promo), filtri
   istantanei (testo, marca, alimentazione, budget, rottamazione, novità/ribassi, ordinamento).
   Ogni card porta il badge **PROMO** (verde) o **LISTINO** (grigio-blu) e gli stessi calcolatori
   (Costo Netto Reale, Bonifico Reale, carburante, costo 5 anni) valgono per entrambi i tipi.
   Per ogni offerta: badge storico, Costo Netto Reale, bonifico stimato, garanzia, stima carburante,
   allarme vincoli, citazione di verifica e link alla fonte.
2. **Smaschera Preventivi & Checklist** — confronto di 3 preventivi reali affiancati, con evidenza
   in rosso delle voci contestabili (messa su strada, kit sicurezza/IdentiCar, polizze) e checklist
   di 8 punti da portare in salone.
3. **Simulatore Contanti vs. Finanziamento + Estinzione** — calcola debito residuo dopo la prima
   rata, penale di legge (1% se debito residuo > 10.000 €, 0% sotto) e verdetto in euro.
   Riferimento: art. 125-sexies TUB.

Tutti i parametri restano in `localStorage` del browser: nessun dato lascia il tuo dispositivo.

---

## 6. Automazione con GitHub Actions

`.github/workflows/aggiorna_promo.yml`:

- due cron (`0 6 * * 0` e `0 7 * * 0`) perché GitHub usa UTC: uno dei due coincide con le 08:00
  italiane sia in ora solare sia in ora legale;
- step di **gate**: se l'ora italiana reale non è `08`, il job si ferma senza errori;
- `workflow_dispatch` per lanciarlo a mano in qualsiasi momento (in quel caso il gate non si applica);
- al termine: commit e push di `docs/offerte.json` e `docs/storico.json` **solo se modificati**.

Su GitHub i valori vanno inseriti in **Settings → Secrets and variables → Actions**:
`DEEPSEEK_API_KEY`, `TAVILY_API_KEY`, `RESEND_API_KEY`, `EMAIL_DESTINATARIO`, `DASHBOARD_URL`.

### Pubblicazione su GitHub Pages

```bash
gh repo create cruscotto-promo-auto --public --source=. --remote=origin --push
gh api --method POST repos/:owner/cruscotto-promo-auto/pages \
  -f 'source[branch]=main' -f 'source[path]=/docs'
```

La dashboard sarà su `https://<utente>.github.io/cruscotto-promo-auto/`.

---

## 7. Note operative e limiti

- **Email**: viene inviato il riepilogo anche quando le offerte valide sono 0 (segnale utile).
  Se l'invio fallisce, lo script logga l'errore ma **non** fa fallire il job: i JSON sono già
  stati salvati e devono poter essere committati.
- **Protezione anti-svuotamento**: se una settimana non viene trovata alcuna offerta valida,
  `docs/offerte.json` **non** viene sovrascritto con una lista vuota (resta l'ultimo set valido).
- **Garanzia e consumi**: se DeepSeek restituisce `null`, si applicano i default deterministici
  in Python (garanzia ufficiale per marca, consumo medio per alimentazione).
- **Sempre da verificare**: ogni offerta riporta la citazione letterale e l'URL della fonte.
  Prezzi e condizioni promozionali cambiano in fretta: conferma tutto in concessionaria.
- **Costi API**: 12 query Tavily al mese più poche decine di chiamate DeepSeek per run settimanale.

