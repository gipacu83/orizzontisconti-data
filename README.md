# OrizzontiSconti — dati e automazione

Repository pubblico di dati, immagini e automazione per
[provasitoora.it/sconti](https://provasitoora.it/sconti) e il canale Telegram
[@orizzontisconti](https://t.me/orizzontisconti).

## Cosa fa, da solo, ogni ora

Il workflow **OrizzontiSconti ogni ora** (`.github/workflows/orizzontisconti-hourly.yml`,
schedule al minuto :07 UTC + avvio manuale):

1. controlla il canale pubblico `@pallok`, solo post pubblicati nelle **ultime 48 ore** (Europe/Rome);
2. scarta offerte scadute/prezzo aumentato, duplicati, link non Amazon e codici riservati;
3. risolve l'ASIN e converte il link con tag `orizzontiscon-21`;
4. genera una card immagine brandizzata OrizzontiSconti (1200×630, nessuna immagine copiata);
5. salva `data/offers.json`, `data/state.json` e `images/AAAA-MM-GG/ASIN.png`, poi committa;
6. pubblica su Telegram foto + pulsante "Vedi l'offerta su Amazon";
7. aggiorna `telegram_message_id`/stato e committa di nuovo;
8. rimuove dal sito e da Telegram le offerte scadute (24 ore).

Massimo **6 nuove pubblicazioni per controllo**. GitHub può ritardare gli
schedule di alcuni minuti: è normale.

Il sito PHP legge offerte e immagini da
`raw.githubusercontent.com/gipacu83/orizzontisconti-data/main/` con cache locale.

## Setup unico

1. **Secret Telegram** — Settings → Secrets and variables → Actions →
   New repository secret: nome `TELEGRAM_BOT_TOKEN`, valore il token di
   `@OrizzontiScontiBot` (BotFather). Il token sta **solo** lì: mai in file o chat.
   Il bot deve essere amministratore del canale `@orizzontisconti` con permessi
   di pubblicazione/modifica/eliminazione messaggi.
2. **Permessi Actions** — Settings → Actions → General: workflow con permessi
   di lettura e scrittura (il workflow dichiara già `permissions: contents: write`).
3. Facoltativo: Actions → *OrizzontiSconti ogni ora* → **Run workflow** per un test subito.

Se il secret manca, dati e immagini vengono comunque committati, la
pubblicazione Telegram viene saltata e l'esecuzione segnala errore in modo chiaro.

## Pausa

In `data/state.json` imposta `"paused": true` per fermare l'automatico,
`false` per riprenderlo. Non modificare offerte/immagini a mano.

## Struttura

- `scripts/import_pallok.py` — import, filtri, card, Telegram (Python stdlib + Pillow)
- `data/offers.json` — offerte pubblicate/scadute con stato Telegram
- `data/state.json` — pausa, dedupe, ultimo controllo
- `images/` — card generate, una per offerta
- `tests/test_import.py` — test parser/filtri/conversione/dedupe/immagini

In qualità di Affiliato Amazon ricevo un guadagno dagli acquisti idonei.
Prezzi e disponibilità possono cambiare: verifica sempre prima dell'acquisto.
