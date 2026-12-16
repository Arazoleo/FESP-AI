"""
Perguntas diretas sobre o histórico carregado de um(a) estudante do BCC, do jeito
que a coordenação faz: "ele tem reprovação?", "qual a nota em X?", "está no prazo?",
"e se reprovar em Y?".

Só lê fatos do histórico e refaz a auditoria de formatura.py: nada aqui passa por
LLM. O que o histórico não diz é dito como tal.
"""

from __future__ import annotations

import math
import re
from typing import Dict, List, Optional, Tuple

from . import formatura as f
from .nomes_uc import chave

# a pergunta fala de alguém, e não do curso em geral
_PESSOA = re.compile(
    r"\b(?:me|em\s+que\s+situacao|el[ea]|del[ea]|nel[ea]|alun[oa]|estudante|meus?|minhas?|eu|fiz|cursei|passei|reprovei|tenho|cumpri|"
    r"(?:ess[ea]|est[ea])\s+(?:historico|pessoa))\b")
_NOME_PROPRIO = re.compile(r"\b(?:[oa]|d[oa])\s+([A-ZÀ-Ý][a-zà-ÿ]{2,})\b")
_FORA = re.compile(
    r"\b(?:professor\w*|docentes?|prof|ementa|horario|sala|ofert\w+|vagas?|pre[\s-]?requisitos?|tranca\w*|"
    r"prorrog\w+|monitoria|palestras?|estagio\s+obrigatorio\s+d|em\s+geral|simul\w+|previsao|preciso\s+tirar|"
    r"de\s+outr[ao])\b")
_QUANTO = r"\b(?:quant[oa]s?|cumpri\w*|complet\w+|falta\w*|tem|tenho|total|fech\w+)\b"

_TIPOS: List[Tuple[str, "re.Pattern"]] = [(n, re.compile(p)) for n, p in (
    ("reprovacoes", r"\breprov(?!\w*\s+em\s+\w+.*\bquando\b)\w+"),
    ("enade", r"\benade\b"),
    ("libras", r"\blibras\b"),
    ("estagio", r"\bestagios?\b"),
    ("prazo", r"\bprazo\b|\bjubil\w+|\b(?:quantos?|que)\s+(?:semestres?|anos?|tempo)\b.*\b(?:curs|est[au]|faz|entrou|ja)\w*"),
    ("tcc", r"\btcc\b|\btrabalho\s+de\s+conclusao\b"),
    ("cursando", r"\bcursando\b|\bmatriculad[oa]\b|\bem\s+curso\b|\bfazendo\b.*\b(?:agora|semestre)\b"),
    ("extensao", rf"{_QUANTO}.*\bextens(?:ao|ionistas?)\b|\bextensao\b.*{_QUANTO}"),
    ("ac", rf"{_QUANTO}.*\bcomplementar\w*|\bcomplementar\w*.*{_QUANTO}"),
    ("fixas", r"\b(?:obrigatori[ao]s?|fixas?)\b"),
    ("eletivas", r"\beletivas?\b.*\b(?:fez|fiz|curs\w+|conclui\w*|cumpri\w*|aprovad\w*|tem|tenho)\b|"
                 r"\b(?:fez|fiz|cursou|cursei)\b.*\beletivas?\b"),
    ("notas", r"\bnotas\b|\bboletim\b"),
    ("uc", r"\bnota\b|\bpass(?:ou|ei)\b|\baprovad[oa]\b|\bfrequencia\b|\bfez\b|\bfiz\b|\bcurs(?:ou|ei)\b|\bquando\b"),
)]
_REPROVAR = re.compile(r"\b(?:se|caso)\b.*\b(?:reprov\w+|nao\s+pass\w+|bomb\w+|perder)\b")
_RESUMO = re.compile(r"\b(?:resum\w+|panorama|visao\s+geral|situacao)\b.*\b(?:alun[oa]|estudante|dele|dela|historico|"
                     r"academic[ao]|caso)\b")


