# Korado — upute za rad

Praktični priručnik: pokretanje, lozinke, korisnici, metrika, održavanje.
Za izlazak na internet vidi [DEPLOY.md](DEPLOY.md).

Sve naredbe se pokreću iz `~/Desktop/korado`.

---

## 1. Pokretanje i gašenje

```bash
make up        # pokreni sve (postgres, redis, web, worker, prometheus, grafana)
make down      # ugasi sve (podaci ostaju)
make status    # brza provjera zdravlja
docker compose ps   # stanje svakog servisa
```

Prvo pokretanje nakon izmjene koda ili `requirements.txt`:

```bash
make rebuild   # rebuilda image i restarta — podaci ostaju netaknuti
```

### Adrese

| Što | Adresa | Tko smije |
|---|---|---|
| Chat | http://localhost:8000 | prijavljen i odobren korisnik |
| Prijava / registracija | http://localhost:8000/login.html | svatko |
| Admin | http://localhost:8000/admin.html | samo admin |
| Analitika | http://localhost:8000/analytics.html | samo admin |
| Content Studio (ingestija) | http://localhost:8000/ingest.html | samo admin |
| Izjava o privatnosti | http://localhost:8000/privacy.html | svatko |
| Grafana | http://localhost:3000 | `admin` + `GRAFANA_PASSWORD` |
| Prometheus | http://localhost:9090 | otvoren na localhostu |

Svi portovi osim 8000 vezani su na `127.0.0.1` — nedostupni su s mreže. Provjera
s drugog računala u mreži:

```bash
nmap -Pn -p 3000,5432,6379,8000,9090 192.168.0.10   # sve mora biti closed/filtered
```

### ⚠️ Naredba koja briše sve

`make clean` briše Docker volumene — **cijelu bazu**: 90 epizoda, transkripte,
QA parove, embeddinge i korisničke račune. Ponovna ingestija je više sati
Whispera i LLM troška. Traži potvrdu upisom `DELETE`, ali znaj što radiš.
Prije toga uvijek `make db-backup`.

---

## 2. Prijava i korisnici

### Tvoj admin račun

Prijava: http://localhost:8000/login.html, email `ime@primjer.hr`.
Početna lozinka je u `.admin-credentials.txt` (nije u gitu, samo tvoj korisnik
je može čitati).

**Promjena lozinke:**

```bash
make create-admin EMAIL=ime@primjer.hr
# → "Account already exists — promoting..."
# → "Also set a new password? [y/N]" → y → upiši novu dvaput
```

Nakon promjene obriši datoteku s početnom lozinkom:
```bash
rm .admin-credentials.txt
```

Istom naredbom se izvlačiš ako se ikad zaključaš van — ona promovira postojeći
račun u odobrenog admina.

### Dodavanje novog admina

```bash
make create-admin EMAIL=netko@primjer.hr
```

Ili u `/admin.html` → **Korisnici** promijeni ulogu postojećem korisniku.

### Odobravanje korisnika

Netko se registrira na `/register.html`. Račun je **na čekanju** i ne može
postavljati pitanja. U `/admin.html` → **Korisnici** vidiš žutu značku s brojem
onih koji čekaju:

- **Odobri** → korisnik se može prijaviti i koristiti chat
- **Blokiraj** → pristup prestaje **odmah**, i ako je trenutno prijavljen

Filtar iznad tablice prebacuje između svih / na čekanju / odobrenih / blokiranih.

### Pozivnice

Ako nekome želiš dati pristup bez ručnog odobravanja: `/admin.html` →
**Korisnici** → **Nova pozivnica**. Upišeš koliko puta se smije iskoristiti,
dobiješ kod (vrijedi 30 dana). Tko se registrira s tim kodom, odmah je aktivan.

### Dnevni limiti

Svaki korisnik ima limit pitanja dnevno (`ASK_DAILY_LIMIT`, zadano 30) i
izgovorenih odgovora (`TTS_DAILY_LIMIT`, zadano 10). **Admini nemaju limit** —
ti plaćaš API pa te sustav ne smije zaključati. Limiti se mijenjaju u `.env`,
primjenjuju se nakon `make rebuild`.

Korisnik svoju potrošnju vidi kroz `/auth/me`; ti je vidiš u analitici.

---

## 3. Lozinke i tajne

Sve živi u `.env` (nije u gitu). Predložak sa svim varijablama i objašnjenjima
je `.env.example`.

