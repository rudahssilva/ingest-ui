"""Idioma da interface (pt-BR / en) e pequenos ajustes de texto exibido.

O idioma fica em ~/.config/ingest-ui.json (chave "lang"), ou na variável
INGEST_LANG. A TUI usa tr(pt, en); mensagens do motor (logs/boxes) passam por
localize_output(), que corrige acentuação em português e traduz os padrões
mais comuns para inglês.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

_LANG = None


def _cfg_path():
    return Path.home() / ".config" / "ingest-ui.json"


def _read_cfg_lang():
    try:
        return json.loads(_cfg_path().read_text()).get("lang")
    except Exception:
        return None


def get_lang():
    global _LANG
    if _LANG is None:
        v = os.environ.get("INGEST_LANG") or _read_cfg_lang() or "pt"
        _LANG = "en" if str(v).lower().startswith("en") else "pt"
    return _LANG


def set_lang(lang):
    global _LANG
    _LANG = "en" if str(lang).lower().startswith("en") else "pt"


def tr(pt, en=None):
    """Retorna o texto no idioma atual (en opcional; se faltar, usa pt)."""
    if get_lang() == "en" and en is not None:
        return en
    return pt


# ---------------------------------------------------------------------------
# Ortografia pt-BR: acentos que faltavam nas mensagens antigas.
# Aplicado apenas em tokens de texto (nunca em caminhos/nomes de arquivo).
PT_WORDS = {
    "nao": "não", "cartao": "cartão", "cartoes": "cartões",
    "copia": "cópia", "copias": "cópias", "copiavel": "copiável",
    "opcao": "opção", "opcoes": "opções",
    "audio": "áudio", "audios": "áudios", "video": "vídeo", "videos": "vídeos",
    "midia": "mídia", "midias": "mídias", "duracao": "duração",
    "resolucao": "resolução", "informacao": "informação", "informacoes": "informações",
    "verificacao": "verificação", "transcodificacao": "transcodificação",
    "transcodificado": "transcodificado", "configuracao": "configuração",
    "selecao": "seleção", "confirmacao": "confirmação", "comparacao": "comparação",
    "execucao": "execução", "manutencao": "manutenção", "sessao": "sessão",
    "versao": "versão", "atencao": "atenção", "relatorio": "relatório",
    "usuario": "usuário", "usuarios": "usuários", "padrao": "padrão",
    "seguranca": "segurança", "referencia": "referência", "sequencia": "sequência",
    "concluido": "concluído", "concluida": "concluída",
    "concluidos": "concluídos", "concluidas": "concluídas",
    "saida": "saída", "saidas": "saídas", "memoria": "memória",
    "pagina": "página", "paginas": "páginas", "numero": "número",
    "proximo": "próximo", "proxima": "próxima", "proximos": "próximos",
    "proximas": "próximas", "ultimo": "último", "ultima": "última",
    "inicio": "início", "possivel": "possível", "disponivel": "disponível",
    "responsavel": "responsável", "invalido": "inválido", "invalida": "inválida",
    "invalidos": "inválidos", "invalidas": "inválidas",
    "obrigatorio": "obrigatório", "obrigatoria": "obrigatória",
    "obrigatorios": "obrigatórios", "obrigatorias": "obrigatórias",
    "removivel": "removível", "removiveis": "removíveis",
    "tambem": "também", "apos": "após", "ate": "até", "alem": "além",
    "entao": "então", "sao": "são", "estao": "estão", "sera": "será",
    "serao": "serão", "terao": "terão", "podera": "poderá",
"faca": "faça", "refaca": "refaça",
    "ja": "já", "so": "só",
    "conferencia": "conferência", "existencia": "existência",
    "selecionado": "selecionado", "selecione": "selecione",
    "carregando": "carregando", "executando": "executando",
    "aguarde": "aguarde", "cancelar": "cancelar", "cancelado": "cancelado",
    "cancelando": "cancelando", "iniciar": "iniciar", "iniciando": "iniciando",
    "legado": "legado", "legados": "legados",
    "corrompido": "corrompido", "corrompida": "corrompida",
    "quarentena": "quarentena", "dispositivo": "dispositivo",
    "bibliotecas": "bibliotecas", "dependencias": "dependências",
    "caminhos": "caminhos", "conhecidos": "conhecidos",
    "pendencias": "pendências", "pendencia": "pendência",
    "aviso": "aviso", "avisos": "avisos", "erro": "erro", "erros": "erros",
    "resumo": "resumo", "resultado": "resultado", "projeto": "projeto",
    "origem": "origem", "destino": "destino", "data": "data",
    "checksum": "checksum", "completo": "completo", "completa": "completa",
    "rapido": "rápido", "rapida": "rápida", "modo": "modo",
    "confirmar": "confirmar", "confirma": "confirma", "cancela": "cancela",
    "escolhe": "escolhe", "escolha": "escolha", "navegam": "navegam",
    "abre": "abre", "fecha": "fecha", "sai": "sai", "sobe": "sobe",
    "entra": "entra", "troca": "troca", "volta": "volta",
    "atual": "atual", "incremental": "incremental",
    "restaura": "restaura", "digita": "digita",    "retomavel": "retomável", "retomaveis": "retomáveis",
    "conteudo": "conteúdo", "conteudos": "conteúdos",
    "configuracoes": "configurações", "operacoes": "operações",
    "instrucoes": "instruções", "funcoes": "funções",
    "inacessivel": "inacessível", "ilegivel": "ilegível",
    "codigo": "código", "codigos": "códigos",
    "maximo": "máximo", "maxima": "máxima", "minimo": "mínimo", "minima": "mínima",
    "titulo": "título", "titulos": "títulos",
    "transcodificada": "transcodificada", "transcodificadas": "transcodificadas",
    "concluindo": "concluindo", "retomando": "retomando",
    "selecionar": "selecionar", "confirmar": "confirmar",
    "possiveis": "possíveis", "disponiveis": "disponíveis",
    "responsaveis": "responsáveis", "obrigatorias": "obrigatórias",

}


# ---------------------------------------------------------------------------
# Tradução de saída do motor (logs, caixas, avisos) para inglês.
# Frases longas primeiro; depois palavras soltas.
EN_PHRASES = [
    ("pode retirar o cartao com seguranca", "you can safely remove the card"),
    ("pode ejetar", "safe to eject"),
    ("nao liberado", "NOT released"),
    ("cartao(oes) seguro(s) para ejetar", "card(s) safe to eject"),
    ("copia 100% verificada", "copy 100% verified"),
    ("nada copiado/alterado", "nothing copied/changed"),
    ("nada para transcodificar", "nothing to transcode"),
    ("nao vou gerar aaf com o dia pela metade", "refusing to build AAF from an incomplete day"),
    ("nao transcodificado", "not transcoded"),
    ("copiado/verificado", "copied/verified"),
    ("nao encontrado/montado em", "not found/mounted at"),
    ("nao esta ok no copy.json", "is not OK in copy.json"),
    ("rode 'ingest copy' primeiro", "run 'ingest copy' first"),
    ("rode 'ingest transcode' primeiro", "run 'ingest transcode' first"),
    ("rode 'ingest transcode' para completar", "run 'ingest transcode' to finish"),
    ("depois 'ingest aaf'", "then 'ingest aaf'"),
    ("nao consegui preparar o destino", "could not prepare destination"),
    ("nao consegui achar", "could not find"),
    ("nao consegui ejetar", "could not eject"),
    ("nao consegui achar o dispositivo", "could not find device"),
    ("ja existe outra execucao desta etapa rodando", "another run of this stage is already active"),
    ("ja existe sem receipt", "already exists without a receipt"),
    ("ou proximo sufixo", "or next suffix"),
    ("origem sumiu durante a copia", "source disappeared during copy"),
    ("origem mudou durante a copia", "source changed during copy"),
    ("conteudo do cartao mudou durante a copia", "card contents changed during the copy"),
    ("cartao nao liberado", "card NOT released"),
    ("destino corrompido/quarentena", "corrupted destination/quarantine"),
    ("arquivo existente diferente/quarentena", "existing file differs/quarantine"),
    ("copia do cartao", "card copy"),
    ("copia do audio", "audio copy"),
    ("transcode de video incompleto", "video transcode incomplete"),
    ("transcode automatico", "automatic transcode"),
    ("progresso salvo no copy.json", "progress saved in copy.json"),
    ("rode copy de novo para retomar", "run Copy again to resume"),
    ("progresso por clipe/wav salvo", "per-clip/WAV progress saved"),
    ("rode transcode de novo para retomar", "run Transcode again to resume"),
    ("verify pode ser rodado de novo", "verify can be run again"),
    ("nada ficou pela metade", "nothing was left half-done"),
    ("pasta do dia invalida", "invalid day folder"),
    ("pasta de audio nao existe", "audio folder does not exist"),
    ("origem nao existe", "source does not exist"),
    ("origem vazia", "empty source"),
    ("nenhuma origem informada", "no source given"),
    ("nenhum receipt de copia", "no copy receipt"),
    ("nenhum manifesto de ingestao/transcode", "no ingest/transcode manifest"),
    ("manifesto invalido", "invalid manifest"),
    ("nao sei se esta tudo verificado", "cannot tell whether everything is verified"),
    ("ha copias incompletas/falhas dessa origem", "there are incomplete/failed copies of this source"),
    ("dessa origem estao 100% verificadas", "from this source are 100% verified"),
    ("copias registradas dessa origem", "copies recorded from this source"),
    ("desmontar/ejectar", "unmount/eject"),
    ("conferencia concluida", "check completed"),
    ("conferencia falhou", "check failed"),
    ("mxf/umid/ale/aaf conferidos normalmente", "MXF/UMID/ALE/AAF checked as usual"),
    ("so existencia/tamanho", "existence/size only"),
    ("sha256 dos originais sera pulado", "SHA-256 of originals will be skipped"),
    ("avisos", "warnings"), ("aviso", "warning"),
    ("erros", "errors"), ("erro", "error"),
    ("falhou", "failed"), ("falha", "failed"),
    ("cancelado pelo usuario", "cancelled by user"),
    ("interrompido", "interrupted"),
    ("rode", "run"), ("retoma", "resumes"), ("retomar", "resume"),
    ("retomavel", "resumable"), ("pode ser", "can be"),
    ("copiando do hd1 verificado para", "copying from verified HD1 to"),
    ("espelho: copiando", "mirror: copying"),
    ("espelho", "mirror"), ("espelhos", "mirrors"),
    ("seguindo sem espelho", "continuing without mirror"),
    ("origem", "source"), ("fontes", "sources"), ("origens", "sources"),
    ("destino", "destination"),
    ("cartao", "card"), ("cartoes", "cards"), ("cartao(oes)", "card(s)"),
    ("audio externo", "external audio"), ("audio", "audio"),
    ("video", "video"), ("clipes", "clips"), ("clipe", "clip"),
    ("arquivos", "files"), ("arquivo", "file"),
    ("pasta", "folder"), ("pastas", "folders"),
    ("dia", "day"), ("dias", "days"),
    ("copia", "copy"), ("copias", "copies"), ("copiado", "copied"),
    ("copiados", "copied"), ("copiadas", "copied"), ("copiando", "copying"),
    ("copiar", "copy"), ("copie", "copy"),
    ("verificado", "verified"), ("verificada", "verified"), ("verificados", "verified"),
    ("verificadas", "verified"), ("verificar", "verify"),
    ("concluido", "completed"), ("concluida", "completed"),
    ("concluidos", "completed"), ("concluidas", "completed"),
    ("concluindo", "completing"), ("concluir", "complete"),
    ("transcodificado", "transcoded"), ("transcodificados", "transcoded"),
    ("transcodificar", "transcode"),
    ("gerando", "generating"), ("gerado", "generated"), ("gerada", "generated"),
    ("gerar", "generate"),
    ("conferencia", "check"), ("conferido", "matched"), ("conferidos", "matched"),
    ("conferir", "check"), ("confere", "checks"),
    ("checando", "checking"), ("dependencias", "dependencies"),
    ("bibliotecas", "libraries"), ("discos", "disks"), ("discos montados", "mounted disks"),
    ("montado", "mounted"), ("montados", "mounted"),
    ("gravavel", "writable"), ("livres", "free"),
    ("caminhos", "paths"), ("estado real", "actual state"),
    ("dias conhecidos", "known days"), ("conhecido", "known"),
    ("sem copy.json", "no copy.json"),
    ("migrar dos dados legados", "migrate legacy data"),
    ("copiado", "copied"), ("pendente", "pending"),
    ("aguardando transcode", "waiting for transcode"),
    ("transcode pendente", "transcode pending"),
    ("copiado, transcode pendente", "copied, transcode pending"),
    ("cartao nao liberado", "card not released"),
    ("cartao seguro", "card safe"),
    ("nao", "not"), ("sim", "yes"),
    ("obrigatorios", "required"), ("obrigatorio", "required"),
    ("removivel", "removable"), ("removiveis", "removable"),
    ("seguranca", "safety"), ("conteudo", "contents"),
    ("tamanho", "size"), ("tamanho/mtime", "size/mtime"),
    ("existencia", "existence"), ("rapido", "quick"),
    ("completo", "full"), ("completa", "full"),
    ("lento", "slow"), ("pular", "skip"), ("pulado", "skipped"), ("pula", "skip"),
    ("selecionado", "selected"), ("selecione", "select"),
    ("informacao", "information"), ("informacoes", "information"),
    ("duracao", "duration"), ("resolucao", "resolution"),
    ("modificado", "modified"), ("executando", "running"),
    ("aguarde", "wait"), ("nao feche", "do not close"),
    ("cancelar", "cancel"), ("cancelando", "cancelling"),
    ("cancelado", "cancelled"), ("iniciando", "starting"),
    ("iniciar", "start"), ("mostra", "shows"), ("mostrar", "show"),
    ("escolhe", "chooses"), ("escolha", "choose"), ("confirma", "confirm"),
    ("cancela", "cancel"), ("fecha", "close"), ("abre", "open"),
    ("navegam", "navigate"), ("executa", "execute"),
    ("tambem", "also"), ("apos", "after"), ("ate", "until"),
    ("mudou", "changed"), ("sumiu", "disappeared"),
    ("vazia", "empty"), ("invalido", "invalid"), ("invalida", "invalid"),
    ("inacessivel", "unreachable"), ("ausente", "missing"),
    ("corrompido", "corrupted"), ("corrompida", "corrupted"),
    ("quarentena", "quarantine"), ("sufixo", "suffix"),
    ("primeiro", "first"), ("depois", "then"), ("durante", "during"),
    ("antes", "before"), ("sem", "without"), ("com", "with"),
    ("resumo", "summary"),
    ("modo", "mode"),
    ("relatorio", "report"),
    ("relatorios", "reports"),
    ("ver relatorio", "see report"),
    ("originais", "originals"),
    ("trilhas de video", "video tracks"),
    ("trilhas de audio", "audio tracks"),
    ("trilhas", "tracks"),
    ("trilha", "track"),
    ("de video", "video"),
    ("de audio", "audio"),
    ("audios externos", "external audio"),
    ("externos", "external"),
    ("externo", "external"),
    ("cartao(oes)", "card(s)"),
    ("origem(ns)", "source(s)"),
    ("camera(s)", "camera(s)"),
    ("erro(s)", "error(s)"),
    ("aviso(s)", "warning(s)"),
    ("audio(s)", "audio(s)"),
    ("video(s)", "video(s)"),
    ("tamanho/mtime", "size/mtime"),
    ("existencia/tamanho", "existence/size"),
    ("dos originais", "of originals"),
    ("do dia", "of the day"),
    ("do cartao", "of the card"),
    ("do audio", "of the audio"),
    ("do video", "of the video"),
    ("do hd", "of the HD"),
    ("tc suspeito de video", "suspicious video TC"),
    ("tc suspeito de audio", "suspicious audio TC"),
    ("mediana do dia", "day median"),
    ("camera", "camera"),
    ("cameras", "cameras"),
    ("verificar", "verify"),
    ("desmontar", "unmount"),
    ("ejectar", "eject"),
    ("dispositivo", "device"),
    ("conhecido", "known"),
    ("conhecidos", "known"),
    ("legado", "legacy"),
    ("legados", "legacy"),
    ("bibliotecas", "libraries"),
    ("dependencias", "dependencies"),
    ("caminhos", "paths"),
    ("avisos", "warnings"),
    ("aviso", "warning"),
    ("erros", "errors"),
    ("erro", "error"),
    ("resumo", "summary"),
    ("resultado", "result"),
    ("projeto", "project"),
    ("dia", "day"),
    ("dias", "days"),
    ("hora", "time"),
    ("tempo", "time"),
    ("inicio", "start"),
    ("final", "end"),
    ("modo", "mode"),
    ("total", "total"),
    ("livres", "free"),
    ("escolha", "choose"),
    ("selecione", "select"),
    ("informacao", "information"),
    ("duracao", "duration"),
    ("resolucao", "resolution"),
    ("modificado", "modified"),
    ("tamanho", "size"),
    ("tipo", "type"),
    ("nome", "name"),
    ("caminho", "path"),
    ("pasta", "folder"),
    ("pastas", "folders"),
    ("arquivo", "file"),
    ("arquivos", "files"),
    ("cartao", "card"),
    ("cartoes", "cards"),
    ("copiar", "copy"),
    ("copiando", "copying"),
    ("copiado", "copied"),
    ("copiada", "copied"),
    ("copiados", "copied"),
    ("copiadas", "copied"),
    ("verificado", "verified"),
    ("verificada", "verified"),
    ("verificados", "verified"),
    ("verificadas", "verified"),
    ("concluido", "completed"),
    ("concluida", "completed"),
    ("concluidos", "completed"),
    ("concluidas", "completed"),
    ("transcodificado", "transcoded"),
    ("transcodificados", "transcoded"),
    ("falhou", "failed"),
    ("falha", "failed"),
    ("cancelado", "cancelled"),
    ("cancelada", "cancelled"),
    ("cancelar", "cancel"),
    ("cancela", "cancel"),
    ("executando", "running"),
    ("aguarde", "wait"),
    ("nao", "not"),
    ("sem", "without"),
    ("com", "with"),
    ("para", "to"),
    ("do", "of"),
    ("da", "of"),
    ("dos", "of"),
    ("das", "of"),
    ("no", "in"),
    ("na", "in"),
    ("nos", "in"),
    ("nas", "in"),
    ("em", "in"),
    ("de", "of"),
    ("e", "and"),
    ("ou", "or"),
    ("que", "that"),
    ("data detectada", "detected date"),
    ("destino de midia nao encontrado/montado em", "media destination not found/mounted at"),
    ("destino de midia montado", "media destination mounted"),
    ("destino de midia gravavel", "media destination writable"),
    ("destino de midia", "media destination"),
    ("midia", "media"),
    ("data do sistema (fallback)", "system date (fallback)"),
    ("data de criacao do clipe (metadata)", "clip creation date (metadata)"),
    ("nome do arquivo + mtime", "filename + mtime"),
    ("nome da pasta de audio (ddmmyy)", "audio folder name (DDMMYY)"),
    ("pasta day_ informada como destino", "DAY_ folder given as destination"),
    ("--day informado", "--day given"),
    ("tc inicial", "start TC"),
    ("mediana do dia", "day median"),
    ("tc suspeito de video", "suspicious video TC"),
    ("tc suspeito de audio", "suspicious audio TC"),
    ("cartao(oes)", "card(s)"),
    ("origem(ns)", "source(s)"),
    ("camera(s)", "camera(s)"),
    ("erro(s)", "error(s)"),
    ("aviso(s)", "warning(s)"),
    ("audio(s)", "audio(s)"),
    ("video(s)", "video(s)"),
    ("tamanho/mtime", "size/mtime"),
    ("existencia/tamanho", "existence/size"),
    ("de video", "video"),
    ("de audio", "audio"),
    ("trilhas de video", "video tracks"),
    ("trilhas de audio", "audio tracks"),
    ("montar disco conectado", "mount connected disk"),
    ("montar disco", "mount disk"),
    ("disco montado", "disk mounted"),
    ("discos conectados", "connected disks"),
    ("disco conectado", "connected disk"),
    ("disco", "disk"), ("discos", "disks"),
    ("montado", "mounted"), ("montados", "mounted"),
    ("desmontado", "unmounted"), ("desmontados", "unmounted"),
    ("conectado", "connected"), ("conectados", "connected"),
    ("sistema de arquivos", "filesystem"),
    ("dispositivo", "device"), ("dispositivos", "devices"),
    ("encontrado", "found"), ("encontrados", "found"),
    ("nenhum disco conectado desmontado encontrado", "no unmounted connected disk found"),
    ("nenhum disco conectado desmontado para montar", "no unmounted connected disk to mount"),
    ("nenhum disco com sistema de arquivos encontrado", "no filesystem disk found"),
    ("já está montado em", "is already mounted at"),
    ("já está montado", "is already mounted"),
    ("número ou dispositivo para montar", "number or device to mount"),
    ("vazio = sair", "empty = exit"),
    ("falhou ao montar", "failed to mount"),
    ("ponto de montagem", "mount point"),
    ("montar", "mount"),
]

# palavras em português que não devem ser traduzidas por serem nomes técnicos
_EN_KEEP = {
    "ingest", "copy", "transcode", "aaf", "mxf", "ale", "dnxhd", "umid",
    "media_dest", "raw", "mov", "wav", "bwf", "json", "sha256", "xxh128", "ok",
    "fail", "pass", "status", "doctor", "verify", "eject", "proxy", "hd1",
    "hd2", "mastermobs", "compositionmob", "compositionmob", "tc", "fps",
    "ffmpeg", "ffprobe", "raw2bmx", "pyaaf2", "libxxhash",
}


_FOLD_FROM = "áàâãäéèêëíìîïóòôõöúùûüçÁÀÂÃÄÉÈÊËÍÌÎÏÓÒÔÕÖÚÙÛÜÇ"
_FOLD_TO = "aaaaaeeeeiiiiooooouuuucAAAAAEEEEIIIIOOOOOUUUUC"
_FOLD = str.maketrans(_FOLD_FROM, _FOLD_TO)


def _fold(text):
    return str(text).translate(_FOLD)


def _case_like(src, dst):
    if not src:
        return dst
    if src.isupper():
        return dst.upper()
    if src[0].isupper():
        return dst[:1].upper() + dst[1:]
    return dst


def _word_sub(text, mapping, skip=frozenset()):
    def repl(m):
        w = m.group(0)
        fw = _fold(w).lower()
        if fw in skip:
            return w
        if fw in mapping:
            return _case_like(w, mapping[fw])
        return w
    return re.sub(r"[A-Za-zÀ-ÿ]+", repl, text)


def _protect_tokens(text, fn):
    """Aplica fn em tokens de texto; pula caminhos, comandos e nomes de arquivo."""
    out = []
    for part in re.split(r"(\s+)", text):
        if not part or part.isspace():
            out.append(part)
            continue
        if any(c in part for c in "/\\~") or "://" in part:
            out.append(part)
            continue
        # tokens com extensão/underscore (arquivo.json, A001_C001) ficam
        if "." in part or "_" in part:
            out.append(part)
            continue
        out.append(fn(part))
    return "".join(out)


_ANSI_RE = re.compile(r"(\x1b\[[0-9;]*m)")


def _fold_map(entries):
    out = {}
    for pt, en in entries:
        k = _fold(pt).lower()
        if k not in out:
            out[k] = en
    return out


def _is_phrase(pt):
    return (" " in pt) or any(c in pt for c in "()/-")


_EN_WORDS = _fold_map([(pt, en) for pt, en in EN_PHRASES if not _is_phrase(pt)])
_EN_MULTI = sorted([(_fold(pt).lower(), en) for pt, en in EN_PHRASES if _is_phrase(pt)],
                   key=lambda x: -len(x[0]))


def _phrase_sub(text, pt_flat, en):
    pat = re.escape(pt_flat).replace(r"\ ", r"\s+")
    pat = r"(?<![A-Za-z])" + pat + r"(?![A-Za-z])"
    flat = _fold(text)
    out = []
    pos = 0
    for m in re.finditer(pat, flat, flags=re.I):
        out.append(text[pos:m.start()])
        out.append(_case_like(m.group(0), en))
        pos = m.end()
    if pos == 0:
        return text
    out.append(text[pos:])
    return "".join(out)


def _localize_chunk(chunk):
    if not chunk:
        return chunk
    if get_lang() == "en":
        s = chunk
        if s == "e":
            return s
        for pt, en in _EN_MULTI:
            s = _phrase_sub(s, pt, en)
        s = _protect_tokens(s, lambda tok: _word_sub(tok, _EN_WORDS, skip=_EN_KEEP))
        return s
    s = _protect_tokens(chunk, lambda tok: _word_sub(tok, PT_WORDS))
    s = s.replace("existencia/tamanho", "existência/tamanho")
    s = s.replace("Cartão(oes) seguro(s)", "Cartões seguros")
    s = s.replace("cartão(oes) seguro(s)", "cartões seguros")
    s = s.replace("Cartão(oes)", "Cartões").replace("cartão(oes)", "cartões")
    return s


def localize_output(text):
    """Traduz/acentua texto de saída do motor preservando códigos ANSI."""
    if text is None:
        return text
    s = str(text)
    if "\x1b[" in s:
        parts = _ANSI_RE.split(s)
        return "".join(p if _ANSI_RE.fullmatch(p) else _localize_chunk(p) for p in parts)
    return _localize_chunk(s)