def _linhas(hist: Dict) -> List[Dict]:
    return list(hist.get("disciplinas") or [])


def _em_curso(hist: Dict) -> Dict[str, str]:
    return {str(d["codigo"]): d["nome"] for d in _linhas(hist) if "CURSO" in (d.get("situacao") or "").upper()}


def _citadas(hist: Dict, pergunta: str) -> List[str]:
    q = re.sub(r"\btcc\b(?!\s*i)", " ", f._fold(pergunta))
    return f._ucs_citadas(hist, q)


def classificar(hist: Optional[Dict], pergunta: str, em_dialogo: bool = False) -> Optional[str]:
    """Que consulta é esta? None se não for sobre o histórico carregado."""
    if not f.aplicavel(hist):
        return None
    q = f._fold(pergunta)
    if _FORA.search(q) or f._OUTRO_CURSO.search(q) or f._REFAZ.search(q):
        return None
    if _REPROVAR.search(q):
        return "se_reprovar" if _alvo_reprovacao(hist, pergunta) else None
    nomes = {p for d in _linhas(hist) for p in chave(d["nome"]).split()}
    proprio = any(chave(m) not in nomes for m in _NOME_PROPRIO.findall(pergunta or ""))
    if not (em_dialogo or proprio or _PESSOA.search(q)):
        return None
    if _RESUMO.search(q):
        return "resumo"
    # pedir a lista de um grupo ou falar de aceite é assunto da auditoria
    if f._GRUPO.search(q) or f._PORQUE.search(q) or re.search(r"\binterdisciplinar", q):
        return None
    if re.search(r"\b(?:aceit|defer|indefer|recus|negad|neg[oa]u?\b|valid)\w*", q) and f._ucs_citadas(hist, pergunta):
        return None
    for nome, padrao in _TIPOS:
        if not padrao.search(q):
            continue
        if nome == "extensao" and re.search(r"\bcomplementar\w*\s+extensionista|\beletivas?\b", q):
            continue
        if nome == "ac" and re.search(r"\bextensionista", q):
            continue
        if nome == "prazo" and re.search(r"\b(?:falta\w*|conseg\w+)\b", q):
            continue
        if nome == "fixas" and not re.search(r"\b(?:falta\w*|nao|tod[ao]s|fez|fiz|curs\w+|cumpri\w*|ainda)\b", q):
            continue
        if nome == "uc" and not (_citadas(hist, pergunta) or _fora_do_historico(hist, pergunta)):
            continue
        return nome
    return None


def _alvo_reprovacao(hist: Dict, pergunta: str) -> List[str]:
    curso = _em_curso(hist)
    q = f._fold(pergunta)
    alvo = [c for c in f._ucs_citadas(hist, pergunta) if c in curso]
    if not alvo and re.search(r"\btcc\b", q):
        alvo = [c for c, n in curso.items() if "conclusao" in chave(n) or chave(n).startswith("tcc")]
    if not alvo and re.search(r"\b(?:tudo|todas|essas|as\s+duas|nas\s+duas)\b", q):
        alvo = list(curso)
    return alvo


def _fora_do_historico(hist: Dict, pergunta: str) -> Optional[str]:
    """UC conhecida do BCC, citada pelo nome, que não está no histórico."""
    alvo = f" {chave(pergunta)} "
    s = f.seed()
    nomes = [u["nome"] for u in s["fixas"]] + [u["nome"] for g in s["grupos"].values() for u in g["ucs"]]
    tem = {chave(d["nome"]) for d in _linhas(hist)}
    achados = [n for n in nomes if f" {chave(n)} " in alvo and chave(n) not in tem]
    return max(achados, key=len) if achados else None


def _num(x) -> str:
    return "-" if x is None else f"{x:.1f}".replace(".", ",")