| Varijabla | Čemu služi |
|---|---|
| `POSTGRES_PASSWORD` | baza |
| `REDIS_PASSWORD` | Redis (sesije, memorija, red poslova) |
| `GRAFANA_PASSWORD` | prijava u Grafanu (korisnik: `admin`) |
| `ADMIN_TOKEN` | za skripte i `curl` prema admin endpointima; čita ga i Prometheus |
| `ANTHROPIC_API_KEY` i ostali | LLM, transkripcija, glas |

### ⚠️ Promjena lozinke baze ima dva koraka

Postgres čita `POSTGRES_PASSWORD` **samo pri prvom kreiranju** baze. Promijeniš
li je samo u `.env`, aplikacija se više neće moći spojiti. Ispravno:

```bash
# 1. promijeni ju u samoj bazi
docker compose exec -T postgres psql -U korado -d korado \
  -c "ALTER USER korado WITH PASSWORD 'nova-lozinka';"

# 2. tek onda upiši istu vrijednost u .env
# 3. restart
make rebuild
```

### Promjena ADMIN_TOKEN-a

Nakon izmjene u `.env` treba osvježiti i kopiju koju čita Prometheus, inače
prestaje skupljati metriku:

```bash
make monitoring-token
docker compose restart prometheus
```

### Rotacija API ključeva

Napravi nove ključeve u konzolama (Anthropic, OpenAI, Groq, ElevenLabs,
HuggingFace), upiši ih u `.env`, pa `make rebuild`. **Postavi i mjesečni spend
limit u svakoj konzoli** — limiti u aplikaciji su prva linija obrane, a ne
zadnja.

---

## 4. Metrika i praćenje

Tri razine, od najkorisnije prema najdetaljnijoj.

### A) Analitika aplikacije — što korisnici pitaju

http://localhost:8000/analytics.html (samo admin)

Ovo je jedina stranica koja odgovara na pitanje *je li Korado dobar*:

- broj upita po danu i ukupno
- omjer 👍 / 👎
- razlozi negativnih ocjena (prekratko, van teme, netočno, ćirilica…)
- raspodjela pouzdanosti odgovora
- **najgore ocijenjena pitanja** — odatle kreće popravljanje
- **ispravci korisnika** — kad netko upiše točan odgovor

Filtriranje po zadnjih 7 / 30 / 90 dana.

> Ova stranica prikazuje pitanja korisnika doslovno. Zato je admin-only i zato
> je nemoj dijeliti dalje.

### B) Grafana — promet i brzina kroz vrijeme

http://localhost:3000 — korisnik `admin`, lozinka iz `GRAFANA_PASSWORD`.

Prometheus je već spojen kao izvor podataka (automatski, ne treba postavljati).
Novi graf: **Dashboards → New → Add visualization → Prometheus**, pa upiši jedan
od ovih upita:

```promql
# zahtjevi po endpointu
sum(http_requests_total) by (endpoint)

# prosječno trajanje odgovora po endpointu
sum(rate(http_request_latency_seconds_sum[1h])) by (endpoint)
  / sum(rate(http_request_latency_seconds_count[1h])) by (endpoint)

# greške
sum(http_requests_total{http_status=~"4..|5.."}) by (endpoint, http_status)

# odbijene prijave (pokušaj probijanja lozinke)
sum(http_requests_total{endpoint="/auth/login", http_status="401"})
```

Grafana pamti dashboarde između restarta (od sada — ima svoj volumen).

### C) Prometheus — sirovi upiti

http://localhost:9090 → **Graph**, isti upiti kao gore.
Provjera skupljanja: **Status → Targets** — `korado_web` mora biti `UP`.

> `korado_worker` je uvijek `DOWN`. To je normalno i tako je oduvijek — worker
> ne izlaže HTTP metriku.

### D) Zdravlje sustava i baze

```bash
make status                                    # je li web živ
curl -s -H "X-Admin-Token: $ADMIN_TOKEN" \
     http://localhost:8000/admin/database/health | jq
# → {"status":"healthy","episodes":90,"segments":7848,"qa_pairs":3631,...}
```

Isto vidiš i u `/admin.html` na vrhu stranice.

### E) Logovi

```bash
make logs-web       # aplikacija (upiti, greške, odbijene prijave)
make logs-worker    # ingestija
make logs           # sve
```

---

## 5. Nove epizode

