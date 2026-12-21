# Foyen Transkriptportal (MVP v1)

Gemensam fleranvändar-webbportal för ordagrann svensk förhörstranskribering (`KBLab/kb-whisper-large`), lokal röstuppdelning (`sherpa-onnx`), samredigering i realtid och manipuleringsskyddad historik – byggd för svensk egen drift (`https://transkribering.foynet.se`).

## Huvudfunktioner (MVP v1)
- **Samredigering i realtid (REST + SSE):** Flera jurister/assistenter kan arbeta samtidigt i samma förhör. Mjuka redigeringslås (30 s + **[Ta över]**), krockbevarande `409`-konfliktlist, idempotens (`client_op_id`), och per-användar kompenserande **Ångra (`⌘Z`)**.
- **Komplett, manipuleringsskyddad historik:** Append-only `transcript_events` (hash-kedjad per inspelning med `BEFORE UPDATE/DELETE`-spärr i PostgreSQL) + `security_audit_events` för läsning, ljudströmning, export och ACL/jäv.
- **Klang.ai-inspirerad redigerare (Foyflow-stil):** 2-kolumns `Stycken`-vy, fast bottenspelare (`▶/⏸`, `−5 s`, `+5 s`, `0.75×–2×`), `▶` på varje enskild mening, **"Vem talar?"**-ruta med `▶ Lyssna på rösten` (default = bara detta stycke + kryssruta för alla), klickbar `TALARE`-rad, `Sök & ersätt`, sammanfattning och klickbara `✓/×`-förslag.
- **Säkerhet & Advokatsekretess (VRGA §§ 2.2.3 & 7.12.2):**
  - Direkt **Microsoft Entra ID OIDC (PKCE)** på egen subdomän + `__Host-`-cookie.
  - **Skapare-enbart** som standard på nya ärenden + **etiska väggar (jävsspärr, deny overrides allow)** med omedelbar live-återkallelse (`policy_epoch`).
  - **Sandlådad ML-worker** på Docker `--internal`-nätverk med **noll utgående internetåtkomst**, inga databaslösenord och inga AI-nycklar.
- **Export:** `.docx` (med målrubrik, granskningsstatus, SHA-256 och revision), `.txt`, `.srt` och Schema v2 `.json`.

## Testa lokalt på Mac (1 kommando, inget Docker krävs)

```bash
chmod +x scripts/dev.sh
./scripts/dev.sh
```

Öppna `http://127.0.0.1:8040` i **två webbläsarfönster** (logga in som *Anna Lind (Ägare)* i det ena och *Karin Holm (Redigerare)* i det andra, eller *Erik Berg (Jävsspärrad)* för att testa etisk vägg) för att testa samredigering, redigeringslås, jävsspärr och historik i realtid!

Vill du även köra den riktiga lokala ML-workern på Macens GPU för uppladdade ljudfiler:

```bash
TP_API_URL=http://127.0.0.1:8040 TP_STORAGE_DIR="$PWD/local-data/storage" \
  uv run --python 3.12 --with httpx --with numpy --with faster-whisper --with sherpa-onnx python worker/run_worker.py
```

## Driftsättning på Foyen-servern (`transkribering.foynet.se`)

1. **DNS & TLS:** Peka `transkribering.foynet.se` till Foyen-servern och hämta Let's Encrypt-certifikat.
2. **Entra ID:** Registrera OIDC-app med Redirect URI `https://transkribering.foynet.se/api/auth/callback` (scope `openid profile email`) begränsad till Foyens personalgrupp.
3. **Förladda modeller på värden** (en gång, så workern kör helt utan internetåtkomst):
   - `KBLab/kb-whisper-large` → `/storage/transcription-portal/models/kb-whisper-large`
   - `sherpa-onnx` diariseringsmodeller → `/storage/transcription-portal/models/diarisering`
4. **Konfigurera & starta:**
   ```bash
   sudo mkdir -p /opt/transcription-portal /storage/transcription-portal/{files,pgdata,models}
   cp docker-compose.yml deploy/deploy.sh /opt/transcription-portal/
   cp deploy/.env.example /opt/transcription-portal/.env && chmod 600 /opt/transcription-portal/.env
   # Fyll i .env, lägg in deploy/nginx-transkribering.conf.example i /etc/nginx/sites-enabled/
   sudo nginx -t && sudo systemctl reload nginx
   /opt/transcription-portal/deploy.sh
   ```

## Köra tester

```bash
uv run --python 3.12 --extra dev pytest -v
```