def _linha_uc(d: Dict) -> str:
    sit = (d.get("situacao") or "").lower()
    nota = f", nota {_num(d['nota'])}" if d.get("nota") is not None else ""
    freq = f", frequência {d['freq']}%" if d.get("freq") not in (None, "") else ""
    return f"{f._exibir(d['nome'])} ({d.get('ano_sem') or 's/ semestre'}): {sit}{nota}{freq}"


def _semestres(hist: Dict) -> List[str]:
    return sorted({d["ano_sem"] for d in _linhas(hist) if re.match(r"^\d{4}/[12]$", str(d.get("ano_sem") or ""))})


def _idx(sem: str) -> int:
    a, s = sem.split("/")
    return int(a) * 2 + int(s) - 1


def _rot(i: int) -> str:
    return f"{i // 2}/{i % 2 + 1}"


def _prazo(hist: Dict) -> str:
    sems = _semestres(hist)
    if not sems:
        return "Não consegui ler os semestres do histórico, então não dá para calcular o prazo."
    minimo = max(int(u["termo"]) for u in f.seed()["fixas"])
    ini, fim = _idx(sems[0]), _idx(sems[-1])
    maximo = math.ceil(minimo * 1.5)
    L = [f"**Prazo:** o primeiro semestre no histórico é {sems[0]} e o último é {sems[-1]}: "
         f"**{fim - ini + 1}º semestre** desde o início.", "",
         f"- Duração regular: {minimo} semestres.",
         f"- Máximo no período integral (+50%): **{maximo} semestres**, até **{_rot(ini + maximo - 1)}** "
         f"contando desde {sems[0]}.",
         f"- Excepcionalmente, com aprovação da Comissão de Curso e do Conselho de Graduação: até {minimo * 2} "
         f"semestres ({_rot(ini + minimo * 2 - 1)})."]
    L.append("\nContei desde o primeiro semestre cursado: o PPC do BCC (seção 2.8) conta o tempo a partir do ingresso "
             "no BCT, e não da progressão para o BCC.")
    if ini < 2023 * 2:
        L.append("\nTurmas de 2020 a 2022 têm 2 semestres a mais (Portaria 566/2022), que não somei aqui.")
    L.append("\nTrancamentos não entram nesta conta. *Regra: Resolução CONSU 246/2023, Art. 151.*")
    return "\n".join(L)


def _eletivas(a: Dict) -> str:
    onde = {c: (q, m) for c, q, _, m in a["final"]["alocacao"]}
    blocos: Dict[str, List[str]] = {}
    for c, u in a["ucs"].items():
        if f._bate(f._indices()["fixas"], c, u["nome"]) is not None:
            continue
        q, m = onde.get(c, ("", ""))
        marca = (" (em curso)" if u["estado"] == 1 else "") + (" (depende de aceite)" if m == "inferido" else "")
        blocos.setdefault(q, []).append(f"{f._n(a, c)} ({int(u.get('ch') or 0)}h){marca}")
    L = ["**Eletivas e extensionistas do histórico, e onde cada uma conta:**", ""]
    for q in ("g1", "g2", "g3", "ext", "inter"):
        if blocos.get(q):
            L.append(f"- **{f.ROTULO[q]}:** {'; '.join(blocos[q])}")
    if blocos.get(""):
        L.append(f"- **Sem uso nesta conta** (excedente ou sem enquadramento): {'; '.join(blocos[''])}")
    return "\n".join(L)


def _fixas(a: Dict) -> str:
    s = f.seed()["fixas"]
    falta, curso = a["cenarios"]["hoje"]["falta_fixas"], set(a["cenarios"]["em_curso"]["falta_fixas"])
    if not falta:
        return f"Todas as {len(s)} UCs obrigatórias (fixas do BCT e do BCC, com TCC) estão concluídas."
    L = [f"**{len(s) - len(falta)} de {len(s)} UCs obrigatórias concluídas.** Faltam:", ""]
    L += [f"- {s[i]['nome']} ({s[i]['ch']}h, termo {s[i]['termo']})" + ("" if i in curso else ": em curso") for i in falta]
    return "\n".join(L)