1. Stavi MP3 u `./data/audio/`
2. Otvori http://localhost:8000/ingest.html (prijavljen kao admin)
3. Odaberi datoteku → **Ingest**, prati napredak uživo

Ingestija je duga (transkripcija + ekstrakcija). Radi u pozadini pa možeš
zatvoriti stranicu. Prema ranijem iskustvu: **do 3 epizode u ~4 sata**, i briši
MP3 nakon uspješne obrade.

Zaglavljen posao: `/ingest.html` ima **Recover** za pojedini video ID.

---

## 6. Backup i vraćanje

```bash
make db-backup     # → backups/korado_YYYYMMDD_HHMMSS.sql
make db-restore    # vrati iz zadnjeg backupa
```

Radi backup **prije** svake migracije, prije `make clean` i prije rotacije
lozinke baze. Backup je obična SQL datoteka; čuvaj kopiju izvan ovog računala.

Što backup ne pokriva: MP3-ove u `data/audio/` i preuzete modele (`hf_cache`,
oni se mogu ponovno preuzeti).

---

## 7. Redovito održavanje

```bash
make prune-traces   # briše zapise upita starije od 90 dana (piše i u izjavi o privatnosti)
df -h /             # disk — vidi upozorenje dolje
docker system df    # koliko Docker troši
```

**Disk.** Ovo računalo je bilo na 99% popunjenosti; Docker build cache je narastao
na 46 GB i tiho zaustavio build. Ako `make rebuild` visi bez napretka, provjeri
disk pa očisti *neiskorišteni* cache:

```bash
docker builder prune -f     # sigurno, briše samo cache koji se ne koristi
```

---

## 8. Provjere kad nešto ne štima

```bash
make test    # unit testovi (57 prolazi; test_rag_regression pada — vidi napomenu)
make smoke   # 24 end-to-end provjere prijave i ovlasti
```

| Simptom | Uzrok i rješenje |
|---|---|
| Sve stranice bacaju na `/login.html` | Nisi prijavljen, ili je sesija istekla (30 dana) |
| Prijavljen sam, ali chat kaže "čeka odobrenje" | Račun nije odobren — `/admin.html` → Korisnici |
| Svaki POST vraća 403 "Neispravan izvor zahtjeva" | `PUBLIC_ORIGIN` u `.env` ne odgovara stvarnoj adresi. Točan razlog piše u `make logs-web` |
| "Dosegli ste dnevni limit" | Očekivano za obične korisnike. Podigni `ASK_DAILY_LIMIT` ili odobri kao admina |
| 429 pri prijavi | 5 pokušaja / 15 min po IP-u. Pričekaj ili očisti brojač (vidi dolje) |
| Grafana prazna | Provjeri Prometheus → Status → Targets; `korado_web` mora biti UP |
| Prometheus: "permission denied ... admin_token" | `make monitoring-token && docker compose restart prometheus` |
| Aplikacija se ne spaja na bazu | Lozinka u `.env` ≠ lozinka u bazi (vidi §3) |

Ručno brisanje brojača prijava:

```bash
docker compose exec -T web python -c "
import os, redis
r = redis.from_url(os.environ['REDIS_URL'], decode_responses=True)
for k in r.keys('ratelimit:login:*'): r.delete(k)
print('ocisceno')"
```

> **Napomena o testovima:** `tests/test_rag_regression.py` pada (~54% pitanja
> dohvaća drugi izvor nego kad su snimljeni referentni podaci). To nije
> posljedica uvođenja logina — fixturi su stariji od prelaska na BGE-M3
> embeddinge. Otvoreno je pitanje treba li ih presnimiti ili je retrieval
> stvarno slabiji. Vidi [PROMJENE_2026-08-17.md](PROMJENE_2026-08-17.md).

---

## 9. Izlazak na internet

Trenutno je sve dostupno **samo s ovog računala**. Za javni pristup preko
Tailscale Funnela — stabilan HTTPS URL, bez kupnje domene — koraci su u
[DEPLOY.md, poglavlje 5](DEPLOY.md).

Ukratko: instaliraš Tailscale, upališ `tailscale funnel 8000`, u `.env` postaviš
`PUBLIC_ORIGIN` na dobiveni URL, `COOKIE_SECURE=true` i
`TRUST_PROXY_HEADERS=true`, pa `make rebuild`.

**Prije nego to napraviš:** rotiraj API ključeve, promijeni admin lozinku i
riješi pitanje suglasnosti osobe čiji se glas i persona koriste.
