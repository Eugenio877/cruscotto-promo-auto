#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cruscotto Anti-Spennamento Auto — motore settimanale
====================================================

Cosa fa, in ordine:

  1. cerca sul web (Tavily) le promozioni di auto NUOVE in Italia pagabili in
     contanti, senza obbligo di finanziamento;
  2. estrae i dati in modo rigoroso (DeepSeek, JSON mode, temperatura 0.0);
  3. applica un DOPPIO filtro anti-bufala in Python (blocco EV/PHEV, blocco
     finanziamenti, tetto 30.000 €, obbligo di citazione + URL fonte);
  4. confronta i prezzi con lo storico settimanale (docs/storico.json);
  5. salva docs/offerte.json per la Dashboard statica;
  6. invia una email sintetica via Resend.

Flag CLI:
  --dry-run     esegue tutto (ricerca + estrazione + filtri + JSON +
                preview_email.html) SENZA inviare l'email.
  --no-email    come sopra, senza salvare la preview e senza inviare email.
  --test-email  invia subito una email di prova con Resend, senza chiamare
                Tavily né DeepSeek.

Uso:
  python aggiorna_offerte.py
  python aggiorna_offerte.py --dry-run
  python aggiorna_offerte.py --test-email
  python aggiorna_offerte.py --no-email
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests

try:  # python-dotenv è obbligatorio in requirements, ma non blocchiamo l'import
    from dotenv import load_dotenv
except Exception:  # pragma: no cover
    def load_dotenv(*_args, **_kwargs):
        return False

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

try:
    from openai import OpenAI
except Exception:  # pragma: no cover
    OpenAI = None


# ---------------------------------------------------------------------------
# Percorsi
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
DOCS_DIR = BASE_DIR / "docs"
OFFERTE_FILE = DOCS_DIR / "offerte.json"
STORICO_FILE = DOCS_DIR / "storico.json"
PREVIEW_FILE = BASE_DIR / "preview_email.html"

TAVILY_URL = "https://api.tavily.com/search"
RESEND_URL = "https://api.resend.com/emails"
DEEPSEEK_BASE_URL = "https://api.deepseek.com"


# ---------------------------------------------------------------------------
# Costanti di dominio
# ---------------------------------------------------------------------------
MESI_IT = [
    "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
    "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre",
]
GIORNI_IT = [
    "lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica",
]

EXCLUDE_DOMAINS = [
    "autoscout24.it",
    "subito.it",
    "automobile.it",
    "autohero.com",
    "arval.it",
    "leasys.com",
    "ayvens.com",
    "ayvens.it",
    "facile.it",
    "hurry.it",
    "brumbrum.it",
    # Fonti social: non sono fonti verificabili per un prezzo ufficiale
    "instagram.com",
    "facebook.com",
    "tiktok.com",
    "youtube.com",
    "x.com",
    "twitter.com",
    "pinterest.com",
]

ALIMENTAZIONI_AMMESSE = {
    "Benzina",
    "Mild Hybrid",
    "Full Hybrid",
    "GPL",
    "Diesel",
    "Metano",
}

PREZZO_MAX = 30000          # tetto massimo in euro (auto nuove, contanti)
PREZZO_MIN = 7000           # sotto questo valore sono rate/anticipi, non prezzi
CHUNK_SIZE = 5000           # caratteri per chunk di un articolo lungo
CHUNK_OVERLAP = 300         # caratteri di sovrapposizione tra chunk consecutivi
MAX_CHUNK_ARTICOLO = 5      # massimo 5 chunk per articolo (25.000 caratteri)
SOGLIA_CHUNK_PORTALI = 4500  # oltre questa soglia si spezzano solo gli articoli dei portali
BATCH_SIZE = 4              # documenti (chunk) per chiamata DeepSeek

# Portali riepilogativi: classifiche, listini e promozioni con decine di modelli.
# Solo per questi domini un articolo lungo viene spezzato in chunk sovrapposti,
# così anche le marche in fondo alla classifica arrivano a DeepSeek.
PORTALI_RIEPILOGATIVI = (
    "alvolante.it",
    "quotidianomotori.com",
    "sicurauto.it",
    "motor1.com",
    "hdmotori.it",
    "quattroruote.it",
    "automoto.it",
    "carx.it",
    "virgilio.it",
)
MAX_STORICO_SETTIMANE = 52  # profondità massima dello storico per chiave
TIMEOUT_TAVILY = 60
TIMEOUT_OPENAI = 120
TIMEOUT_RESEND = 30

# Garanzia ufficiale (anni) per marca — usata come fallback se DeepSeek dice null
GARANZIA_PER_MARCA = {
    "toyota": 3, "lexus": 3, "kia": 7, "mg": 7, "hyundai": 5,
    "dr": 5, "evo": 5, "suzuki": 3, "mazda": 3, "honda": 3, "nissan": 3,
    "mitsubishi": 5, "subaru": 3, "kgm": 5, "ssangyong": 5, "omoda": 7,
    "jaecoo": 7, "emc": 5, "sportequipe": 5,
    "fiat": 2, "lancia": 2, "alfa romeo": 2, "jeep": 2, "abarth": 2,
    "dacia": 2, "renault": 2, "peugeot": 2, "citroen": 2, "opel": 2,
    "volkswagen": 2, "skoda": 2, "seat": 2, "cupra": 2, "ford": 2,
    "audi": 2, "bmw": 2, "mercedes": 2, "mercedes-benz": 2, "volvo": 2,
    "mini": 2,
    # Nuovi marchi (spesso presenti solo nei listini)
    "mahindra": 3, "dfsk": 5, "swm": 5, "cirelli": 5, "baic": 5,
    "faw": 5, "fawcar": 5, "ds": 2,
}

# Consumo medio (l/100km — per il metano kg/100km) per alimentazione
CONSUMO_DEFAULT = {
    "Benzina": 6.0,
    "Mild Hybrid": 5.6,
    "Full Hybrid": 4.6,
    "GPL": 7.5,
    "Diesel": 5.2,
    "Metano": 4.2,
}

# Indicatori di trazione elettrica/plug-in (case-insensitive) nel modello
EV_TOKENS_MODELLO = (
    "full electric", "100% elettrica", "100% electric", "100% elettric",
    "elettrica", "elettrico", "bev", "plug-in", "plugin", "phev",
    "e-hybrid", "e-tense", "ricaricabile", "zero emissioni",
)
EV_TOKENS_ALIMENTAZIONE = (
    "elettric", "electric", "bev", "plug", "phev", "ricaricabile",
    "zero emissioni",
)


# ---------------------------------------------------------------------------
# Utilità: tempo, log, ambiente
# ---------------------------------------------------------------------------
def tz_italia():
    """ZoneInfo Europe/Rome se disponibile, altrimenti None (fallback)."""
    if ZoneInfo is None:
        return None
    try:
        return ZoneInfo("Europe/Rome")
    except Exception:
        return None


def adesso_it() -> datetime:
    """Datetime corrente in ora italiana (fallback: ora locale macchina)."""
    tz = tz_italia()
    if tz is not None:
        return datetime.now(tz)
    return datetime.now()


def log(messaggio: str, livello: str = "INFO") -> None:
    ora = adesso_it().strftime("%H:%M:%S")
    print(f"[{ora}] {livello}: {messaggio}", flush=True)


def carica_env() -> None:
    """Carica .env se esiste (non è un errore se manca, es. su GitHub Actions)."""
    env_path = BASE_DIR / ".env"
    if env_path.exists():
        load_dotenv(env_path)
    else:
        load_dotenv()  # cerca nel cwd e nelle cartelle superiori


def verifica_preflight(dry_run: bool, test_email: bool, no_email: bool) -> bool:
    """Controlla le variabili d'ambiente necessarie alla modalità scelta."""
    if test_email:
        necessarie = ["RESEND_API_KEY", "EMAIL_DESTINATARIO"]
        modalita = "--test-email"
    else:
        necessarie = ["DEEPSEEK_API_KEY", "TAVILY_API_KEY"]
        if not (dry_run or no_email):
            necessarie += ["RESEND_API_KEY", "EMAIL_DESTINATARIO"]
        modalita = "--no-email" if no_email else ("--dry-run" if dry_run else "esecuzione completa")

    mancanti = [nome for nome in necessarie if not (os.getenv(nome) or "").strip()]
    if not mancanti:
        return True

    print("", flush=True)
    print("=" * 70)
    print(f"ERRORE — configurazione incompleta per la modalità {modalita}")
    print("=" * 70)
    print("Variabili d'ambiente mancanti o vuote:")
    for nome in mancanti:
        print(f"  - {nome}")
    print("")
    print("Come risolvere:")
    print("  1. copia .env.example in .env (se non l'hai già fatto):")
    print("       cp .env.example .env")
    print("  2. apri .env e compila i valori richiesti;")
    print("  3. su GitHub Actions, aggiungi gli stessi nomi in")
    print("     Settings -> Secrets and variables -> Actions.")
    print("=" * 70)
    print("", flush=True)
    return False