def _extensao(hist: Dict, a: Dict) -> str:
    tem, quer = int(a["cenarios"]["hoje"]["extensao"]), f.EXTENSAO_H
    sit = "exigência cumprida" if tem >= quer else f"faltam {quer - tem}h"
    ucs = sorted((u for u in a["ucs"].values() if u["estado"] == 2 and int(u.get("chext") or 0)),
                 key=lambda u: -int(u["chext"]))
    L = [f"**Extensão: {tem}h de {quer}h (10% do curso): {sit}.**", "", "De onde vêm:"]
    L += [f"- {f._exibir(u['nome'])}: {int(u['chext'])}h" for u in ucs]
    soma = sum(int(u["chext"]) for u in ucs)
    if soma != tem:
        L.append(f"\nA soma das UCs que li dá {soma}h; o total de {tem}h é o que o próprio histórico informa.")
    L.append("\n*Regra: PPC do BCC 2025, com base na Res. CNE/CES 7/2018 e na Res. CONSU 139/2017 (alterada pela "
             "192/2021).*")
    return "\n".join(L)


def _ac(hist: Dict, a: Dict) -> str:
    tem, quer = a["ac"], f.AC_H
    sit = "exigência cumprida" if tem >= quer else f"faltam {quer - tem}h"
    L = [f"**Atividades Complementares do BCC: {tem}h de {quer}h: {sit}.**"]
    outras = [x for x in hist.get("atividades") or [] if "BCT" in x["nome"].upper()]
    if outras:
        L.append(f"\nAs do BCT ({sum(int(x.get('ch') or 0) for x in outras)}h) são de outra exigência e não somam aqui.")
    return "\n".join(L)


def _reprovacoes(hist: Dict) -> str:
    ruins = [d for d in _linhas(hist) if re.match(r"REPROV|N[ÃA]O CUMPR", (d.get("situacao") or "").upper())]
    if not ruins:
        aviso = " Houve linhas que não consegui ler; confira no documento." if hist.get("linhas_nao_lidas") else ""
        return f"**Nenhuma reprovação** nas {len(_linhas(hist))} UCs do histórico.{aviso}"
    boas = {str(d["codigo"]) for d in _linhas(hist) if f._concluida(d.get("situacao"))}
    L = [f"**{len(ruins)} reprovação(ões):**", ""]
    L += [f"- {_linha_uc(d)}" + (" (aprovada depois)" if str(d["codigo"]) in boas else " (ainda não recuperada)")
          for d in ruins]
    return "\n".join(L)


def _notas(hist: Dict) -> str:
    por: Dict[str, List[Dict]] = {}
    for d in _linhas(hist):
        por.setdefault(d.get("ano_sem") or "sem semestre", []).append(d)
    L = [f"**Notas por semestre** (CR geral {hist.get('cr_geral')}):", ""]
    for s in sorted(por):
        L.append(f"- **{s}:** " + "; ".join(
            f"{f._exibir(d['nome'])} {_num(d['nota'])}" if d.get("nota") is not None
            else f"{f._exibir(d['nome'])} ({(d.get('situacao') or '').lower()})" for d in por[s]))
    return "\n".join(L)


def _tcc(hist: Dict) -> str:
    L = [_linha_uc(d) for d in _linhas(hist) if chave(d["nome"]) in (chave("TCC I"), chave("TCC II"))]
    falta = [n for n in ("TCC I", "TCC II") if chave(n) not in {chave(d["nome"]) for d in _linhas(hist)}]
    return "\n".join(["**Trabalho de Conclusão de Curso:**", ""] + [f"- {x}" for x in L]
                     + [f"- {n}: não consta no histórico" for n in falta])


