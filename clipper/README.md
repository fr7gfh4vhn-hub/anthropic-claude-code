# clipper

Transformă un video lung (podcast, stream, interviu) în clipuri scurte **verticale 9:16** pentru TikTok / YouTube Shorts / Instagram Reels: alege automat cele mai bune momente cu Claude, încadrează vorbitorul după față și arde subtitrări „karaoke”.

```bash
python main.py "https://www.youtube.com/watch?v=..." --clips 8 --lang ro
python main.py podcast.mp4 --clips 5
```

Rezultatul ajunge în `output/<nume_video>/`:

```
output/<nume_video>/
├── clip_01.mp4 … clip_08.mp4   # 1080x1920, sortate după scor (clip_01 = cel mai bun)
├── clips.json                  # titluri, hook-uri, motive, scoruri, timpi, textul rostit
├── transcript.json             # cache transcriere (nu se re-transcrie la rulări noi)
└── selection.json              # cache selecție Claude (nu se plătește din nou la re-randare)
```

## Instalare

**1. Cerințe de sistem**

- Python **3.10+**
- **ffmpeg** compilat cu **libass** (pentru subtitrări)
  - Ubuntu/Debian: `sudo apt install ffmpeg`
  - macOS: `brew install ffmpeg`
  - Windows: descarcă un build „full” de la https://www.gyan.dev/ffmpeg/builds/ și adaugă-l în `PATH`
- Linux fără interfață grafică (server, Docker): MediaPipe are nevoie de `sudo apt install libegl1 libgles2`.
  Fără ele, clipper trece automat pe detectorul OpenCV (mai puțin precis).

Verificare: `ffmpeg -filters | grep " ass "` trebuie să afișeze o linie.

**2. Pachete Python**

```bash
cd clipper
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

**3. Cheia API Claude**

Creează o cheie la https://console.anthropic.com și pune-o în mediu:

```bash
export ANTHROPIC_API_KEY=sk-ant-...        # Windows PowerShell: $env:ANTHROPIC_API_KEY="sk-ant-..."
```

La prima rulare se descarcă automat modelul Whisper (de pe huggingface.co, ~500 MB pentru `small`) și modelul de detecție a feței (~230 KB, în `~/.cache/clipper/`).

## Utilizare

```
python main.py <URL sau fișier> [opțiuni]

  --clips N             numărul de clipuri (implicit 8, din config.yaml)
  --lang ro             limba vorbită (implicit: detectare automată)
  --config FILE         alt fișier de configurare (implicit ./config.yaml)
  --output DIR          alt folder de ieșire (implicit output/)
  --whisper-model M     tiny | base | small | medium | large-v3
  --min-duration S      durata minimă a unui clip (implicit 20)
  --max-duration S      durata maximă a unui clip (implicit 60)
  --no-subs             fără subtitrări
  --no-face             fără urmărirea feței (crop central)
  --force-transcribe    refă transcrierea chiar dacă există transcript.json
  --reselect            cere o selecție nouă de la Claude (altfel refolosește selection.json)
```

Exemple:

```bash
# Transcriere mai precisă pentru română (mai lent):
python main.py interviu.mp4 --clips 6 --lang ro --whisper-model medium

# Ai schimbat fontul sau culorile în config.yaml? Re-randează fără costuri:
python main.py interviu.mp4 --clips 6 --lang ro          # folosește ambele cache-uri