# ---------------------------------------------------------------------------
# Query Tavily
# ---------------------------------------------------------------------------
def costruisci_query(mese_it: str, anno: int) -> list[tuple[str, str]]:
    """
    Batteria di query per coprire portali e tutti i marchi venduti in Italia.
    Ritorna una lista di tuple (query, time_range):
      - "month" per le promozioni del mese corrente;
      - "year"  per i listini ufficiali (restano validi anche se aggiornati
        qualche mese fa: con "month" verrebbero tagliati fuori).
    """
    mese_anno = f"{mese_it} {anno}"
    return [
        # ---------------- PROMOZIONI (ultimo mese) ----------------
        (f"promozioni auto nuove acquisto contanti senza finanziamento {mese_anno} Italia", "month"),
        (f"offerte auto nuove senza finanziamento rottamazione {mese_anno} sotto 30000 euro", "month"),
        (f"site:alvolante.it promozioni offerte auto {mese_anno}", "month"),
        (f"site:quotidianomotori.com offerte auto promozioni migliori del mese {mese_anno}", "month"),
        (f"site:sicurauto.it promozioni offerte auto {mese_anno}", "month"),
        (f"site:motor1.com OR site:hdmotori.it promozioni offerte auto {mese_anno} contanti", "month"),
        (f"site:quattroruote.it OR site:automoto.it promozioni offerte auto nuove {mese_anno}", "month"),
        (f"offerte promozioni {mese_anno} senza finanziamento Toyota Yaris OR Aygo X OR Hyundai i10 OR i20 OR Bayon", "month"),
        (f"offerte promozioni {mese_anno} senza finanziamento Volkswagen Polo OR T-Cross OR Skoda Fabia OR Kamiq OR SEAT Ibiza OR Arona", "month"),
        (f"offerte promozioni {mese_anno} senza finanziamento Fiat Panda OR Grande Panda OR 600 OR Lancia Ypsilon OR Jeep Avenger OR Alfa Romeo Junior", "month"),
        (f"offerte promozioni {mese_anno} senza finanziamento Dacia Sandero OR Duster OR Renault Clio OR Captur OR Peugeot 208 OR 2008", "month"),
        (f"offerte promozioni {mese_anno} senza finanziamento Citroen C3 OR C4 OR Opel Corsa OR Mokka OR Ford Puma", "month"),
        (f"offerte promozioni {mese_anno} senza finanziamento Suzuki Swift OR Vitara OR Kia Picanto OR Stonic OR Mazda 2 OR Nissan Juke", "month"),
        (f"offerte promozioni {mese_anno} senza finanziamento Honda Jazz OR Mitsubishi Colt OR ASX OR Subaru OR Audi A1 OR Mini OR Cupra OR DS", "month"),
        (f"offerte promozioni {mese_anno} senza finanziamento MG OR DR OR EVO OR Omoda OR Jaecoo OR KGM OR SsangYong OR FAW", "month"),
        # ---------------- LISTINI UFFICIALI (ultimo anno) ----------------
        (f"auto nuove piu economiche sotto 30000 euro listino prezzi {anno} Italia benzina ibrida GPL", "year"),
        (f"listino prezzi auto nuove {anno} Toyota Aygo X OR Yaris OR Hyundai i10 OR i20 OR Kia Picanto OR Suzuki Swift Italia", "year"),
        (f"listino prezzi auto nuove {anno} Volkswagen Polo OR T-Cross OR Skoda Fabia OR Kamiq OR SEAT Ibiza OR Ford Puma Italia", "year"),
        (f"listino prezzi auto nuove {anno} Dacia Sandero OR Duster OR Renault Clio OR Captur OR Lancia Ypsilon OR Jeep Avenger Italia", "year"),
        (f"listino prezzi auto nuove {anno} Nissan Juke OR Honda Jazz OR Mitsubishi Colt OR Mazda 2 OR Opel Corsa OR Peugeot 208 Italia", "year"),
        (f"listino prezzi auto nuove {anno} DR 3.0 OR DR 5.0 OR EVO OR MG3 OR MG ZS OR Omoda 5 OR KGM Tivoli Italia", "year"),
        (f"listino prezzi auto nuove {anno} Mahindra KUV100 OR DFSK Glory OR SWM OR Cirelli OR BAIC OR EMC OR Sportequipe Italia", "year"),
    ]


def normalizza_url(url: str) -> str:
    """Normalizza un URL per la deduplica (host senza www, niente query/fragment)."""
    if not url:
        return ""
    try:
        parti = urlsplit(url.strip())
        netloc = parti.netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]
        percorso = parti.path.rstrip("/")
        return urlunsplit((parti.scheme.lower(), netloc, percorso, "", ""))
    except Exception:
        return url.strip()


def spezza_in_chunk(testo: str) -> list[str]:
    """
    Spezza un articolo lungo in chunk sovrapposti invece di troncarlo:
    chunk da CHUNK_SIZE caratteri, sovrapposizione CHUNK_OVERLAP,
    massimo MAX_CHUNK_ARTICOLO chunk per articolo (25.000 caratteri).
    Così anche le marche in fondo a una classifica (dalla H alla Z) arrivano a DeepSeek.
    """
    t = re.sub(r"\s+", " ", str(testo or "")).strip()
    if not t:
        return []
    if len(t) <= CHUNK_SIZE:
        return [t]

    chunk: list[str] = []
    inizio = 0
    while inizio < len(t) and len(chunk) < MAX_CHUNK_ARTICOLO:
        fine = min(len(t), inizio + CHUNK_SIZE)
        pezzo = t[inizio:fine].strip()
        if pezzo:
            chunk.append(pezzo)
        if fine >= len(t):
            break
        inizio = fine - CHUNK_OVERLAP
    return chunk


def _e_portale_riepilogativo(url: str) -> bool:
    """True se l'URL appartiene a un portale riepilogativo (classifiche/listini)."""
    host = urlsplit(str(url or "")).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return any(host == dominio or host.endswith("." + dominio) for dominio in PORTALI_RIEPILOGATIVI)


def chiamata_tavily(query: str, api_key: str, time_range: str = "month") -> list[dict]:
    """
    Una singola query Tavily con il `time_range` specifico ("month" per le
    promozioni, "year" per i listini). Se l'API risponde 400/422 per
    `time_range`, ritenta senza `time_range`. Solleva eccezione sugli altri errori.
    """
    corpo = {
        "api_key": api_key,
        "query": query,
        "search_depth": "advanced",
        "max_results": 5,
        "include_raw_content": True,
        "time_range": time_range,
        "exclude_domains": EXCLUDE_DOMAINS,
    }
    corpo_senza_time = {k: v for k, v in corpo.items() if k != "time_range"}

    ultimo_errore = ""
    for payload in (corpo, corpo_senza_time):
        risposta = requests.post(TAVILY_URL, json=payload, timeout=TIMEOUT_TAVILY)
        if risposta.status_code == 200:
            dati = risposta.json() or {}
            return dati.get("results") or []
        ultimo_errore = f"HTTP {risposta.status_code}: {risposta.text[:200]}"
        if risposta.status_code in (400, 422) and "time_range" in payload:
            log("Tavily ha rifiutato `time_range`: ritento senza time_range", "WARN")
            continue
        break
    raise RuntimeError(ultimo_errore or "risposta Tavily non valida")