def _cursando(hist: Dict) -> str:
    d = [x for x in _linhas(hist) if str(x["codigo"]) in _em_curso(hist)]
    if not d:
        return "O histórico não mostra nenhuma UC em curso."
    return "**Em curso:**\n\n" + "\n".join(f"- {f._exibir(x['nome'])} ({x['ch']}h, {x.get('ano_sem')})" for x in d)


def _uc(hist: Dict, pergunta: str) -> str:
    cods = _citadas(hist, pergunta)
    if not cods:
        return f"**{_fora_do_historico(hist, pergunta)}** não consta no histórico."
    return "\n".join(f"- {_linha_uc(d)}" for c in cods[:6] for d in _linhas(hist) if str(d["codigo"]) == c) \
        or "Essa UC não tem nota no histórico."


def _se_reprovar(hist: Dict, pergunta: str) -> str:
    alvo = _alvo_reprovacao(hist, pergunta)
    nomes = f._lista([f._exibir(_em_curso(hist)[c]) for c in alvo])
    sem = {**hist, "disciplinas": [d for d in _linhas(hist)
                                   if not (str(d["codigo"]) in alvo and str(d["codigo"]) in _em_curso(hist))]}
    dec = hist.get("formatura_decisoes")
    a, antes = f.auditar(sem, dec), f.auditar(hist, dec)
    L = [f"**Supondo reprovação em {nomes}.**", ""]
    if a["nivel"] == antes["nivel"] and a["nivel"] != "nao_apto":
        L.append("Isso não muda a situação para formatura: essas horas não são necessárias para fechar o curso.")
    else:
        sems = _semestres(hist)
        prox = f" A próxima chance é a partir de {_rot(_idx(sems[-1]) + 1)}, se houver oferta." if sems else ""
        L.append(f"A formatura ao fim deste semestre fica inviável: seria preciso cursar de novo o que falta abaixo.{prox}")
    return "\n".join(L) + "\n\n" + f.formatar(a)


def responder(hist: Dict, pergunta: str, tipo: str) -> str:
    if tipo == "reprovacoes":
        return _reprovacoes(hist)
    if tipo == "enade":
        return ("**ENADE: a situação precisa ser conferida fora daqui.** Eu não extraio do PDF a seção do ENADE; veja "
                "nela a condição e a situação de regularidade. Se estiver em branco, confirme com a Secretaria Acadêmica.")
    if tipo == "libras":
        tem = [d for d in _linhas(hist) if "libras" in chave(d["nome"])]
        return ("LIBRAS é **optativa** no BCC (40h, PPC 2025): não é exigida para se formar. "
                + (f"No histórico: {_linha_uc(tem[0])}." if tem else "Não consta no histórico."))
    if tipo == "estagio":
        return ("O estágio **não é obrigatório** no BCC, então não impede a formatura. Estágio não obrigatório pode "
                "contar como Atividade Complementar. Para estagiar, é preciso ter aprovação em Lógica de Programação e em "
                "Algoritmos e Estruturas de Dados I (PPC do BCC 2025, seção 10).")
    if tipo == "prazo":
        return _prazo(hist)
    if tipo == "tcc":
        return _tcc(hist)
    if tipo == "cursando":
        return _cursando(hist)
    if tipo == "notas":
        return _notas(hist)
    if tipo == "uc":
        return _uc(hist, pergunta)
    if tipo == "se_reprovar":
        return _se_reprovar(hist, pergunta)
    a = f.auditar(hist, hist.get("formatura_decisoes"))
    if tipo == "extensao":
        return _extensao(hist, a)
    if tipo == "ac":
        return _ac(hist, a)
    if tipo == "fixas":
        return _fixas(a)
    if tipo == "eletivas":
        return _eletivas(a)
    return (f"CR geral **{hist.get('cr_geral')}**. {_reprovacoes(hist)}\n\n{_cursando(hist)}\n\n" + f.formatar(a))