# Vrei alte momente:
python main.py interviu.mp4 --clips 6 --lang ro --reselect
```

## Configurare (`config.yaml`)

Toate setările sunt comentate în fișier. Cele mai folosite:

| Secțiune | Cheie | Ce face |
|---|---|---|
| `selection` | `num_clips`, `min_duration`, `max_duration` | câte clipuri și cât de lungi |
| `selection` | `model`, `effort` | modelul Claude (`claude-sonnet-5-5`) și cât de atent analizează |
| `transcription` | `model`, `device` | dimensiunea modelului Whisper; `cuda` dacă ai GPU NVIDIA |
| `subtitles` | `font`, `font_size`, `uppercase` | aspectul textului |
| `subtitles` | `primary_color`, `highlight_color`, `outline_color` | culori hex (`"#FFE000"` = galben) |
| `subtitles` | `min_words`, `max_words`, `max_chars`, `margin_v` | câte cuvinte pe ecran, poziția verticală |
| `render` | `crf`, `preset`, `fps` | calitate / viteză de encodare |
| `render.face_tracking` | `smoothing_seconds`, `dead_zone`, `max_speed` | cât de calm se mișcă încadrarea |

Fontul trebuie să fie instalat în sistem și să aibă diacritice românești (ș, ț). Pentru un font propriu (ex. Montserrat ExtraBold), pune fișierele `.ttf` într-un folder și setează `subtitles.fonts_dir` + `subtitles.font`.

## Cum funcționează

Fiecare etapă e un modul separat în `clipper/`:

1. **`download.py`**: fișierele locale sunt folosite direct; URL-urile se descarcă cu yt-dlp (max 1080p, mp4).
2. **`transcribe.py`**: faster-whisper cu timestamp-uri la nivel de cuvânt și filtru VAD. Audio-ul se extrage cu ffmpeg. Rezultatul se salvează în `transcript.json` (cache).
3. **`select_clips.py`**: transcriptul (cu timpi) merge la Claude (`claude-sonnet-5-5`) cu regulile: 20-60 s, început cu o frază care atrage, final pe o idee completă, fără tăieturi în mijlocul propoziției. Răspunsul e JSON strict (structured outputs) și se validează local:
   - capetele se aliniază pe granițele reale ale cuvintelor din Whisper, de preferat la început/sfârșit de propoziție;
   - se resping clipurile prea lungi/scurte sau suprapuse;
   - dacă JSON-ul e invalid sau sunt prea puține clipuri bune, se reîncearcă (implicit de 3 ori) cu mesaj exact despre ce a fost greșit.

   Transcriptul e trimis cu prompt caching, deci reîncercările costă puțin. Dacă modelul refuză cererea, API-ul o reia automat pe un model de rezervă (`selection.refusal_fallback`).
4. **`render.py`**: pentru fiecare clip:
   - se analizează ~5 cadre/s cu MediaPipe (fețele mici din cadrele late sunt căutate pe bucăți ale imaginii);
   - se alege vorbitorul (fața cea mai mare, cu „lipire” de cea urmărită deja);
   - golurile se completează prin interpolare;
   - mișcarea se netezește: zonă moartă, netezire gaussiană, limită de viteză. La schimbările bruște de cadru (tăieturi de montaj) încadrarea sare odată cu imaginea, nu „alunecă”;
   - fără față → crop central.

   Tăierea, crop-ul 9:16, scalarea la 1080x1920 și subtitrările se fac într-o **singură trecere ffmpeg**.
5. **`subtitles.py`**: subtitrări `.ass` cu 2-4 cuvinte pe ecran, împărțite echilibrat pe propoziții, font bold mare cu contur negru, cuvântul rostit evidențiat cu galben (și ușor mărit).
6. **`main.py`**: leagă etapele, afișează progresul, scrie `clips.json`.

## Erori frecvente

| Mesaj | Soluție |
|---|---|
| `Lipsește variabila de mediu ANTHROPIC_API_KEY` | `export ANTHROPIC_API_KEY=...` |
| `ffmpeg nu este instalat` / `nu are filtrul 'ass'` | instalează ffmpeg cu libass (vezi mai sus) |
| `Descărcarea a eșuat` | verifică URL-ul; `pip install -U yt-dlp` (YouTube schimbă des formatul) |
| `Nu pot încărca modelul Whisper` | prima rulare are nevoie de internet; pe GPU fără CUDA setează `device: cpu` |
| `MediaPipe indisponibil (libEGL.so.1 ...)` | `sudo apt install libegl1 libgles2` (altfel se folosește OpenCV) |
| `transcript.json din cache este corupt` | rulează cu `--force-transcribe` |

Codul de ieșire este 0 la succes (chiar dacă unele clipuri au eșuat, sunt raportate) și 1 la eroare.

## Limitări cunoscute

- „Vorbitorul” este fața cea mai mare și mai sigură din cadru, nu persoana care vorbește efectiv (nu se analizează mișcarea buzelor). La podcasturi cu două persoane în același cadru larg, încadrarea rămâne pe cea mai proeminentă.
- Detectorul MediaPipe (BlazeFace short-range) e făcut pentru fețe apropiate; fețele foarte mici din cadre foarte largi pot fi ratate, caz în care se folosește crop central.
- Calitatea subtitrărilor depinde de Whisper; pentru română, `medium` sau `large-v3` sunt vizibil mai bune decât `small`.
- Transcripturile foarte lungi (peste ~10 ore de vorbire) pot depăși contextul modelului.

## Teste

```bash
python -m pytest -q tests
```

Testele nu au nevoie de internet, cheie API sau model Whisper: testul end-to-end generează un video sintetic, folosește un transcript pregătit și înlocuiește clientul Claude cu unul simulat.
