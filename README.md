# ingest-ui

Ferramenta de **ingest/offload para set de filmagem** no terminal Linux, com interface em dois painéis (estilo Midnight Commander) e um motor Python (`ingestlib`) que cuida de:

- cópia de cartões e áudio externo com **checksum obrigatório (SHA-256 + XXH128)** e recibo;
- **retomada** após cancelar/interromper, quarentena de arquivo corrompido e lock contra execuções simultâneas;
- **espelho opcional em um segundo HD** (HD1 verificado → HD2, conferindo hash de novo);
- **auto-eject** do cartão removível só depois de 100% verificado;
- **transcode** dos clipes para **DNxHD 36 MXF OP-Atom + ALE** (perfil configurável);
- **áudio externo BWF/WAV** → MXF OP-Atom de áudio (um MXF por canal, TC do BWF);
- **AAF syncmap** por timecode, com vídeo + áudio de câmera + áudio externo e conferência dos MXF/UMID;
- verificação (`verify`), status consolidado (`status`), diagnóstico (`doctor`) e `eject` seguro.

![ingest-ui copiando um cartão com barra de progresso](docs/screenshot.png)

## Requisitos

- Linux (testado em Arch; usa caminhos de montagem em `/run/media/$USER`)
- Python 3.10+
- `ffmpeg` e `ffprobe` no PATH
- [`pyaaf2`](https://pypi.org/project/pyaaf2/) (`pip install -r requirements.txt`)
- `libxxhash` do sistema (usada via `ctypes`; ex.: `libxxhash.so.0`)
- `raw2bmx` + bibliotecas do [bmx](https://github.com/ebu/bmx) (usado no transcode)
  - o `raw2bmx` é procurado no PATH ou em `~/.local/bin/raw2bmx`; as libs em `~/.local/lib` (ou via `RAW2BMX` / `RAW2BMX_LIB`)
- `udisksctl` e `findmnt` para `eject`/auto-eject (opcionais)
- Alvo do transcode/AAF: **Avid Media Composer** (MXF OP-Atom/ALE/AAF)

## Instalação

```bash
git clone https://github.com/rudahssilva/ingest-ui.git
cd ingest-ui
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
chmod +x bin/ingest bin/ingest-ui tools/*.py

# com o venv ativado, os comandos podem ser chamados direto:
./bin/ingest doctor
./bin/ingest-ui

# opcional: deixar no PATH (funciona com o venv ativado; fora dele precisa ter as deps no python do sistema)
ln -sf "$PWD/bin/ingest" ~/.local/bin/ingest
ln -sf "$PWD/bin/ingest-ui" ~/.local/bin/ingest-ui
```

O `raw2bmx` e suas libs (bmx) precisam estar instalados à parte. Se estiverem em `~/.local/bin` e `~/.local/lib`, a ferramenta encontra sozinha; caso contrário use `RAW2BMX` e `RAW2BMX_LIB`.

## Uso rápido

### TUI

```bash
ingest-ui
```

Abre com dois painéis em `/run/media/$USER` (ou passe os caminhos: `ingest-ui ORIGEM DESTINO`).
**Painel esquerdo = origem, painel direito = destino.**

| Tecla | Ação |
|---|---|
| setas ↑↓ / PgUp / PgDn / Home / End | mover |
| ← | subir para a pasta mãe (volta com o cursor na pasta que saiu) |
| → / Enter | entrar na pasta / abrir arquivo (vídeo/áudio no `mpv`, resto `xdg-open`) |
| Tab | trocar de painel |
| `/` | pesquisa incremental na pasta atual (não recursiva; Esc restaura) |
| `i` | informações do arquivo (duração, fps, codec, resolução, bitrate, TC, áudio…) |
| `H` | opções de cópia: HD2 (espelho) e auto-eject |
| `M` | montar disco conectado (lista discos montáveis via `lsblk`/`udisksctl`) |
| F5 | Copy/Ingest (mostra resumo e pede OK; sha256+xxh128) |
| F6 | Transcode do dia (vídeo + áudio externo) |
| F7 | gerar AAF (completo com sha256 ou rápido) |
| F8 | Verify (quick ou full) |
| F9 | menu superior (Left/File/Command/Options/Right; Status, Doctor, AAF, Verify, opções…) — ou pressione a letra destacada: **L**eft, **F**ile, **C**ommand, **O**ptions, **R**ight |
| F2 | Doctor |
| F3 / F4 | visualizar / editar documento de texto (F4 não abre mídia no editor) |
| F1 / F10 | ajuda / sair |

Nos diálogos, **Tab / ← →** movem o foco entre os botões (**OK / Cancelar**), **Enter/Espaço** acionam o botão focado e **Esc/C** cancelam; também dá para clicar com o mouse. Durante uma operação, **Tab/←→ + Enter** ou **Esc/C** cancelam (o botão **Cancelar** fica focável). O idioma pode ser trocado em **F9 → Options → Idioma / Language** (ou `"lang": "en"` em `~/.config/ingest-ui.json`); a interface e os logs do motor têm versão em inglês e o texto em português foi acentuado.

### CLI

```bash
# copiar cartão (tudo, com checksum) para DAY_YYYY-MM-DD/<CARD>/
ingest copy --source /run/media/$USER/A001 --dest /mnt/HD1

# áudio externo (pasta só com WAV) -> DAY_.../AUDIO/<tape>/
ingest copy --source /run/media/$USER/210226 --dest /mnt/HD1

# espelhar HD1 -> HD2 depois que HD1 verificar 100%
ingest copy --source /run/media/$USER/A001 --dest /mnt/HD1 --mirror /mnt/HD2

# transcode (vídeo -> DNxHD 36 MXF + ALE; áudio -> MXF) no destino de mídia
ingest transcode /caminho/DAY_2026-02-21

# AAF syncmap (completo: reconfere sha256 dos originais; --quick: só existência/tamanho)
ingest aaf /caminho/DAY_2026-02-21 --quick

# reconferir as cópias contra copy.json
ingest verify /caminho/DAY_2026-02-21 --quick
ingest verify /caminho/DAY_2026-02-21 --full

ingest status /caminho/DAY_2026-02-21
ingest doctor
ingest mount --list              # discos conectados (montados e desmontados)
ingest mount /dev/sdb1           # monta (também aceita rótulo ou UUID)
ingest mount                     # interativo: lista e pergunta qual montar
ingest eject /run/media/$USER/A001
```

Aliases legados: `ingest --sync ...` → `aaf`, `ingest --doctor` → `doctor`.

## Layout no HD

```
DAY_2026-02-21/
  A001/                         # cartão (vídeo, RAW, sidecars)
  AUDIO/210226/                 # áudio externo (WAV/BWF)
  .ingest/
    copy.json                   # recibos: tamanho + sha256 + xxh128 + status
    result.json                 # resultado da última etapa
    receipts/*.csv              # recibo legível por cartão/áudio
    manifests/                  # manifestos de transcode/ALE
    logs/                       # logs de cada etapa
    locks/                      # locks de execução
    quarantine/                 # arquivos corrompidos encontrados
```

O transcode grava em `<INGEST_MEDIA_DEST>/Avid MediaFiles/MXF/<YYYYMMDD>/` e `<INGEST_MEDIA_DEST>/ALE/` (MXF, ALE, manifestos e `<DAY>_syncmap.aaf`). O `INGEST_MEDIA_DEST` é a raiz do disco/pasta de destino (default `~/ingest-media`); pode ser passado também por `--media-dest` nos subcomandos `copy`/`transcode`/`aaf`/`status`.

## Como o AAF é montado

- mesma câmera (ex.: `A001` + `A002`) compartilha a trilha principal;
- câmeras diferentes só ganham trilha própria se os TCs se sobrepõem (multicam);
- conflito de TC na mesma câmera gera trilha extra + aviso;
- áudio de câmera entra por canal; áudio externo entra agrupado por aparelho/TPE e por canal;
- vídeo/áudio sem par não é ignorado: entra no syncmap com aviso;
- TC inválido/ausente gera aviso (não aborta).

## Variáveis de ambiente

| Variável | Default | Para quê |
|---|---|---|
| `INGEST_MEDIA_ROOT` | `/run/media/$USER` | raiz onde cartões/HDs aparecem montados |
| `INGEST_MEDIA_DEST` | `~/ingest-media` | raiz do destino de mídia (Avid MediaFiles/ + ALE/ + AAF) |
| `INGEST_STATE_HOME` | `~/.local/state/ingest` | lista de dias conhecidos (`days.json`) |
| `INGEST_TOOLS_DIR` | `./tools` | pasta dos scripts `avid-ingest*.py` e `avid-day-aaf.py` |
| `RAW2BMX` | PATH ou `~/.local/bin/raw2bmx` | binário do `raw2bmx` |
| `RAW2BMX_LIB` | `~/.local/lib` | pasta das bibliotecas do bmx (`libbmx`, `libMXF`) |
| `INGEST_WIN_DRIVE_MAP` | vazio | mapeamento host→drive Windows para o fallback legado de WAV AMA no AAF, ex.: `/mnt/disk1=E:/;/mnt/disk2=I:/` |
| `INGEST_PROJECT` | `INGEST` | nome de projeto default dos scripts auxiliares |

## Observações e limites

- O foco é o fluxo **Avid**: o transcode assume 24 fps e BWF 48 kHz (o padrão dos scripts auxiliares); confira os perfis e teste antes de confiar em produção.
- RAW (BRAW/R3D/ARI/DNG etc.) é **copiado como backup**, mas não é transcodificado pelo `ffmpeg`.
- O `A001`/nomes de cartão seguem `^[A-Za-z]{1,4}\d{1,4}(_\d+)?$` para agrupamento por câmera; fora desse padrão o AAF trata como cartão separado.
- `eject` só desmonta cartão removível FAT/exFAT montado em `$INGEST_MEDIA_ROOT/<label>` e só se todas as cópias daquela origem estiverem 100% verificadas.
- Testado em Linux x86-64 com Arch, Python 3.14, pyaaf2 1.7.1, ffmpeg e bmx local. Use por sua conta e risco; mantenha backups.

## Licença

MIT — veja [LICENSE](LICENSE).