def raccogli_documenti(query_list: list[tuple[str, str]], api_key: str) -> tuple[list[dict], int]:
    """
    Esegue tutte le query (ognuna col proprio time_range), deduplica gli URL e
    spezza in chunk sovrapposti (stesso url, più chunk) SOLO gli articoli lunghi
    (> SOGLIA_CHUNK_PORTALI caratteri) dei portali riepilogativi; le altre fonti
    restano un documento unico.
    Ritorna (documenti, numero_query_riuscite). Fallisce solo se TUTTE
    le query falliscono.
    """
    documenti: list[dict] = []
    visti: set[str] = set()
    riuscite = 0

    for indice, (query, time_range) in enumerate(query_list, start=1):
        etichetta = f"query {indice}/{len(query_list)} [{time_range}]"
        try:
            risultati = chiamata_tavily(query, api_key, time_range)
            riuscite += 1
        except Exception as exc:
            log(f"{etichetta} fallita ({exc}) — continuo", "WARN")
            continue

        nuove_fonti = 0
        nuovi_chunk = 0
        for r in risultati:
            url = (r.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                continue
            chiave = normalizza_url(url)
            if chiave in visti:
                continue
            visti.add(chiave)

            testo_grezzo = r.get("raw_content") or r.get("content") or ""
            testo_grezzo = re.sub(r"\s+", " ", str(testo_grezzo or "")).strip()
            if _e_portale_riepilogativo(url) and len(testo_grezzo) > SOGLIA_CHUNK_PORTALI:
                # Portale riepilogativo con articolo lungo: chunk sovrapposti
                # (5.000 caratteri, 300 di sovrapposizione, max 5 chunk), stesso url.
                pezzi = spezza_in_chunk(testo_grezzo)
            else:
                # Fonte singola (o articolo corto): un solo documento, tagliato
                # a CHUNK_SIZE caratteri per non gonfiare il prompt.
                pezzi = spezza_in_chunk(testo_grezzo)[:1]
            if not pezzi:
                continue
            titolo = (r.get("title") or "").strip()[:300]
            totale_chunk = len(pezzi)
            for posizione, pezzo in enumerate(pezzi, start=1):
                documenti.append({
                    "url": url,
                    "titolo": titolo,
                    "testo": pezzo,
                    "chunk": posizione,
                    "chunk_totali": totale_chunk,
                })
            nuove_fonti += 1
            nuovi_chunk += totale_chunk
        log(f"{etichetta}: {len(risultati)} risultati, {nuove_fonti} nuove fonti, {nuovi_chunk} chunk")

    if riuscite == 0:
        raise RuntimeError("tutte le query Tavily sono fallite")
    return documenti, riuscite


# ---------------------------------------------------------------------------
# Estrazione con DeepSeek
# ---------------------------------------------------------------------------
PROMPT_SISTEMA = """Sei un analista automobilistico italiano estremamente severo. Il tuo compito
è estrarre SOLO AUTO NUOVE acquistabili IN CONTANTI in Italia, in due categorie distinte:
- "promozione": c'è un prezzo promozionale/scontato dichiarato nel testo;
- "listino": NON c'è promozione, ma il testo riporta il prezzo di listino ufficiale
  chiavi in mano (es. "prezzo di listino", "a partire da", "listino Italia").
Il tuo errore più grave è inventare o accettare un'offerta falsa: in caso di dubbio, SCARTA.

REGOLE TASSATIVE

1) SOLO AUTO NUOVE.
   Scarta usato, km0, ex-noleggio, aziendali, leasing, noleggio a lungo termine,
   veicoli commerciali (N1, furgoni, pick-up da lavoro).

2) ESCLUSIONE ASSOLUTA DI ELETTRICHE E PLUG-IN.
   Scarta SEMPRE qualsiasi auto 100% elettrica (BEV) e qualsiasi Plug-in Hybrid
   (PHEV, ibrida ricaricabile con spina, "e-Hybrid" plug-in, "e-Tense" plug-in).
   Sono ammesse ESCLUSIVAMENTE queste alimentazioni, scritte esattamente così:
   "Benzina", "Mild Hybrid", "Full Hybrid", "GPL", "Diesel", "Metano".
   Se il testo dice "elettrica", "BEV", "plug-in", "PHEV", "ricaricabile",
   "zero emissioni" o non è chiaro, SCARTA l'auto.
   NON presumere mai "Mild Hybrid": se il testo cita solo un motore benzina
   (es. "1.2 Turbo 100", "1.0 MPI", "1.0 TSI") SENZA scrivere esplicitamente
   "Hybrid", "Ibrida", "MHEV" o "48V", scrivi "Benzina".

3) REGOLA D'ORO SUL FINANZIAMENTO.
   Estrai un'auto SOLO SE il testo dichiara ESPLICITAMENTE un prezzo valido
   in contanti / senza finanziamento / senza vincoli finanziari.
   - Se l'articolo riporta sia un prezzo finanziato (con rata) sia uno in contanti,
     prendi SOLO quello in contanti.
   - Se l'unico prezzo disponibile richiede rate, TAN, TAEG, maxirata, anticipo,
     "formula finanziaria", "con finanziamento", "finanziamento incluso",
     oppure il testo è ambiguo, SCARTA l'auto.
   - Non sommare sconti finanziamento al prezzo in contanti.

4) TETTO DI PREZZO.
   Scarta le auto il cui prezzo in contanti supera 30.000 € IVA inclusa.
   Scarta offerte riferite a mesi o anni passati o a promozioni scadute.

5) NON INVENTARE MAI.
   Usa null per ogni dato mancante. Non stimare prezzi, non arrotondare,
   non dedurre un prezzo non scritto nel testo. Copia i prezzi esattamente
   come compaiono (solo il numero, senza simboli).

6) PROVA OBBLIGATORIA.
   Per ogni offerta devi fornire:
   - "citazione_verifica": una citazione LETTERALE (max 180 caratteri) del testo
     che prova il prezzo in contanti senza finanziamento (es. "Panda 1.0 Mild
     Hybrid 12.950 € in contanti, senza finanziamento, con rottamazione").
     Deve essere copiata dal testo, non inventata.
   - "url_fonte": l'URL del documento da cui hai letto l'offerta, esattamente
     come fornito in input.

7) CAMPI BOOLEANI.
   - "elettrica_o_plugin": true solo se l'auto è BEV o PHEV (in tal caso verrà scartata).
   - "rottamazione_obbligatoria": true se il prezzo contanti indicato esiste
     SOLO con rottamazione di un usato.
   - "richiede_finanziamento": true se il prezzo esiste SOLO con finanziamento
     (in tal caso verrà scartata).

8) TIPO_OFFERTA — OBBLIGATORIO: "promozione" oppure "listino".
   a) "promozione": SOLO se il testo dichiara ESPLICITAMENTE uno sconto o un prezzo
      promozionale valido in contanti senza finanziamento (es. "12.950 € in contanti",
      "sconto di 3.000 €", "promozione di dicembre"). Compila prezzo_listino e
      prezzo_contanti_senza_rottamazione / prezzo_contanti_con_rottamazione come
      indicato nel testo.
   b) "listino": quando NON c'è alcuna promozione attiva, ma il testo riporta
      chiaramente il prezzo di listino ufficiale chiavi in mano (frasi tipo
      "prezzo di listino", "a partire da", "listino Italia"), purché sia <= 30.000 €
      e NON sia un prezzo legato a finanziamento, rate, TAN o TAEG. In questo caso DEVI:
        - tipo_offerta = "listino"
        - prezzo_listino = prezzo_contanti_senza_rottamazione = prezzo di listino ufficiale
        - prezzo_contanti_con_rottamazione = null
        - rottamazione_obbligatoria = false
        - citazione_verifica = frase letterale che indica il prezzo di listino ufficiale
   c) Se il testo riporta SIA il listino SIA un prezzo promozionale in contanti,
      scegli "promozione" e valorizza anche prezzo_listino se presente.
   d) Non usare "listino" per usato, km0, noleggio/leasing, né per prezzi "da"
      ambigui senza indicazione di listino ufficiale. In caso di dubbio tra i due tipi,
      se il testo parla di sconto/promozione scegli "promozione", se parla di listino
      ufficiale scegli "listino", altrimenti SCARTA l'auto.

9) FORMATO DI RISPOSTA.
   Rispondi SOLO con un oggetto JSON valido, senza testo prima o dopo:

{
  "offerte": [
    {
      "marca": "string",
      "modello": "string",
      "allestimento_motore": "string o null",
      "alimentazione": "Benzina | Mild Hybrid | Full Hybrid | GPL | Diesel | Metano",
      "tipo_offerta": "promozione | listino",
      "elettrica_o_plugin": false,
      "prezzo_listino": 0,
      "prezzo_contanti_senza_rottamazione": 0,
      "prezzo_contanti_con_rottamazione": 0,
      "rottamazione_obbligatoria": false,
      "richiede_finanziamento": false,
      "allarme_vincoli": "string breve o null (es. 'Solo pronta consegna', 'Versione base spoglia', 'Solo colore specifico')",
      "garanzia_anni": 2,
      "consumo_stimato_l_100km": 5.5,
      "note_cautela": "string breve o null",
      "scadenza_iso": "YYYY-MM-DD o null",
      "scadenza_testo": "string o null",
      "citazione_verifica": "citazione letterale dal testo (max 180 caratteri) che prova il prezzo in contanti senza finanziamento",
      "url_fonte": "string"
    }
  ]
}

Se non trovi NESSUNA offerta conforme, rispondi esattamente: {"offerte": []}
"""


def _estrai_json(contenuto: str) -> dict:
    """Parsing tollerante della risposta del modello (JSON mode + fallback regex)."""
    if not contenuto:
        return {"offerte": []}
    testo = contenuto.strip()
    if testo.startswith("```"):
        testo = re.sub(r"^```[a-zA-Z]*\s*", "", testo)
        testo = re.sub(r"```\s*$", "", testo).strip()
    try:
        dati = json.loads(testo)
        if isinstance(dati, dict):
            return dati
        if isinstance(dati, list):
            return {"offerte": dati}
    except Exception:
        pass
    match = re.search(r"\{.*\}", testo, flags=re.DOTALL)
    if match:
        try:
            dati = json.loads(match.group(0))
            if isinstance(dati, dict):
                return dati
        except Exception:
            pass
    return {"offerte": []}


def _url_del_batch(url_fonte: str, url_batch: list[str]) -> str:
    """
    Verifica che l'URL citata dal modello appartenga davvero ai documenti
    forniti in quel batch. Ritorna l'URL del batch (normalizzata come in input)
    oppure stringa vuota se non c'è corrispondenza.
    """
    if not url_fonte:
        return ""
    mappa = {normalizza_url(u): u for u in url_batch}
    chiave = normalizza_url(url_fonte)
    if chiave in mappa:
        return mappa[chiave]
    dominio = urlsplit(url_fonte).netloc.lower().replace("www.", "")
    if dominio:
        for url in url_batch:
            if dominio in normalizza_url(url):
                return url
    return ""


def estrai_offerte(client, modello: str, documenti: list[dict]) -> list[dict]:
    """
    Analizza i documenti in batch da MAX_BATCH documenti con JSON mode e
    temperatura 0.0. Un batch che fallisce non blocca gli altri.
    """
    offerte_grezze: list[dict] = []
    totale_batch = (len(documenti) + BATCH_SIZE - 1) // BATCH_SIZE

    for numero in range(totale_batch):
        lotto = documenti[numero * BATCH_SIZE:(numero + 1) * BATCH_SIZE]
        if not lotto:
            continue
        blocchi = []
        for pos, doc in enumerate(lotto, start=1):
            totale_chunk = doc.get("chunk_totali", 1)
            parte = f" (parte {doc.get('chunk', 1)}/{totale_chunk})" if totale_chunk > 1 else ""
            blocchi.append(
                f"--- DOCUMENTO {pos} ---\n"
                f"URL: {doc['url']}\n"
                f"TITOLO: {doc['titolo']}{parte}\n"
                f"TESTO:\n{doc['testo']}\n"
            )
        messaggio_utente = (
            f"Analizza i {len(lotto)} documenti seguenti ed estrai SOLO le offerte di auto "
            "nuove acquistabili in contanti in Italia, sotto 30.000 €, senza elettriche "
            "né plug-in hybrid. Ricorda: in caso di dubbio SCARTA. "
            "Rispondi solo con l'oggetto JSON richiesto.\n\n" + "\n".join(blocchi)
        )

        dati = {"offerte": []}
        for tentativo in (1, 2):
            try:
                risposta = client.chat.completions.create(
                    model=modello,
                    messages=[
                        {"role": "system", "content": PROMPT_SISTEMA},
                        {"role": "user", "content": messaggio_utente},
                    ],
                    response_format={"type": "json_object"},
                    temperature=0.0,
                )
                dati = _estrai_json(risposta.choices[0].message.content or "")
                break
            except Exception as exc:
                log(f"batch {numero + 1}/{totale_batch} tentativo {tentativo} fallito: {exc}", "WARN")
                if tentativo == 1:
                    time.sleep(3)

        estratte = dati.get("offerte") or []
        if not isinstance(estratte, list):
            estratte = []

        url_batch = [d["url"] for d in lotto]
        tenute = 0
        for voce in estratte:
            if not isinstance(voce, dict):
                continue
            url_valido = _url_del_batch(str(voce.get("url_fonte") or ""), url_batch)
            if not url_valido:
                # il modello ha citato una fonte non presente nel batch: la scartiamo
                log(f"fonte non corrispondente al batch, offerta ignorata: {voce.get('marca')} {voce.get('modello')}", "WARN")
                continue
            voce["url_fonte"] = url_valido
            offerte_grezze.append(voce)
            tenute += 1

        log(f"batch {numero + 1}/{totale_batch}: {len(lotto)} documenti -> {tenute} offerte candidate")

    return offerte_grezze


# ---------------------------------------------------------------------------
# Doppio filtro programmatico anti-trappola
# ---------------------------------------------------------------------------
def pulisci_prezzo(valore) -> float | None:
    """
    Parser sicuro di un prezzo. Accetta numeri o stringhe tipo "18.900 €",
    "18.900,00 €", "18900". Ritorna None se non è un prezzo valido.
    """
    if valore is None or isinstance(valore, bool):
        return None
    if isinstance(valore, (int, float)):
        numero = float(valore)
    else:
        testo = str(valore).strip().lower()
        if not testo:
            return None
        testo = (testo.replace("€", "").replace("eur.", "").replace("euro", "")
                      .replace("eur", "").replace(" ", "").replace("\u00a0", "")
                      .replace("'", ""))
        if "." in testo and "," in testo:
            testo = testo.replace(".", "").replace(",", ".")
        elif "," in testo:
            if re.fullmatch(r"\d{1,3}(,\d{3})+", testo):
                testo = testo.replace(",", "")
            else:
                testo = testo.replace(",", ".")
        elif "." in testo:
            if re.fullmatch(r"\d{1,3}(\.\d{3})+", testo):
                testo = testo.replace(".", "")
        testo = re.sub(r"[^\d.]", "", testo)
        if testo.count(".") > 1:
            parti = testo.split(".")
            testo = "".join(parti[:-1]) + "." + parti[-1]
        try:
            numero = float(testo)
        except ValueError:
            return None
    if numero <= 0:
        return None
    return round(numero, 2)


def normalizza_alimentazione(valore) -> str:
    """Riporta l'alimentazione alla forma canonica ammessa, se possibile."""
    testo = re.sub(r"\s+", " ", str(valore or "")).strip()
    if not testo:
        return ""
    minuscolo = testo.lower().replace("-", " ")
    # EV/PHEV: MAI convertire verso "Full Hybrid" (verrà scartata dal filtro).
    # Si restituisce il testo originale, che non è tra le alimentazioni ammesse.
    for token in EV_TOKENS_ALIMENTAZIONE:
        if token in minuscolo:
            return testo
    for ammessa in ALIMENTAZIONI_AMMESSE:
        if ammessa.lower() == testo.lower():
            return ammessa
    if "mild" in minuscolo:
        return "Mild Hybrid"
    if "full hybrid" in minuscolo or "fullhybrid" in minuscolo:
        return "Full Hybrid"
    if "gpl" in minuscolo:
        return "GPL"
    if "metano" in minuscolo or "cng" in minuscolo:
        return "Metano"
    if "diesel" in minuscolo:
        return "Diesel"
    if "benzina" in minuscolo:
        return "Benzina"
    if "hybrid" in minuscolo:
        return "Full Hybrid"
    return testo


def normalizza_tipo_offerta(valore) -> str:
    """
    Riporta il tipo offerta a "promozione" o "listino".
    Default: "promozione" se il campo manca o non è riconoscibile.
    """
    testo = _testo_min(valore).lower()
    if not testo:
        return "promozione"
    if "listino" in testo:
        return "listino"
    return "promozione"


def _testo_min(valore) -> str:
    return re.sub(r"\s+", " ", str(valore or "")).strip()


def _e_elettrica_o_plugin(voce: dict, alimentazione: str) -> bool:
    """Blocco EV/PHEV: flag del modello + alimentazione grezza/normalizzata + indicatori nel nome."""
    if voce.get("elettrica_o_plugin") is True:
        return True

    # Controllo SEMPRE la stringa GREZZA prima della normalizzazione: un
    # "Plug-in Hybrid" non deve mai sfuggire passando per "Full Hybrid".
    grezza = _testo_min(voce.get("alimentazione")).lower().replace("-", " ")
    for token in EV_TOKENS_ALIMENTAZIONE:
        if token in grezza:
            return True

    if alimentazione not in ALIMENTAZIONI_AMMESSE:
        return True
    alimentazione_min = alimentazione.lower()
    for token in EV_TOKENS_ALIMENTAZIONE:
        if token in alimentazione_min:
            return True
    testo_modello = f"{_testo_min(voce.get('modello'))} {_testo_min(voce.get('allestimento_motore'))}".lower()
    for token in EV_TOKENS_MODELLO:
        if token in testo_modello:
            return True
    if "electric" in testo_modello and "mild" not in testo_modello and "full" not in testo_modello:
        return True
    return False


def _numero_in_range(valore, minimo: float, massimo: float) -> float | None:
    if valore is None or isinstance(valore, bool):
        return None
    try:
        numero = float(str(valore).replace(",", "."))
    except (TypeError, ValueError):
        return None
    if minimo <= numero <= massimo:
        return round(numero, 2)
    return None


def _scadenza_iso(valore) -> str | None:
    """Valida una data ISO (YYYY-MM-DD). Ritorna None se non valida."""
    testo = _testo_min(valore)
    if not testo:
        return None
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", testo)
    if not match:
        return None
    try:
        data = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None
    if data.year < 2020 or data.year > 2035:
        return None
    return data.isoformat()


def _norm_chiave(testo) -> str:
    """Normalizza per la chiave di deduplica: accenti, parentesi, punteggiatura, spazi."""
    t = unicodedata.normalize("NFKD", str(testo or ""))
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    t = re.sub(r"\(.*?\)", " ", t)
    t = re.sub(r"[^a-z0-9]+", " ", t.lower())
    return t.strip()


MARCA_CANONICA = {
    "citroen": "Citroën",
    "skoda": "Škoda",
    "seat": "SEAT",
    "vw": "Volkswagen",
    "volkswagen": "Volkswagen",
    "mg": "MG",
    "dr": "DR",
    "evo": "EVO",
    "emc": "EMC",
    "kgm": "KGM",
    "dfsk": "DFSK",
    "swm": "SWM",
    "baic": "BAIC",
    "ds": "DS",
    "bmw": "BMW",
    "faw": "FAW",
    "fawcar": "FAW",
    "omoda": "Omoda",
}


def normalizza_marca(marca) -> str:
    """Riporta la marca alla grafia canonica (Citroën, Škoda, SEAT, FAW, ...)."""
    testo = _testo_min(marca)
    if not testo:
        return ""
    chiave = _norm_chiave(testo).replace(" ", "")
    return MARCA_CANONICA.get(chiave, testo)


def _chiave_dedup(marca: str, modello: str, alimentazione: str) -> tuple:
    """
    Chiave di deduplica tollerante alle varianti di scrittura:
    "MG / MG3", "MG / MG 3", "MG / 3" collassano sulla stessa chiave
    (stessi spazi/accenti e prefisso marca rimosso dal modello).
    La marca passa prima dalla grafia canonica (Citroen -> Citroën, FAWCAR -> FAW).
    """
    marca_norm = _norm_chiave(normalizza_marca(marca)).replace(" ", "")
    modello_norm = _norm_chiave(modello).replace(" ", "")
    if marca_norm and modello_norm.startswith(marca_norm) and len(modello_norm) > len(marca_norm):
        modello_norm = modello_norm[len(marca_norm):]
    return marca_norm, modello_norm, _norm_chiave(alimentazione).replace(" ", "")


def filtra_offerte(grezze: list[dict], oggi: date) -> tuple[list[dict], dict]:
    """
    Applica in sequenza il doppio filtro anti-bufala e ritorna
    (offerte_valide, contatori_scarti).
    """
    scarti = {
        "ev_o_plugin": 0,
        "prezzo_non_valido": 0,
        "richiede_finanziamento": 0,
        "prova_mancante": 0,
        "oltre_30000": 0,
        "scaduta": 0,
        "campi_obbligatori": 0,
        "duplicato": 0,
    }
    valide: list[dict] = []
    indice_per_chiave: dict[tuple, int] = {}

    for grezza in grezze:
        if not isinstance(grezza, dict):
            scarti["campi_obbligatori"] += 1
            continue

        marca = normalizza_marca(grezza.get("marca"))[:60]
        modello = _testo_min(grezza.get("modello"))[:80]
        if not marca or not modello:
            scarti["campi_obbligatori"] += 1
            continue
        allestimento = _testo_min(grezza.get("allestimento_motore"))[:120] or None
        alimentazione = normalizza_alimentazione(grezza.get("alimentazione"))

        # 1) BLOCCO EV / PLUG-IN
        if _e_elettrica_o_plugin(grezza, alimentazione):
            scarti["ev_o_plugin"] += 1
            continue

        # 2) PREZZI PULITI (sotto 7.000 € sono rate o anticipi)
        listino = pulisci_prezzo(grezza.get("prezzo_listino"))
        senza_rott = pulisci_prezzo(grezza.get("prezzo_contanti_senza_rottamazione"))
        con_rott = pulisci_prezzo(grezza.get("prezzo_contanti_con_rottamazione"))
        if listino is not None and listino < PREZZO_MIN:
            listino = None
        if senza_rott is not None and senza_rott < PREZZO_MIN:
            senza_rott = None
        if con_rott is not None and con_rott < PREZZO_MIN:
            con_rott = None

        # 2-bis) TIPO OFFERTA: "promozione" oppure "listino"
        tipo_offerta = normalizza_tipo_offerta(grezza.get("tipo_offerta"))
        if tipo_offerta == "listino":
            # Regole fisse per il listino ufficiale: listino == prezzo contanti,
            # nessun prezzo con rottamazione, rottamazione non obbligatoria.
            if listino is None and senza_rott is not None:
                listino = senza_rott
            if senza_rott is None and listino is not None:
                senza_rott = listino
            con_rott = None

        candidati = [p for p in (senza_rott, con_rott) if p is not None]
        if not candidati:
            scarti["prezzo_non_valido"] += 1
            continue
        prezzo_migliore = min(candidati)

        # 3) BLOCCO FINANZIAMENTO
        if grezza.get("richiede_finanziamento") is True:
            scarti["richiede_finanziamento"] += 1
            continue

        # 4) OBBLIGO DI PROVA (citazione + URL fonte)
        citazione = _testo_min(grezza.get("citazione_verifica"))[:400]
        url_fonte = _testo_min(grezza.get("url_fonte"))
        if len(citazione) < 10 or not url_fonte.startswith(("http://", "https://")):
            scarti["prova_mancante"] += 1
            continue

        # 5) TETTO 30.000 € (almeno un prezzo contanti <= 30.000)
        if prezzo_migliore > PREZZO_MAX:
            scarti["oltre_30000"] += 1
            continue

        # 6) SCARTO SCADUTE
        scadenza = _scadenza_iso(grezza.get("scadenza_iso"))
        if scadenza and date.fromisoformat(scadenza) < oggi:
            scarti["scaduta"] += 1
            continue

        # 7) GARANZIA E CONSUMI: fallback deterministico
        garanzia = _numero_in_range(grezza.get("garanzia_anni"), 1, 15)
        if garanzia is None:
            garanzia = float(GARANZIA_PER_MARCA.get(marca.lower(), 2))
        consumo = _numero_in_range(grezza.get("consumo_stimato_l_100km"), 2.0, 15.0)
        if consumo is None:
            consumo = float(CONSUMO_DEFAULT.get(alimentazione, 6.0))

        rottamazione_obbligatoria = False if tipo_offerta == "listino" else (
            bool(grezza.get("rottamazione_obbligatoria")) or (senza_rott is None and con_rott is not None)
        )

        offerta = {
            "marca": marca,
            "modello": modello,
            "allestimento_motore": allestimento,
            "alimentazione": alimentazione,
            "tipo_offerta": tipo_offerta,
            "elettrica_o_plugin": False,
            "prezzo_listino": listino,
            "prezzo_contanti_senza_rottamazione": senza_rott,
            "prezzo_contanti_con_rottamazione": con_rott,
            "prezzo_migliore": prezzo_migliore,
            "rottamazione_obbligatoria": rottamazione_obbligatoria,
            "richiede_finanziamento": False,
            "allarme_vincoli": _testo_min(grezza.get("allarme_vincoli"))[:200] or None,
            "garanzia_anni": int(round(garanzia)),
            "consumo_stimato_l_100km": consumo,
            "note_cautela": _testo_min(grezza.get("note_cautela"))[:240] or None,
            "scadenza_iso": scadenza,
            "scadenza_testo": _testo_min(grezza.get("scadenza_testo"))[:120] or None,
            "citazione_verifica": citazione,
            "url_fonte": url_fonte,
            "stato_storico": None,
            "delta_prezzo": None,
            "minimo_storico": False,
            "listino_alzato": False,
        }

        # 8) DEDUPLICAZIONE INTELLIGENTE:
        #    - a parità di chiave vince SEMPRE la "promozione" sul "listino";
        #    - tra record dello stesso tipo vince il più completo (poi il prezzo più basso);
        #    - i prezzi mancanti (listino, contanti senza/con rottamazione) vengono
        #      recuperati dalla voce scartata e i derivati ricalcolati.
        chiave = _chiave_dedup(marca, modello, alimentazione)
        if chiave in indice_per_chiave:
            scarti["duplicato"] += 1
            posizione = indice_per_chiave[chiave]
            esistente = valide[posizione]
            if _preferisci(offerta, esistente):
                _fondi_prezzi(offerta, esistente)
                valide[posizione] = offerta
            else:
                _fondi_prezzi(esistente, offerta)
        else:
            indice_per_chiave[chiave] = len(valide)
            valide.append(offerta)

    return valide, scarti


def _preferisci(nuova: dict, esistente: dict) -> bool:
    """Regola di deduplicazione: la promozione batte sempre il listino."""
    if nuova.get("tipo_offerta") != esistente.get("tipo_offerta"):
        return nuova.get("tipo_offerta") == "promozione"
    punteggio_nuova = _punteggio_completezza(nuova)
    punteggio_esistente = _punteggio_completezza(esistente)
    if punteggio_nuova != punteggio_esistente:
        return punteggio_nuova > punteggio_esistente
    return nuova.get("prezzo_migliore", 0) < esistente.get("prezzo_migliore", 0)


def _fondi_prezzi(destinazione: dict, sorgente: dict) -> None:
    """
    Quando due record collassano sulla stessa chiave, recupera dalla voce
    scartata i prezzi mancanti (listino, contanti senza/con rottamazione) e
    ricalcola i campi derivati (prezzo_migliore, rottamazione_obbligatoria).
    """
    modificato = False
    for campo in (
        "prezzo_listino",
        "prezzo_contanti_senza_rottamazione",
        "prezzo_contanti_con_rottamazione",
    ):
        if destinazione.get(campo) is None and sorgente.get(campo) is not None:
            destinazione[campo] = sorgente[campo]
            modificato = True
    if not modificato:
        return

    senza = destinazione.get("prezzo_contanti_senza_rottamazione")
    con = destinazione.get("prezzo_contanti_con_rottamazione")
    candidati = [p for p in (senza, con) if p is not None]
    if candidati:
        destinazione["prezzo_migliore"] = min(candidati)

    if destinazione.get("tipo_offerta") == "listino":
        destinazione["rottamazione_obbligatoria"] = False
    else:
        destinazione["rottamazione_obbligatoria"] = bool(
            destinazione.get("rottamazione_obbligatoria")
        ) or (senza is None and con is not None)


def _punteggio_completezza(offerta: dict) -> int:
    """Punteggio usato per scegliere il record più informativo tra duplicati."""
    campi = (
        "allestimento_motore", "prezzo_listino", "prezzo_contanti_senza_rottamazione",
        "prezzo_contanti_con_rottamazione", "allarme_vincoli", "note_cautela",
        "scadenza_iso", "scadenza_testo",
    )
    return sum(1 for campo in campi if offerta.get(campo) not in (None, "", 0))


# ---------------------------------------------------------------------------
# Storico prezzi (docs/storico.json)
# ---------------------------------------------------------------------------
def carica_storico() -> dict:
    if not STORICO_FILE.exists():
        return {}
    try:
        dati = json.loads(STORICO_FILE.read_text(encoding="utf-8"))
        return dati if isinstance(dati, dict) else {}
    except Exception as exc:
        log(f"storico.json illeggibile ({exc}): riparto da storico vuoto", "WARN")
        return {}


def chiave_offerta(offerta: dict) -> str:
    """
    Chiave dello storico: usa la STESSA normalizzazione della deduplica
    (marca canonica, accenti/spazi rimossi, prefisso marca tolto dal modello)
    così "Citroen C3" e "Citroën C3" finiscono sullo stesso storico.
    """
    marca_n, modello_n, alimentazione_n = _chiave_dedup(
        offerta.get("marca"), offerta.get("modello"), offerta.get("alimentazione")
    )
    return f"{marca_n}|{modello_n}|{alimentazione_n}"


def aggiorna_storico(offerte: list[dict], storico: dict, oggi_iso: str) -> dict:
    """
    Confronta ogni offerta con lo storico della stessa chiave
    marca|modello|alimentazione e aggiorna lo storico (max 52 settimane).
    """
    for offerta in offerte:
        chiave = chiave_offerta(offerta)
        serie = storico.get(chiave)
        if not isinstance(serie, list):
            serie = []

        # Esclude l'eventuale snapshot di OGGI: rilanciando lo stesso giorno
        # (es. --dry-run due volte) lo stato "nuova" non diventa "invariata".
        precedenti = [
            voce for voce in serie
            if isinstance(voce, dict)
            and isinstance(voce.get("prezzo"), (int, float))
            and voce.get("data") != oggi_iso
        ]
        prezzo = offerta["prezzo_migliore"]
        listino = offerta.get("prezzo_listino")

        if not precedenti:
            offerta["stato_storico"] = "nuova"
            offerta["delta_prezzo"] = None
            offerta["minimo_storico"] = True
            offerta["listino_alzato"] = False
        else:
            ultimo = precedenti[-1]
            delta = round(prezzo - float(ultimo["prezzo"]), 2)
            offerta["delta_prezzo"] = delta
            if delta < -0.5:
                offerta["stato_storico"] = "prezzo_sceso"
            elif delta > 0.5:
                offerta["stato_storico"] = "prezzo_salito"
            else:
                offerta["stato_storico"] = "invariata"
            minimo = min(float(voce["prezzo"]) for voce in precedenti)
            offerta["minimo_storico"] = bool(prezzo <= minimo)
            listino_prima = ultimo.get("listino")
            offerta["listino_alzato"] = bool(
                isinstance(listino, (int, float))
                and isinstance(listino_prima, (int, float))
                and listino > listino_prima + 1
            )

        voce_nuova = {"data": oggi_iso, "prezzo": prezzo, "listino": listino}
        if serie and isinstance(serie[-1], dict) and serie[-1].get("data") == oggi_iso:
            serie[-1] = voce_nuova
        else:
            serie.append(voce_nuova)
        storico[chiave] = serie[-MAX_STORICO_SETTIMANE:]

    return storico


def scrivi_json(percorso: Path, dati) -> None:
    percorso.parent.mkdir(parents=True, exist_ok=True)
    percorso.write_text(
        json.dumps(dati, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Email sintetica via Resend
# ---------------------------------------------------------------------------
def euro(valore) -> str:
    """Formatta 18900 -> '18.900 €' all'italiana."""
    if valore is None:
        return "—"
    try:
        intero = int(round(float(valore)))
    except (TypeError, ValueError):
        return "—"
    return f"{intero:,}".replace(",", ".") + " €"


def data_italiana(data: date) -> str:
    return f"{GIORNI_IT[data.weekday()]} {data.day} {MESI_IT[data.month - 1]} {data.year}"


def _escape(testo) -> str:
    return (
        str(testo or "")
        .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _badge_html(offerta: dict) -> str:
    """Badge compatti per la riga dell'email: tipo offerta + storico prezzi."""
    stile = "color:#ffffff;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:700;"
    pezzi = []
    if (offerta.get("tipo_offerta") or "promozione") == "listino":
        pezzi.append(f'<span style="background:#475569;{stile}">[LISTINO]</span>')
    else:
        pezzi.append(f'<span style="background:#065f46;{stile}">[PROMO]</span>')
    stato = offerta.get("stato_storico")
    delta = offerta.get("delta_prezzo")
    if stato == "nuova":
        pezzi.append(f'<span style="background:#0e7490;{stile}">NUOVA</span>')
    if stato == "prezzo_sceso" and isinstance(delta, (int, float)):
        pezzi.append(f'<span style="background:#15803d;{stile}">RIBASSO {euro(abs(delta))}</span>')
    if offerta.get("minimo_storico") and stato != "nuova":
        pezzi.append(f'<span style="background:#a16207;{stile}">MINIMO STORICO</span>')
    if offerta.get("listino_alzato"):
        pezzi.append(f'<span style="background:#b91c1c;{stile}">LISTINO ALZATO</span>')
    return " ".join(pezzi)


def _riga_email(offerta: dict) -> str:
    """Una riga (card compatta) dell'email."""
    titolo = offerta["marca"] + " " + offerta["modello"]
    if offerta.get("allestimento_motore"):
        titolo += f" · {offerta['allestimento_motore']}"
    prezzo = euro(offerta.get("prezzo_migliore"))

    senza = offerta.get("prezzo_contanti_senza_rottamazione")
    con = offerta.get("prezzo_contanti_con_rottamazione")
    if (offerta.get("tipo_offerta") or "promozione") == "listino":
        altra = "Prezzo di listino ufficiale, <b>nessuna promozione</b>"
    elif senza and con:
        altra = f"Senza rottamazione: <b>{euro(senza)}</b> · Con rottamazione: <b>{euro(con)}</b>"
    elif offerta.get("rottamazione_obbligatoria"):
        altra = "Prezzo valido <b>solo con rottamazione</b>"
    else:
        altra = "Prezzo valido <b>senza rottamazione</b>"

    vincolo = ""
    if offerta.get("allarme_vincoli"):
        vincolo = (
            '<div style="margin-top:6px;padding:6px 8px;background:#fef3c7;border-left:3px solid #f59e0b;'
            f'color:#78350f;font-size:12px;border-radius:4px;">&#9888; {_escape(offerta["allarme_vincoli"])}</div>'
        )

    return (
        '<tr><td style="padding:12px 0;border-bottom:1px solid #e5e7eb;">'
        f'<div style="font-size:11px;margin-bottom:4px;">{_badge_html(offerta)}</div>'
        f'<div style="font-size:15px;font-weight:700;color:#111827;">{_escape(titolo)}</div>'
        f'<div style="font-size:13px;color:#4b5563;margin-top:2px;">{_escape(offerta["alimentazione"])} · '
        f'garanzia {offerta.get("garanzia_anni", 2)} anni</div>'
        f'<div style="font-size:20px;font-weight:800;color:#065f46;margin-top:6px;">{prezzo} '
        '<span style="font-size:11px;font-weight:600;color:#6b7280;">in contanti</span></div>'
        f'<div style="font-size:12px;color:#374151;margin-top:3px;">{altra}</div>'
        f'{vincolo}'
        f'<div style="font-size:11px;color:#6b7280;margin-top:6px;font-style:italic;">'
        f'&laquo;{_escape(offerta["citazione_verifica"])}&raquo;</div>'
        f'<div style="font-size:12px;margin-top:6px;"><a href="{_escape(offerta["url_fonte"])}" '
        'style="color:#1d4ed8;text-decoration:none;">Fonte &rarr;</a></div>'
        "</td></tr>"
    )


def costruisci_email(offerte: list[dict], meta: dict) -> tuple[str, str]:
    """Ritorna (oggetto, html) di una email breve, leggibile da smartphone."""
    oggi = adesso_it().date()
    data_it = data_italiana(oggi)
    nuove = meta.get("nuove_offerte", 0)
    ribassi = meta.get("ribassi", 0)
    totale = len(offerte)
    promozioni = sum(1 for o in offerte if (o.get("tipo_offerta") or "promozione") == "promozione")
    solo_listino = totale - promozioni
    oggetto = (
        f"Cruscotto Auto \u2264 30.000 \u20ac ({data_it}): "
        f"{totale} auto ({promozioni} promo + {solo_listino} listino, {nuove} novit\u00e0, {ribassi} ribassi)"
    )
    riepilogo_tipi = (
        f"{promozioni} in promozione + {solo_listino} a listino senza promo"
    )

    dashboard_url = (os.getenv("DASHBOARD_URL") or "").strip()
    ordinate = sorted(offerte, key=lambda o: (o.get("prezzo_migliore") or 999999))[:6]
    righe = "".join(_riga_email(o) for o in ordinate)
    if not righe:
        righe = (
            '<tr><td style="padding:16px 0;color:#4b5563;font-size:14px;">Nessuna offerta conforme '
            "questa settimana: meglio nessuna offerta che un'offerta falsa.</td></tr>"
        )

    pulsante = ""
    if dashboard_url:
        pulsante = (
            '<p style="text-align:center;margin:18px 0 6px;">'
            f'<a href="{_escape(dashboard_url)}" style="display:inline-block;background:#065f46;color:#ffffff;'
            "text-decoration:none;font-weight:700;font-size:15px;padding:13px 26px;border-radius:10px;\">"
            "Apri Dashboard Interattiva</a></p>"
        )

    html = (
        TEMPLATE_EMAIL
        .replace("__DATA__", _escape(data_it))
        .replace("__TOTALE__", str(totale))
        .replace("__NUOVE__", str(nuove))
        .replace("__RIBASSI__", str(ribassi))
        .replace("__RIEPILOGO_TIPI__", _escape(riepilogo_tipi))
        .replace("__PULSANTE__", pulsante)
        .replace("__RIGHE__", righe)
    )
    return oggetto, html


def invia_email(api_key: str, destinatario: str, oggetto: str, html: str) -> str:
    """Invia l'email con Resend. Ritorna l'id del messaggio. Solleva su errore."""
    risposta = requests.post(
        RESEND_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "from": "Promo Auto <onboarding@resend.dev>",
            "to": [destinatario],
            "subject": oggetto,
            "html": html,
        },
        timeout=TIMEOUT_RESEND,
    )
    if risposta.status_code not in (200, 201):
        raise RuntimeError(f"Resend HTTP {risposta.status_code}: {risposta.text[:300]}")
    try:
        return (risposta.json() or {}).get("id", "")
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Template HTML dell'email (definito dopo le funzioni, usato a runtime)
# ---------------------------------------------------------------------------
TEMPLATE_EMAIL_A = """<!DOCTYPE html>
<html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Cruscotto Anti-Spennamento Auto</title></head>
<body style="margin:0;padding:0;background:#f3f4f6;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f4f6;padding:16px 10px;">
<tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;background:#ffffff;border-radius:14px;padding:20px;">
<tr><td>
<div style="font-size:12px;letter-spacing:0.08em;text-transform:uppercase;color:#065f46;font-weight:700;">Cruscotto Anti-Spennamento Auto</div>
<div style="font-size:20px;font-weight:800;color:#111827;margin-top:4px;">Riepilogo di __DATA__</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:14px;background:#ecfdf5;border-radius:10px;">
<tr>
<td align="center" style="padding:12px 6px;">
  <div style="font-size:22px;font-weight:800;color:#065f46;">__TOTALE__</div>
  <div style="font-size:11px;color:#065f46;">offerte valide</div>
</td>
<td align="center" style="padding:12px 6px;">
  <div style="font-size:24px;font-weight:800;color:#0e7490;">__NUOVE__</div>
  <div style="font-size:11px;color:#0e7490;">novit&agrave;</div>
</td>
<td align="center" style="padding:12px 6px;">
  <div style="font-size:24px;font-weight:800;color:#15803d;">__RIBASSI__</div>
  <div style="font-size:11px;color:#15803d;">ribassi</div>
</td>
</tr>
</table>
<div style="text-align:center;font-size:12px;color:#4b5563;margin-top:8px;">__RIEPILOGO_TIPI__</div>
__PULSANTE__
</td></tr>
<tr><td style="padding-top:16px;">
<div style="font-size:13px;font-weight:700;color:#111827;text-transform:uppercase;letter-spacing:0.04em;">Top 6 pi&ugrave; convenienti della settimana</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0">
__RIGHE__
</table>
</td></tr>
"""

TEMPLATE_EMAIL_B = """<tr><td style="padding-top:16px;color:#6b7280;font-size:11px;line-height:1.5;">
Filtri applicati: solo auto nuove, solo acquisto in contanti senza obbligo di finanziamento,
esclusi BEV e plug-in hybrid, tetto 30.000 &euro;, scadenze non superate.
Ogni offerta riporta la citazione letterale della fonte: verifica sempre in concessionaria.
</td></tr>
</table>
</td></tr>
</table>
</body></html>"""

TEMPLATE_EMAIL = TEMPLATE_EMAIL_A + TEMPLATE_EMAIL_B


# ---------------------------------------------------------------------------
# Email di prova e main
# ---------------------------------------------------------------------------
def esegui_test_email() -> int:
    api_key = (os.getenv("RESEND_API_KEY") or "").strip()
    destinatario = (os.getenv("EMAIL_DESTINATARIO") or "").strip()
    oggetto = "Test configurazione — Cruscotto Anti-Spennamento Auto"
    html = (
        '<div style="font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;padding:16px;">'
        '<h2 style="color:#065f46;margin:0 0 8px;">Configurazione Resend funzionante</h2>'
        '<p style="color:#374151;font-size:14px;">Se stai leggendo questa email, '
        "RESEND_API_KEY e EMAIL_DESTINATARIO sono corretti. Da domenica riceverai "
        "il riepilogo settimanale delle offerte auto.</p></div>"
    )
    log(f"Invio email di prova a {destinatario} ...")
    try:
        identificativo = invia_email(api_key, destinatario, oggetto, html)
    except Exception as exc:
        log(f"invio non riuscito: {exc}", "ERROR")
        return 1
    log(f"Email di prova inviata correttamente (id: {identificativo or 'n/d'})")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Cruscotto Anti-Spennamento Auto — aggiornamento settimanale offerte auto nuove in contanti.",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="ricerca + estrazione + filtri + aggiornamento JSON + preview_email.html, senza inviare email",
    )
    parser.add_argument(
        "--test-email", action="store_true",
        help="invia solo una email di prova con Resend (nessuna chiamata a Tavily/DeepSeek)",
    )
    parser.add_argument(
        "--no-email", action="store_true",
        help="esegue tutto e aggiorna i JSON senza inviare email né salvare la preview",
    )
    args = parser.parse_args(argv)

    carica_env()
    if not verifica_preflight(args.dry_run, args.test_email, args.no_email):
        return 1

    if args.test_email:
        return esegui_test_email()

    if OpenAI is None:
        log("la libreria `openai` non è installata: esegui `pip install -r requirements.txt`", "ERROR")
        return 1

    adesso = adesso_it()
    oggi = adesso.date()
    oggi_iso = oggi.isoformat()
    mese_it = MESI_IT[oggi.month - 1]
    anno = oggi.year
    log(f"Avvio aggiornamento — {data_italiana(oggi)}")

    # --- 1) Ricerca web fresca -------------------------------------------------
    query = costruisci_query(mese_it, anno)
    try:
        documenti, riuscite = raccogli_documenti(query, (os.getenv("TAVILY_API_KEY") or "").strip())
    except Exception as exc:
        log(f"ricerca Tavily non riuscita: {exc}", "ERROR")
        return 1
    fonti_unici = len({d["url"] for d in documenti})
    log(f"Raccolti {len(documenti)} chunk da {fonti_unici} fonti uniche (query riuscite: {riuscite}/{len(query)})")
    if not documenti:
        log("nessun documento utile: interrompo senza modificare i JSON esistenti", "ERROR")
        return 1

    # --- 2) Estrazione DeepSeek ------------------------------------------------
    client = OpenAI(
        api_key=(os.getenv("DEEPSEEK_API_KEY") or "").strip(),
        base_url=DEEPSEEK_BASE_URL,
    )
    modello = (os.getenv("DEEPSEEK_MODEL") or "deepseek-flash").strip()
    log(f"Modello DeepSeek: {modello}")
    grezze = estrai_offerte(client, modello, documenti)
    log(f"Offerte candidate estratte da DeepSeek: {len(grezze)}")

    # --- 3) Doppio filtro programmatico ---------------------------------------
    valide, scarti = filtra_offerte(grezze, oggi)
    totale_scarti = sum(scarti.values())
    log(f"Filtro programmatico: {len(valide)} offerte valide, {totale_scarti} scartate")
    etichette_scarti = {
        "ev_o_plugin": "elettriche o plug-in hybrid",
        "prezzo_non_valido": "prezzo non valido o sotto 7.000 €",
        "richiede_finanziamento": "richiede finanziamento",
        "prova_mancante": "senza citazione o URL fonte",
        "oltre_30000": "oltre 30.000 €",
        "scaduta": "scadute",
        "campi_obbligatori": "campi obbligatori mancanti",
        "duplicato": "duplicati",
    }
    for categoria, numero in scarti.items():
        if numero:
            log(f"  scartate per {etichette_scarti.get(categoria, categoria)}: {numero}")

    # --- 4) Storico prezzi -----------------------------------------------------
    storico = carica_storico()
    storico = aggiorna_storico(valide, storico, oggi_iso)
    valide.sort(key=lambda o: (o.get("prezzo_migliore") or 999999))

    nuove = sum(1 for o in valide if o.get("stato_storico") == "nuova")
    ribassi = sum(1 for o in valide if o.get("stato_storico") == "prezzo_sceso")
    log(f"Storico aggiornato: {nuove} novità, {ribassi} ribassi, {len(storico)} chiavi in memoria")

    totale_promozioni = sum(1 for o in valide if o.get("tipo_offerta") == "promozione")
    totale_listino = len(valide) - totale_promozioni
    log(f"Ripartizione: {totale_promozioni} in promozione + {totale_listino} a listino senza promo")

    # --- 5) Salvataggio JSON ---------------------------------------------------
    meta = {
        "aggiornato_il": adesso.isoformat(timespec="seconds"),
        "data_italiana": data_italiana(oggi),
        "mese_riferimento": f"{mese_it} {anno}",
        "fonti_analizzate": fonti_unici,
        "totale_offerte": len(valide),
        "totale_promozioni": totale_promozioni,
        "totale_listino": totale_listino,
        "nuove_offerte": nuove,
        "ribassi": ribassi,
        "offerte": valide,
    }

    if valide or not OFFERTE_FILE.exists():
        scrivi_json(OFFERTE_FILE, meta)
        log(f"Scritto {OFFERTE_FILE.relative_to(BASE_DIR)} con {len(valide)} offerte")
    else:
        log("nessuna offerta valida: mantengo il file offerte.json precedente "
            "per non svuotare la dashboard", "WARN")
    if valide:
        scrivi_json(STORICO_FILE, storico)
        log(f"Scritto {STORICO_FILE.relative_to(BASE_DIR)}")

    # --- 6) Email --------------------------------------------------------------
    oggetto, html = costruisci_email(valide, meta)

    if not args.no_email:
        PREVIEW_FILE.write_text(html, encoding="utf-8")
        log(f"Anteprima email salvata in {PREVIEW_FILE.name}")

    if args.dry_run or args.no_email:
        log("Invio email saltato (modalità senza invio).")
        return 0

    destinatario = (os.getenv("EMAIL_DESTINATARIO") or "").strip()
    try:
        identificativo = invia_email(
            (os.getenv("RESEND_API_KEY") or "").strip(), destinatario, oggetto, html
        )
        log(f"Email inviata a {destinatario} (id: {identificativo or 'n/d'})")
    except Exception as exc:
        # Non facciamo fallire il job: i JSON sono già salvati e vanno committati.
        log(f"invio email non riuscito: {exc}", "ERROR")
        log("I JSON sono stati aggiornati correttamente; controlla RESEND_API_KEY "
            "e EMAIL_DESTINATARIO.", "WARN")

    log("Aggiornamento completato.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
