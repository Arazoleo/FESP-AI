"""
Auditoria de formatura do BCC a partir do Histórico Acadêmico.

Três cenários, do certo para o hipotético:

  hoje       só o que está concluído e tem enquadramento oficial;
  em_curso   supõe aprovação nas UCs em curso;
  inferido   supõe também que a coordenação aceite enquadrar UCs fora das
             listas do PPC (a regra `pode_contar` de formatura_bcc.lp).

O veredito é o primeiro cenário que fecha todas as exigências. Uma UC inferida
nunca é dada como certa: aparece como condição, com a evidência que a sustenta.
As decisões da coordenação ditas na conversa ("não aceito X", "defiro Y") viram
fatos e a alocação é refeita.

Texto 100% determinístico: nenhum número desta resposta passa por LLM.
"""

from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import clingo

from .estado import _q
from .motor import Motor
from .nomes_uc import chave

AQUI = Path(__file__).resolve().parent
TOTAL_H = 3204
AC_H = 144
EXTENSAO_H = 321          # 10% da carga total
INTER_H = 216
EXT_H = 36
LIMIAR_AFINIDADE = 50     # percentil: ao menos a mediana das UCs oficiais do grupo
PESO = {"ppc": 98, "prereq": 95, "bmc": 85, "dae": 90, "ace": 60}

ROTULO = {
    "g1": "Grupo 1 (Limitadas da Computação)",
    "g2": "Grupo 2 (Matemática e Computação)",
    "g3": "Grupo 3 (Humanas, Econômicas e Sociais)",
    "ext": "Eletiva Extensionista (Grupo 4)",
    "inter": "Interdisciplinares Extensionistas",
}
# citadas no PPC para a Eletiva Extensionista; as demais passam pela comissão (p. 32)
_EXT_PPC = {chave(n) for n in ("Internet das Coisas", "Desenvolvimento de Games", "Sistemas Embarcados")}
CURTO = {"g1": "Grupo 1", "g2": "Grupo 2", "g3": "Grupo 3",
         "ext": "Eletiva Extensionista", "inter": "Interdisciplinares Extensionistas"}
EM = {"g1": "no Grupo 1", "g2": "no Grupo 2", "g3": "no Grupo 3",
      "ext": "na Eletiva Extensionista", "inter": "nas Interdisciplinares Extensionistas"}
_CONCLUIDA = ("APROVADO", "CUMPRIDO", "APROVEITAMENTO", "DISPENSA", "CREDITADO")


@lru_cache(maxsize=1)
def seed() -> Dict:
    return json.loads((AQUI / "bcc_seed.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _motor() -> Motor:
    return Motor(arquivos=[AQUI / "formatura_bcc.lp"], vigencia=False)


@lru_cache(maxsize=1)
def _indices() -> Dict:
    s = seed()

    def indexar(ucs):
        cod, nom = {}, {}
        for i, u in enumerate(ucs):
            nom[chave(u["nome"])] = i
            for c in u["codigos"] + u["equivalentes"]:
                cod.setdefault(c, i)
        return cod, nom

    prereq: Dict[str, List[Tuple[str, str]]] = {}   # código -> [(UC oficial, grupo)]
    for g in ("1", "2", "3"):
        for u in s["grupos"][g]["ucs"]:
            for c in u["codigos"]:
                for p in s["catalogo"].get(c, {}).get("prereqs", []):
                    # o Grupo 1 é fechado, mas suas UCs também servem ao Grupo 2
                    prereq.setdefault(p, []).append((u["nome"], "g2" if g == "1" else f"g{g}"))
    return {"fixas": indexar(s["fixas"]), "inter": indexar(s["inter_ext"]),
            "grupos": {f"g{g}": indexar(s["grupos"][g]["ucs"]) for g in s["grupos"]},
            "cat_nome": {chave(u["nome"]): c for c, u in s["catalogo"].items()},
            "prereq": prereq, "bmc": {chave(n) for n in s["fixas_bmc"]}}


def _bate(indice: Tuple[Dict, Dict], codigo: str, nome: str) -> Optional[int]:
    cod, nom = indice
    if codigo in cod:
        return cod[codigo]
    k = chave(nome)
    if k in nom:
        return nom[k]
    # "Tópicos em Tecnologia da Computação IV (Desafios...)": o subtítulo varia
    return nom.get(chave(re.split(r"\s*[(:–]|\s-\s", nome)[0]))


def _concluida(sit: Optional[str]) -> bool:
    sit = (sit or "").upper()
    return not sit.startswith(("NÃO", "NAO", "REPROV")) and any(p in sit for p in _CONCLUIDA)


def _grupos_do_historico(hist: Dict) -> Dict[str, str]:
    """Código de grupo do histórico → g1/g2/g3, pela legenda do próprio documento."""
    saida = {"185": "g1", "186": "g2"}
    for cod, desc in (hist.get("grupos_desc") or {}).items():
        m = re.search(r"BCC\s*-\s*GRUPO\s+(I{1,3}|[123])\s*$", desc.upper())
        if m:
            saida[cod] = "g" + (m.group(1) if m.group(1).isdigit() else str(len(m.group(1))))
    return saida


def _eh_ace(nome: str) -> bool:
    n = nome.upper()
    return n.startswith("ATIVIDADES COMPLEMENTARES") and "EXTENSIONISTA" in n


def _ucs(hist: Dict) -> List[Dict]:
    """Uma entrada por UC, com o melhor resultado (concluída > em curso)."""
    melhor: Dict[str, Dict] = {}
    atividades = [a for a in hist.get("atividades") or [] if _eh_ace(a["nome"])]
    for d in list(hist.get("disciplinas") or []) + atividades:
        sit = (d.get("situacao") or "").upper()
        estado = 2 if _concluida(sit) else 1 if "CURSO" in sit else 0
        k = str(d["codigo"])
        if estado and (k not in melhor or estado > melhor[k]["estado"]):
            melhor[k] = {**d, "codigo": k, "estado": estado, "ace": _eh_ace(d["nome"])}
    return list(melhor.values())


def _cod_catalogo(u: Dict) -> Optional[str]:
    if u["codigo"] in seed()["catalogo"]:
        return u["codigo"]
    return _indices()["cat_nome"].get(chave(u["nome"]))


def _fatos_base(hist: Dict, ucs: List[Dict], decisoes: Dict) -> List[str]:
    s, idx = seed(), _indices()
    grupos_hist = _grupos_do_historico(hist)
    f = [f"fixa({i})" for i in range(len(s["fixas"]))] + [f"limiar({LIMIAR_AFINIDADE})"]
    for u in ucs:
        c, nome = _q(u["codigo"]), u["nome"]
        f += [f"ch({c},{int(u.get('ch') or 0)})", f"ext({c},{int(u.get('chext') or 0)})"]
        if u["ace"]:
            f.append(f"ace({c})")
            continue
        f.append(f"uc({c})")
        i = _bate(idx["fixas"], u["codigo"], nome)
        if i is not None:
            f.append(f"corresponde({c},{i})")
            continue
        for g, ind in idx["grupos"].items():
            if _bate(ind, u["codigo"], nome) is not None:
                f.append(f"lista({c},{g})")
        if str(u.get("grupo")) in grupos_hist:
            f.append(f"registro({c},{grupos_hist[str(u['grupo'])]})")
        if _bate(idx["inter"], u["codigo"], nome) is not None:
            f.append(f"lista_inter({c})")
        cod, afin = _cod_catalogo(u), s["afinidade"].get(chave(nome))
        if cod or afin:
            f.append(f"no_catalogo({c})")
        if str(u.get("grupo")) == "182" or (cod and s["catalogo"][cod]["interdisciplinar"]):
            f.append(f"interdisciplinar({c})")
            if u.get("antes_2023"):
                f.append(f"antes_2023({c})")
        f += [f"prereq_de({c},{_q(alvo)},{g})" for alvo, g in idx["prereq"].get(cod, [])]
        if chave(nome) in idx["bmc"]:
            f.append(f"fixa_bmc({c})")
        # só com ementa: a afinidade pelo nome solto é ruído
        if afin and afin["base"] == "ementa":
            f += [f"afinidade({c},g{g},{p})" for g, p in afin["pct"].items()]
    f += [f"negada({_q(c)},{r})" for c, r in decisoes.get("negadas", [])]
    f += [f"deferida({_q(c)},{r})" for c, r in decisoes.get("deferidas", [])]
    return f


def _peso(nome: str, req: str, vias: List[str]) -> int:
    pesos = [PESO[v] for v in vias if v in PESO]
    if "ementa" in vias:
        pesos.append(round(0.7 * seed()["afinidade"][chave(nome)]["pct"][req[1]]))
    return max(pesos)


def _alocar(opcoes: List[Tuple], exigido: Dict[str, int], ordem: Dict[str, int]) -> List[Tuple]:
    """[(código, componente, horas, oficial|inferido)] da alocação ótima."""
    ctl = clingo.Control(["--opt-mode=opt", "--warn=none"])
    ctl.load(str(AQUI / "alocacao.lp"))
    prog = [f"exigido({r},{h})." for r, h in exigido.items()]
    prog += [f"ordem({_q(c)},{n})." for c, n in ordem.items()]
    prog += [f"opcao({_q(c)},{r},{h},{m},{w})." for c, r, h, m, w in opcoes]
    ctl.add("base", [], "\n".join(prog))
    ctl.ground([("base", [])])
    melhor: List[Tuple] = []
    with ctl.solve(yield_=True) as modelos:
        for m in modelos:
            melhor = [(a.arguments[0].string, a.arguments[1].name, a.arguments[2].number,
                       a.arguments[3].name) for a in m.symbols(shown=True)]
    return sorted(melhor, key=lambda t: ordem[t[0]])


def _horas_para(u: Dict, req: str) -> int:
    # nas interdisciplinares o PPC conta horas de extensão (216 h/extensão)
    # e, para as cursadas antes de 2023, a carga da UC (ainda não havia hora de extensão)
    if req == "inter" and not u.get("antes_2023"):
        return int(u.get("chext") or 0)
    return int(u.get("ch") or 0)


def _horas_ac(hist: Dict) -> int:
    """AC do BCC. As do BCT (312h) aparecem no mesmo histórico e não contam aqui."""
    ac = sum(int(a.get("ch") or 0) for a in hist.get("atividades") or []
             if _concluida(a.get("situacao")) and not _eh_ace(a["nome"])
             and (str(a.get("grupo")) == "115" or "BCC" in a["nome"].upper()))
    return ac or int((hist.get("horas") or {}).get("ac") or 0)


def _ano_inicial(hist: Dict) -> Optional[int]:
    """Quem veio do BCT tem no histórico o ano da progressão; vale o primeiro semestre cursado."""
    anos = [int(str(d["ano_sem"])[:4]) for d in hist.get("disciplinas") or []
            if re.match(r"^\d{4}/", str(d.get("ano_sem") or ""))]
    anos += [hist["ano_ingresso"]] if hist.get("ano_ingresso") else []
    return min(anos) if anos else None


def auditar(hist: Dict, decisoes: Optional[Dict] = None) -> Dict:
    decisoes = decisoes or {}
    s, ucs = seed(), _ucs(hist)
    if (_ano_inicial(hist) or ANO_PPC) < ANO_PPC:
        for u in ucs:
            u["antes_2023"] = str(u.get("ano_sem") or "9999")[:4] < str(ANO_PPC)
    por_cod = {u["codigo"]: u for u in ucs}
    base = _fatos_base(hist, ucs, decisoes)
    opcoes = _motor().avaliar(base)

    oficiais = [(a.arguments[0].string, a.arguments[1].name) for a in opcoes.todos("oficial")
                if a.arguments[0].string in por_cod]
    vias: Dict[Tuple[str, str], List[str]] = {}
    for a in opcoes.todos("pode_contar"):
        vias.setdefault((a.arguments[0].string, a.arguments[1].name), []).append(a.arguments[2].name)

    exigido = {f"g{g}": s["grupos"][g]["minimo_h"] for g in ("1", "2", "3")}
    exigido.update(ext=EXT_H, inter=INTER_H)
    ac = _horas_ac(hist)
    extensao = (hist.get("horas") or {}).get("extensao")
    if extensao is None:
        extensao = sum(int(u.get("chext") or 0) for u in ucs if u["estado"] == 2)

    ordem = {u["codigo"]: i + (1000 if u["estado"] == 1 else 0) for i, u in enumerate(ucs)}
    cenarios = {}
    for nome, estado_min, com_inferidas in (("hoje", 2, False), ("em_curso", 1, False),
                                            ("inferido", 1, True)):
        validas = [c for c, u in por_cod.items() if u["estado"] >= estado_min]
        ops = [(c, q, _horas_para(por_cod[c], q), "oficial", 100)
               for c, q in oficiais if c in validas]
        if com_inferidas:
            ops += [(c, q, _horas_para(por_cod[c], q), "inferido", _peso(por_cod[c]["nome"], q, v))
                    for (c, q), v in vias.items() if c in validas]
        aloc = _alocar([o for o in ops if o[2] > 0], exigido, ordem)
        ext_total = int(extensao)
        if nome != "hoje":
            ext_total += sum(int(u.get("chext") or 0) for u in ucs if u["estado"] == 1)
        v = _motor().avaliar(
            base + [f"valida({_q(c)})" for c in validas]
            + [f"exigido({q},{h})" for q, h in exigido.items()]
            + [f"minimo(ac,{AC_H})", f"minimo(extensao,{EXTENSAO_H})",
               f"horas(ac,{ac})", f"horas(extensao,{ext_total})"]
            + [f"alocada({_q(c)},{q},{h})" for c, q, h, _ in aloc])
        cenarios[nome] = {
            "apto": v.tem("apto"), "alocacao": aloc, "extensao": ext_total, "resultado": v,
            "falta_h": {a.arguments[0].name: a.arguments[1].number for a in v.todos("falta_h")},
            "falta_fixas": sorted(a.arguments[0].number for a in v.todos("falta_fixa")),
        }

    hoje, curso, inf = (cenarios[k] for k in ("hoje", "em_curso", "inferido"))
    nivel = ("apto" if hoje["apto"] else "apto_se_concluir" if curso["apto"]
             else "apto_se_deferir" if inf["apto"] else "nao_apto")
    final = {"apto": hoje, "apto_se_concluir": curso}.get(nivel, inf)
    leitura_ok = hist.get("horas_conferem") is True and not hist.get("linhas_nao_lidas")
    if nivel == "apto" and not leitura_ok:
        nivel = "inconclusivo"     # nunca afirmar "apto" sobre uma leitura que não fecha
    fixas_em_curso = [u["codigo"] for u in ucs if u["estado"] == 1
                      and _bate(_indices()["fixas"], u["codigo"], u["nome"]) in hoje["falta_fixas"]]
    usadas_em_curso = [c for c, *_ in final["alocacao"] if por_cod[c]["estado"] == 1]
    faltam = (sum(s["fixas"][i]["ch"] for i in hoje["falta_fixas"])
              + sum(h for q, h in hoje["falta_h"].items() if q != "extensao"))
    return {
        "nivel": nivel, "cenarios": cenarios, "ucs": por_cod, "exigido": exigido,
        "ac": ac, "vias": vias, "oficiais": set(oficiais), "opcoes": opcoes,
        "cumprido_h": TOTAL_H - faltam,
        "concluir": [] if hoje["apto"] else list(dict.fromkeys(fixas_em_curso + usadas_em_curso)),
        "deferir": [(c, q) for c, q, _, m in final["alocacao"] if m == "inferido"],
        "final": final, "decisoes": decisoes,
        "nao_lidas": hist.get("linhas_nao_lidas") or [],
        "horas_conferem": hist.get("horas_conferem"),
        "ano_ingresso": _ano_inicial(hist),
    }


# --------------------------------------------------------------------- texto

_MINUSCULAS = {"de", "da", "do", "das", "dos", "a", "as", "o", "os", "à", "às", "ao", "aos", "e", "em",
               "no", "na", "para", "por"}
_SIGLAS = {"i", "ii", "iii", "iv", "v", "pepict", "pepictii", "bcc", "bct", "ux"}


def _exibir(nome: str) -> str:
    """O histórico vem em caixa alta: "INFERÊNCIA E ANÁLISE" → "Inferência e Análise"."""
    saida = []
    for i, p in enumerate(nome.split()):
        nu = p.strip("():,").lower()
        if nu in _SIGLAS:
            saida.append(p.upper())
        elif i and nu in _MINUSCULAS:
            saida.append(p.lower())
        else:
            saida.append("-".join(x[:1].upper() + x[1:].lower() for x in p.split("-")))
    return " ".join(saida)


def _n(a: Dict, c: str) -> str:
    return _exibir(a["ucs"][c]["nome"])


def _evidencia(a: Dict, c: str, req: str) -> str:
    nome, vias, partes = a["ucs"][c]["nome"], a["vias"].get((c, req), []), []
    if "prereq" in vias:
        cod = _cod_catalogo(a["ucs"][c])
        alvos = sorted({d for d, g in _indices()["prereq"].get(cod, []) if g == req})
        partes.append(f"é pré-requisito oficial de {_lista(alvos[:3])}, da lista do PPC")
    if "bmc" in vias:
        partes.append("é fixa da Matemática Computacional")
    if "ementa" in vias:
        af = seed()["afinidade"][chave(nome)]
        viz = _lista(af["vizinhos"][req[1]][:2])
        partes.append(f"a ementa é próxima das UCs oficiais do grupo (percentil "
                      f"{af['pct'][req[1]]} entre elas; lembra {viz})")
    if "ppc" in vias:
        partes.append("é interdisciplinar e foi cursada antes de 2023 por quem já estava no BCT; o PPC "
                      "(seção 7.4) diz que pode ser considerada extensionista")
    elif "dae" in vias:
        partes.append("é interdisciplinar e 100% extensionista; não está entre as citadas no PPC (PEPICT I e "
                      "II, Práticas em Projetos Extensionistas I e II), mas o PPC diz que essa lista não é fechada")
    if "ace" in vias:
        partes.append("são horas de extensão lançadas como UC, mas o PPC pede UC interdisciplinar")
    return "; ".join(partes)


def _lista(itens: List[str]) -> str:
    return itens[0] if len(itens) == 1 else ", ".join(itens[:-1]) + " e " + itens[-1]


def _fixas_txt(idxs: List[int]) -> str:
    return _lista([seed()["fixas"][i]["nome"] for i in idxs])


def _linha_componente(a: Dict, req: str) -> str:
    """Situação de um componente nos três cenários."""
    ex = a["exigido"][req]
    h = {cen: sum(x[2] for x in a["cenarios"][cen]["alocacao"] if x[1] == req)
         for cen in ("hoje", "em_curso", "inferido")}
    hoje = min(ex, h["hoje"])
    marca, sit = "✗", f"faltam {ex - hoje}h"
    if h["hoje"] >= ex:
        marca, sit = "✓", "completo"
    elif h["em_curso"] >= ex:
        marca, sit = "…", sit + "; fecha com as UCs em curso"
    elif h["inferido"] >= ex:
        marca, sit = "?", sit + "; depende de a coordenação aceitar"
    elif h["inferido"] > hoje:
        sit += f" ({ex - h['inferido']}h mesmo contando em curso e enquadramentos)"
    return f"| {marca} {ROTULO[req]} | {hoje}h | {ex}h | {sit} |"


ANO_PPC = 2023
_CABECA = {
    "inconclusivo": "**Não dá para confirmar a formatura: não consegui conferir toda a leitura do histórico.** "
                    "Pelo que li, as exigências estariam cumpridas.",
    "apto": "**Apto(a) a colar grau**, pelo que o histórico permite conferir.",
    "apto_se_concluir": "**Ainda não dá para colar grau hoje. Falta só concluir o que já está em curso.**",
    "apto_se_deferir": "**Ainda não dá para colar grau hoje. Pode fechar sem cursar nenhuma UC nova, "
                       "se as condições abaixo se cumprirem.**",
    "nao_apto": "**Ainda não pode colar grau: falta mais do que as UCs em curso e os "
                "enquadramentos possíveis cobrem.**",
}


def _faltas_txt(cen: Dict) -> List[str]:
    itens = []
    if cen["falta_fixas"]:
        itens.append(f"UCs fixas: {_fixas_txt(cen['falta_fixas'])}")
    outros = {"ac": "Atividades Complementares do BCC", "extensao": "extensão (mínimo do curso)"}
    itens += [f"{h}h de {outros[q]}" if q in outros else f"{h}h {EM[q]}" for q, h in sorted(cen["falta_h"].items())]
    return itens


def _linha_horas(rotulo: str, feito: int, exigido: int) -> str:
    ok = feito >= exigido
    sit = "completo" if ok else f"faltam {exigido - feito}h"
    return f"| {'✓' if ok else '✗'} {rotulo} | {feito}h | {exigido}h | {sit} |"


def _aviso_ingresso(a: Dict) -> str:
    """PPC 2025, seção 7.4: quem entrou no BCT antes de 2023 segue esta mesma matriz, e as
    interdisciplinares cursadas antes de 2023 podem valer como extensionistas."""
    ano = a["ano_ingresso"]
    if ano and ano >= ANO_PPC:
        return ""
    if not ano:
        return ("⚠ **Não encontrei o ano de ingresso no histórico.** Para quem entrou no BCT antes de 2023, as "
                "interdisciplinares cursadas antes de 2023 podem valer como extensionistas (PPC, seção 7.4).")
    return (f"**Entrada em {ano}:** pelo PPC (seção 7.4), segue esta mesma matriz de {ANO_PPC}, e as eletivas "
            "interdisciplinares cursadas antes de 2023 podem ser consideradas extensionistas. O PPC não traz dispensa "
            f"das {EXTENSAO_H}h de extensão para esse caso; confirme com a coordenação se faltarem.")


def _aviso_composicao(a: Dict) -> str:
    """O PPC (p. 31) não pede só 216h: pede duas interdisciplinares de 36h e duas de 72h."""
    usadas = [a["ucs"][c] for c, q, *_ in a["final"]["alocacao"] if q == "inter"]
    soma = sum(_horas_para(u, "inter") for u in usadas)
    grandes = sum(int(u.get("ch") or 0) >= 72 for u in usadas)
    if soma < INTER_H or (len(usadas) >= 4 and grandes >= 2):
        return ""
    quais = _lista([f"{_exibir(u['nome'])} ({int(u.get('ch') or 0)}h)" for u in usadas])
    return (f"⚠ **Composição das interdisciplinares:** o PPC pede duas UCs de 36h e **duas de 72h**. As que contei "
            f"somam {soma}h, mas com {grandes} de 72h: {quais}. A coordenação precisa aceitar também essa "
            "combinação; sem isso, falta uma interdisciplinar de 72h." if grandes == 1 else
            f"⚠ **Composição das interdisciplinares:** o PPC pede duas UCs de 36h e **duas de 72h**. As que contei "
            f"somam {soma}h em outra combinação: {quais}. A coordenação precisa aceitar também essa combinação.")


def _aviso_ext(a: Dict) -> str:
    fora = [_n(a, c) for c, q, *_ in a["final"]["alocacao"]
            if q == "ext" and chave(a["ucs"][c]["nome"]) not in _EXT_PPC]
    if not fora:
        return ""
    return (f"**Eletiva Extensionista:** {_lista(fora)} tem as 15h de extensão exigidas, mas não é uma das citadas no "
            "PPC, que pede apreciação da comissão do curso nesse caso.")


def formatar(a: Dict) -> str:
    s, hoje, curso = seed(), a["cenarios"]["hoje"], a["cenarios"]["em_curso"]
    pct = int(100 * a["cumprido_h"] / TOTAL_H)
    L = ["### Auditoria de formatura: BCC (PPC 2025, matriz 2023)", "", _CABECA[a["nivel"]], ""]
    if _aviso_ingresso(a):
        L += [_aviso_ingresso(a), ""]
    if a["horas_conferem"] is not True:
        L += ["⚠ " + ("A soma das UCs que li não bate com o RESUMO do histórico."
                      if a["horas_conferem"] is False else
                      "Não encontrei o RESUMO do histórico para conferir a soma das horas.")
              + " Confira antes de decidir.", ""]
    L += [
         f"Exigências já cumpridas: **{a['cumprido_h']}h de {TOTAL_H}h ({pct}%)**.", ""]
    if a["nivel"] == "nao_apto":
        L += ["**Falta cursar ou cumprir:**"] + [f"- {i}" for i in _faltas_txt(a["final"])] + [""]
    n = 1
    if a["concluir"]:
        L += [f"**{n}. Concluir com aprovação (em curso):** "
              + _lista([_n(a, c) for c in a["concluir"]]), ""]
        n += 1
    if a["deferir"]:
        L.append(f"**{n}. A coordenação aceitar estes enquadramentos** (inferidos, fora das listas do PPC):")
        for c, q in a["deferir"]:
            L.append(f"- **{_n(a, c)}** ({_horas_para(a['ucs'][c], q)}h) {EM[q]}: {_evidencia(a, c, q)}.")
        sem = [f"{h}h {EM[q]}" for q, h in sorted(curso["falta_h"].items()) if q in CURTO]
        if sem and a["nivel"] == "apto_se_deferir":
            L.append(f"\nSem nenhum desses aceites, faltaria cursar {_lista(sem)}.")
        L.append("")

    for aviso in (_aviso_composicao(a), _aviso_ext(a)):
        if aviso:
            L += [aviso, ""]
    L += ["| Componente | Cumprido | Exigido | Situação |", "|---|---|---|---|"]
    tot = sum(f["ch"] for f in s["fixas"])
    feitas = tot - sum(s["fixas"][i]["ch"] for i in hoje["falta_fixas"])
    marca, sit = "✓", "completo"
    if hoje["falta_fixas"]:
        marca = "✗" if curso["falta_fixas"] else "…"
        sit = "falta " + _fixas_txt(hoje["falta_fixas"])
        if not curso["falta_fixas"]:
            sit += " (em curso)"
    L.append(f"| {marca} UCs fixas do BCT e do BCC, com TCC | {feitas}h | {tot}h | {sit} |")
    L += [_linha_componente(a, q) for q in ("inter", "g1", "g2", "g3", "ext")]
    L.append(_linha_horas("Atividades Complementares do BCC", a["ac"], AC_H))
    L.append(_linha_horas("Extensão no curso (10%; não soma às demais)", hoje["extensao"], EXTENSAO_H))
    L += ["", "**A confirmar fora do histórico:** situação no ENADE."]

    if a["nao_lidas"]:
        L.append(f"\n⚠ Não consegui ler {len(a['nao_lidas'])} linha(s) do histórico, que ficaram de "
                 f"fora da conta: {'; '.join(a['nao_lidas'][:5])}.")
    d = a["decisoes"]
    ditas = [f"{_n(a, c)} {verbo} {EM[q]}"
             for k, verbo in (("deferidas", "aceita"), ("negadas", "recusada"))
             for c, q in d.get(k, []) if c in a["ucs"]]
    if ditas:
        L.append(f"\n*Considerando o que foi confirmado nesta conversa: {'; '.join(ditas)}.*")
    L.append("\n*Regras: PPC do BCC 2025, Trajetória Acadêmica do curso e Res. CONSU 246/2023 "
             "(Arts. 104 e 160). A decisão final é da coordenação.*")
    return "\n".join(L)


def quadro(a: Dict) -> Dict:
    """Componentes no formato do relatório em PDF (progresso._quadro_integralizacao)."""
    s, hoje = seed(), a["cenarios"]["hoje"]
    tot = sum(f["ch"] for f in s["fixas"])
    feitas = tot - sum(s["fixas"][i]["ch"] for i in hoje["falta_fixas"])
    avisos = [_aviso_ingresso(a).replace("⚠ ", "").replace("**", "")] if _aviso_ingresso(a) else []
    if a["horas_conferem"] is not True or a["nao_lidas"]:
        avisos.append("a leitura do histórico não pôde ser conferida por completo")
    linhas = [("UCs fixas do BCT e do BCC, com TCC", feitas, tot, "; ".join(avisos))]
    for q in ("inter", "g1", "g2", "g3", "ext"):
        curso = [_n(a, c) for c in a["concluir"]
                 if any(x[0] == c and x[1] == q for x in a["final"]["alocacao"])]
        defer = [_n(a, c) for c, r in a["deferir"] if r == q]
        obs = "; ".join(([f"em curso: {_lista(curso)}"] if curso else [])
                        + ([f"a depender de aceite da coordenação: {_lista(defer)}"] if defer else []))
        linhas.append((ROTULO[q], a["exigido"][q] - hoje["falta_h"].get(q, 0), a["exigido"][q], obs))
    linhas.append(("Atividades Complementares do BCC", min(a["ac"], AC_H), AC_H, ""))
    comps = [{"nome": n, "cumprido": c, "exigido": e, "unidade": "h", "ok": c >= e, "obs": o}
             for n, c, e, o in linhas]
    return {"fonte": "PPC do BCC 2025", "total_h": TOTAL_H, "componentes": comps,
            "pendentes": [{"nome": s["fixas"][i]["nome"], "termo": s["fixas"][i]["termo"]}
                          for i in hoje["falta_fixas"]]}


def explicar_uc(a: Dict, c: str) -> str:
    """Onde uma UC do histórico conta e por quê."""
    s, u = seed(), a["ucs"][c]
    i = _bate(_indices()["fixas"], c, u["nome"])
    if i is not None:
        f = s["fixas"][i]
        return (f"**{_n(a, c)}** é UC fixa ({f['nucleo']}, termo {f['termo']} da matriz). Conta como "
                "obrigatória e, por isso, nunca como eletiva de grupo.")
    L = [f"**{_n(a, c)}** ({int(u.get('ch') or 0)}h, {int(u.get('chext') or 0)}h de extensão)"]
    ofic = sorted(q for cc, q in a["oficiais"] if cc == c)
    if ofic:
        L += ["", "Enquadramento oficial:"]
        for q in ofic:
            disp = a["opcoes"].dispositivos(f"oficial({_q(c)},{q})")
            L.append(f"- {ROTULO[q]} ({'; '.join(disp) or 'aceito nesta conversa'})")
    infs = sorted(q for cc, q in a["vias"] if cc == c)
    if infs:
        L += ["", "Enquadramento possível, se a coordenação aceitar:"]
        L += [f"- {ROTULO[q]}: {_evidencia(a, c, q)}." for q in infs]
    if not ofic and not infs:
        L += ["", "Não está nas listas dos grupos e não há evidência suficiente para sugerir um "
                  "enquadramento. A comissão do curso ainda pode validá-la nos Grupos 2 ou 3."]
    onde = next((q for cc, q, *_ in a["final"]["alocacao"] if cc == c), None)
    if onde:
        L += ["", f"Nesta auditoria ela conta **{EM[onde]}** (cada UC conta em um componente só)."]
    elif ofic or infs:
        L += ["", "Nesta auditoria ela não foi necessária para fechar nenhum componente."]
    return "\n".join(L)


def detalhar_componente(a: Dict, req: str) -> str:
    s = seed()
    L = [f"### {ROTULO[req]}: {a['exigido'][req]}h exigidas", ""]
    alocs = [x for x in a["final"]["alocacao"] if x[1] == req]
    L.append("O que está contando:" if alocs else "Nada do histórico conta aqui ainda.")
    for c, _, h, modo in alocs:
        extra = " (em curso)" if a["ucs"][c]["estado"] == 1 else ""
        if modo == "inferido":
            extra += f" (se a coordenação aceitar: {_evidencia(a, c, req)})"
        L.append(f"- {_n(a, c)}: {h}h{extra}")
    oficial = sum(x[2] for x in a["cenarios"]["em_curso"]["alocacao"] if x[1] == req)
    if a["final"]["falta_h"].get(req):
        L.append(f"\nAinda faltam **{a['final']['falta_h'][req]}h**.")
    elif oficial < a["exigido"][req]:
        L.append(f"\nSem os aceites, faltam **{a['exigido'][req] - oficial}h**.")
    usadas = {c for c, *_ in alocs}
    outras = [c for c, q in a["vias"] if q == req and c not in usadas]
    if outras:
        L += ["", "Outras UCs do histórico que poderiam entrar, se a coordenação aceitar:"]
        L += [f"- {_n(a, c)} ({_horas_para(a['ucs'][c], req)}h): {_evidencia(a, c, req)}." for c in outras]
    if req == "g1":
        L.append("\nO Grupo 1 é lista fechada: o PPC não prevê aceitar UC de fora dela.")
    feitas = {chave(u["nome"]) for u in a["ucs"].values()}
    if req == "inter":
        nomes = [u["nome"] for u in s["inter_ext"]]
    elif req == "ext":
        nomes = ["Internet das Coisas", "Desenvolvimento de Games", "Sistemas Embarcados"]
    else:
        nomes = [u["nome"] for u in s["grupos"][req[1]]["ucs"]]
    livres = [n for n in nomes if chave(n) not in feitas]
    if livres:
        resto = f" e mais {len(livres) - 14}" if len(livres) > 14 else ""
        L += ["", f"UCs oficiais ainda não cursadas: {', '.join(livres[:14])}{resto}."]
    if req == "g2":
        L.append("Eletivas excedentes do Grupo 1 também valem aqui.")
    return "\n".join(L)


def resumo_para_prompt(hist: Optional[Dict]) -> str:
    """Fatos da auditoria para o contexto dos agentes LLM (perguntas abertas)."""
    if not aplicavel(hist):
        return ""
    try:
        a = auditar(hist, hist.get("formatura_decisoes"))
    except Exception as e:
        print(f"[Formatura] resumo indisponível: {e}")
        return ""
    return ("[AUDITORIA DE FORMATURA DO BCC - calculada por regras sobre o histórico; não recalcule "
            "nem contradiga estes números]\n" + formatar(a))


# ------------------------------------------------------------------ conversa

_FORMAR = re.compile(
    r"\b(?:formar(?!\s+(?:um\s+|uma\s+)?(?:grupo|turma|equipe))|formado|formada|formatura|integraliz\w+|"
    r"cola(?:r|ndo)\s+(?:de\s+)?grau|me\s+form[oae]|se\s+forma(?!\s+uma?\b)|"
    r"(?:to|tou|estou|esta|ta)\s+(?:me\s+|se\s+)?formando|"
    r"conclu(?:ir|i|iu|sao)\s+(?:o\s+|do\s+|meu\s+)?curso|termin(?:ar?|o|ou)\s+o\s+curso)\b|"
    r"\b(?:cumpri\w*|complet\w+|fech(?:a|ou|ei))\b.*\b(?:extensao|eletivas?|horas|requisitos|exigencias)\b|"
    r"\b(?:posso|pode|podem|apt[oa]|falta\w*)\b.*\b(?:colacao\s+de\s+grau|diploma)\b")
_FALTA = re.compile(r"\b(?:quanto|o\s+que|oq|quais?|quantas?|quantos)\b.*\bfalta(?:m|ndo)?\b")
# "falta" só é assunto daqui com um objeto do curso, ou solta ("o que falta?")
_OBJETO = re.compile(
    r"\b(?:eletivas?|horas?|ucs?|disciplinas?|materias?|creditos?|curso|cumprir|cursar|fazer|extens\w+|"
    r"interdisciplinar\w*|complementar\w*|alun[oa]|dele|dela|requisitos?|tcc)\b|"
    r"\bfalta(?:m|ndo)?(?:\s+(?:pra|para|a)\s+(?:mim|ele|ela))?\s*[?.!]*$")
_QUADRO = re.compile(
    r"\bmeu\s+progresso\b|\bapt[oa]\b(?!\s+(?:a|para|pra)\s+(?:cursar|fazer|pegar|me\s+matricul|matricul))|"
    r"\bpendenci\w+\b|\bresolver\b.*\bcoordenacao\b|\beletivas?\b.*\bfalta|\bfalta\w*\b.*\beletivas?\b")
_GRUPO = re.compile(r"\b(?:grupo|eixo)\s*(1|2|3|4|iii|iv|ii|i)\b")
# citar um grupo só interessa aqui quando se fala do andamento de alguém
_ANDAMENTO = re.compile(
    r"\b(?:falta\w*|horas?|cont[ao]\w*|cumpr\w+|fech\w+|complet\w+|tenho|tem|fiz|fez|meu|minhas?|del[ea]|"
    r"alun[oa]|entra\w*|vale\w*|por\s*que)\b")
_PENDENTE = re.compile(r"\bainda\b|\baguard\w+|\bpendente\b|\besper(?:a|ando)\b|\bnao\s+sei\b|\bsem\s+resposta\b")
_VERBO = re.compile(
    # "aceite", "validação", "enquadramento"… como substantivo não são decisão
    r"(?<!\bo )(?<!\bdo )(?<!\bum )(?<!\bde )(?<!\bcom )"
    r"\b(?:(?P<neg>(?:indef[ei]r|recus|rejeit|desconsider)(?!imento|acao)\w*|neg(?:o|ar?|ue|ou|amos|aram|ad[oa]s?)\b)|"
    r"(?P<pos>(?:aceit|valid|consider|enquadr|def[ei]r)(?!acao|acoes|amento|amentos|imento|imentos|encia)\w+)|"
    r"(?P<uso>(?:cont(?:a|ar|e|em|o|am)|us(?:a|ar|e|em|o|am))\b))")
# negação ligada ao verbo: entre os dois só cabem auxiliares ("não vai aceitar", "não foi aceita")
_LIGA = (r"(?:vai|vao|vou|vamos|ira|irao|iria|pode|podem|posso|podemos|poderia\w*|foi|foram|e|esta|estao|sera|serao|"
         r"deve|devem|devo|deveria\w*|quero|quer|querem|queremos|que|eu|ele|ela|eles|a|o|coordenacao|comissao|"
         r"coordenador|coordenadora|acho|para|pra|ser|sido|mais|me|se)")
_NEGACAO = r"(?:nao|naum|n|nem|nunca|jamais|sem|tampouco)"     # "ñ" vira "n" no _fold
_NEG_LIGADA = re.compile(rf"\b{_NEGACAO}(?:\s+{_LIGA})*\s+$")
_NEG_SOLTA = re.compile(
    rf"\b(?:{_NEGACAO}|jeito\s+nenhum|hipotese\s+(?:alguma|nenhuma)|coisa\s+nenhuma|mentira|dificilmente|"
    r"raramente|duvid\w+)\b")
_EXCETO = re.compile(
    r"\b(?:menos|exceto|salvo|tirando|excecao|fora|no\s+lugar|em\s+vez|ao\s+inves)\b|\bnao\s+(?:so|apenas|somente)\b")
_DECISAO = re.compile(r"\b(?:aceit|defer|indefer|enquadr)\w*")
_PORQUE = re.compile(
    r"\bpor\s*que?\b|\b(?:explic|justific|enquadr)\w+|\b(?:conta|contam|contar|contou|entra|entrar|vale|valer)\b")
_REFAZ = re.compile(r"\b(?:zera|limpa|esquece|desfaz|ignora)\w*\s+(?:as\s+|minhas\s+)?decisoes\b")
_OUTRO_TEMA = re.compile(
    r"\b(?:dar|tomar|levar|ter|de|por|com|minhas|quantas)\s+faltas?\b|\bfaltar\b|\bvezes\b|\bfrequencia\b|"
    r"\bfalta\w*\b.*\b(?:semestre|aulas?|provas?)\s*[?.!]*$|\bferias\b|\bcust[ao]\w*|\bpreco\b|\bfestas?\b|"
    r"\bantecipad\w+|\bvagas?\b|^o\s+que\s+(?:e|significa)\s+(?:a\s+|uma?\s+)?(?:integraliz|cola|formatura)|"
    r"\bdocument\w+|\bcerimonia\b|\bquando\s+(?:e|sera|vai\s+ser)\b|\bofert\w+|\bbiblioteca\b|"
    r"\b(?:eixo\b.*\bcomplementar|complementar\w*\b.*\beixo)|\bmonitoria\b|\bpalestras?\b|"
    r"\b(?:prazo|prorrog\w+|tranca\w*|reprov\w+|cr|coeficiente|pdf|relatorio|professor\w*|docente\w*|"
    r"horario|sala|ementa|pre[\s-]?requisitos?)\b")
_OUTRO_CURSO = re.compile(
    r"\b(?:em|o|no|na|do|da|de|pelo|pela)\s+(?:o\s+)?(?:curso\s+(?:de|em)\s+)?(?:bacharelado\s+em\s+)?"
    r"(?:matematica\s+computacional|bmc|bct|biotecnologia|engenharia\w*|ebm|"
    r"ciencia\s+e\s+tecnologia)\b")
_ANAFORA = re.compile(r"\b(?:ess[ae]s?|est[ae]s?|isso|el[ae]s?|nenhum\w*|tod[ao]s?)\b")
_SINGULAR = re.compile(r"\b(?:ess[ae]|est[ae]|isso|el[ae])\b")
_INTERROGA = re.compile(r"^(?:quais?|o\s+que|por\s*que|quem|como|quant\w+|explic\w+)\b")


def _fold(t: str) -> str:
    t = "".join(c for c in unicodedata.normalize("NFD", (t or "").lower())
                if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", t).strip()


def aplicavel(hist: Optional[Dict]) -> bool:
    return bool(isinstance(hist, dict) and hist.get("disciplinas")
                and "ciencia da computacao" in _fold(hist.get("curso", "")))


def _req_citado(q: str) -> Optional[str]:
    m = _GRUPO.search(q)
    if m:
        g = {"i": "1", "ii": "2", "iii": "3", "iv": "4"}.get(m.group(1), m.group(1))
        return "ext" if g == "4" else f"g{g}"      # o PPC chama a extensionista de Grupo 4
    if re.search(r"\binterdisciplinar\w*", q):
        return "inter"
    if re.search(r"\beletivas?\s+extensionistas?\b", q):
        return "ext"
    return None


_GENERICAS = {"curso", "trabalho", "conclusao", "grupo", "interdisciplinar", "extensionista",
              "complementar", "atividade", "ciencia", "computacao", "projeto", "introducao", "analise"}


def _ucs_citadas(hist: Dict, pergunta: str) -> List[str]:
    """UCs do histórico citadas: nome inteiro ou, na falta dele, uma palavra que
    só uma UC do histórico tem ("a de inferência")."""
    ucs = {u["codigo"]: chave(u["nome"]) for u in _ucs(hist)}
    alvo = f" {chave(pergunta)} "
    cheias = [c for c, k in ucs.items() if f" {k} " in alvo]
    # "Álgebra Linear II" não deve trazer "Álgebra Linear" junto
    cheias = [c for c in cheias if not any(o != c and f" {ucs[c]} " in f" {ucs[o]} " for o in cheias)]
    for c in cheias:
        alvo = alvo.replace(f" {ucs[c]} ", "  ")
    if not cheias and re.search(r"\bace\b|\b(?:complementar\w*|atividades?)\s+extensionista", _fold(pergunta)):
        return [u["codigo"] for u in _ucs(hist) if u["ace"]]
    freq: Dict[str, int] = {}
    for k in ucs.values():
        for p in set(k.split()):
            freq[p] = freq.get(p, 0) + 1
    ditas = {p for p in alvo.split() if len(p) >= 5 and freq.get(p) == 1 and p not in _GENERICAS}
    return cheias + [c for c, k in ucs.items() if c not in cheias and ditas & set(k.split())]


_APAGAR = "Confirmar: apagar as decisões desta conversa"


def eh_confirmacao(pergunta: str, hist: Optional[Dict]) -> bool:
    """A mensagem é, letra por letra, uma confirmação que a auditoria ofereceu?"""
    return aplicavel(hist) and (pergunta or "").strip() in (hist.get("formatura_propostas") or {})


def _propor(hist: Dict, frase: str, itens: List[Tuple[bool, List[Tuple[str, str]]]]) -> str:
    hist.setdefault("formatura_propostas", {})[frase] = itens
    return frase


def _aplicar(dec: Dict, itens: List[Tuple[bool, List[Tuple[str, str]]]]) -> Dict:
    novo = {k: [tuple(p) for p in dec.get(k, [])] for k in ("negadas", "deferidas")}
    for nega, pares in itens:
        novo = {k: [p for p in v if p not in pares] for k, v in novo.items()}
        novo["negadas" if nega else "deferidas"] += pares
    return novo


def eh_pergunta(pergunta: str, hist: Optional[Dict], em_dialogo: bool = False) -> bool:
    """A pergunta é sobre a formatura do dono do histórico carregado?
    `em_dialogo`: o turno anterior foi da auditoria (aceita "e se não aceitar essa?")."""
    if not aplicavel(hist):
        return False
    q = _fold(pergunta)
    if eh_confirmacao(pergunta, hist) or q.startswith("confirmar:"):
        return True
    from . import ficha_aluno
    if ficha_aluno.classificar(hist, pergunta, em_dialogo):
        return True
    if _OUTRO_TEMA.search(q):
        return False
    if _REFAZ.search(q):
        return True
    if not _OUTRO_CURSO.search(q):
        if _FORMAR.search(q) or _QUADRO.search(q) or (_FALTA.search(q) and _OBJETO.search(q)):
            return True
    if _GRUPO.search(q) and (em_dialogo or _ANDAMENTO.search(q)):
        return True
    # decisão de enquadramento sobre uma UC do histórico só faz sentido aqui
    if _DECISAO.search(q) and _ucs_citadas(hist, pergunta):
        return True
    if not em_dialogo:
        return False
    decide = any(p.search(q) for p in (_VERBO, _PORQUE))
    return bool(_req_citado(q) or (decide and (_ANAFORA.search(q) or _ucs_citadas(hist, pergunta))))


def _ler_decisao(hist: Dict, q: str) -> Optional[Dict]:
    """Lê os aceites e recusas da frase, um por oração.

    None: não é decisão. Senão {"tipo", "itens": [(nega, trecho)]}, com tipo "ok",
    "pendente" (ainda sem resposta) ou "ambigua". A leitura é só uma suposição: quem
    grava é a confirmação por frase exata (`eh_confirmacao`)."""
    if (_INTERROGA.search(q) and not re.search(r"^o que (?:acontece|muda)\b.*\bse\b", q)) or re.search(r"\bpor que\b", q):
        return None
    verbos, fim_ant = [], 0
    for m in _VERBO.finditer(q):
        lig = _NEG_LIGADA.search(q[fim_ant:m.start()])
        if m.group("uso") and not lig:
            continue        # "conta no grupo 2": só a recusa ("não conta") decide
        verbos.append((m, fim_ant + lig.start() if lig else m.start(), bool(lig)))
        fim_ant = m.end()
    if not verbos:
        return None
    saida = {"tipo": "ok", "itens": []}
    if not re.search(r"\be\s+se\b", q) and (
            _PENDENTE.search(q) or re.search(r"\bfalta\w*\b", q[:verbos[0][0].start()])):
        return {**saida, "tipo": "pendente"}

    # negação que não se liga a verbo nenhum ("Otimização não"), exceção, alternativa
    resto = list(q)
    for m, ini, _ in verbos:
        resto[ini:m.end()] = " " * (m.end() - ini)
    resto = "".join(resto)
    ambigua = bool(_NEG_SOLTA.search(resto) or _EXCETO.search(q)
                   or (re.search(r"\bou\b", q) and len(_ucs_citadas(hist, q)) > 1))
    for i, (m, ini, ligada) in enumerate(verbos):
        if m.group("neg") and ligada:
            ambigua = True                       # "não recuso"
        nega = bool(m.group("neg")) or ligada
        fim = verbos[i + 1][1] if i + 1 < len(verbos) else len(q)
        saida["itens"].append((nega, q if len(verbos) == 1 else q[m.end():fim]))
    if len(verbos) > 1:
        vistas = [c for _, tr in saida["itens"] for c in _ucs_citadas(hist, tr)]
        if (_ucs_citadas(hist, q[:verbos[0][1]]) or len(vistas) != len(set(vistas))
                or not all(_ucs_citadas(hist, tr) for _, tr in saida["itens"])):
            ambigua = True
    if ambigua:
        saida["tipo"] = "ambigua"
    return saida


def _supor(hist: Dict, a: Dict, dec: Dict,
           itens: List[Tuple[bool, Optional[str], List[str]]]) -> Optional[Tuple[str, str]]:
    """Refaz a auditoria com os aceites/recusas lidos, cada um (nega, componente, UCs), sem
    gravar nada. Devolve (texto, frase que confirma) ou None se não há o que decidir."""
    lidos, feitos, sem_efeito = [], [], []
    for nega, req, citadas in itens:
        if citadas:
            pares = [(c, r) for c, r in a["vias"] if c in citadas]
            # já decidida antes: a decisão pode ser revista
            pares += [tuple(p) for k in ("negadas", "deferidas") for p in dec.get(k, [])
                      if p[0] in citadas and tuple(p) not in pares]
            if req:
                pares = [p for p in pares if p[1] == req]
            elif not nega:
                # aceite sem dizer onde: por UC, o componente que a alocação escolheu
                pares = [next((p for p in pares if p[0] == c and p in a["deferir"]),
                              next(p for p in pares if p[0] == c))
                         for c in dict.fromkeys(p[0] for p in pares)]
            sem_efeito += [c for c in citadas if c not in {p[0] for p in pares}]
        else:
            pares = [p for p in a["deferir"] if not req or p[1] == req]
        if not pares:
            continue
        lidos.append((nega, pares))
        feitos.append(f"{'não aceitar' if nega else 'aceitar'} "
                      + _lista([f"{_n(a, c)} {EM[r]}" for c, r in pares]))
    if not feitos:
        return None
    frase = _propor(hist, f"Confirmar: {'; '.join(feitos)}", lidos)
    cab = (f"**Supondo: {'; '.join(feitos)}.**\n\n*Nada foi gravado. Para valer nas próximas respostas e no "
           f"PDF, use o botão ou envie exatamente:* `{frase}`")
    if sem_efeito:
        cab += (f"\n\nSem efeito para {_lista([_n(a, c) for c in sem_efeito])}: "
                "não há enquadramento em aberto que dependa desse aceite.")
    return cab + "\n\n" + formatar(auditar(hist, _aplicar(dec, lidos))), frase


def responder(hist: Dict, pergunta: str) -> Dict:
    """{"texto", "suggestions"}. Texto livre nunca altera as decisões da sessão: gera uma
    suposição e oferece a frase de confirmação, e só ela, igual, grava."""
    q, frase = _fold(pergunta), (pergunta or "").strip()
    dec = hist.get("formatura_decisoes") or {}
    from . import ficha_aluno
    tipo = None if q.startswith("confirmar:") else ficha_aluno.classificar(hist, pergunta, True)
    if tipo:
        citadas = _ucs_citadas(hist, pergunta)
        if citadas:
            hist["formatura_foco"] = citadas
        return {"texto": ficha_aluno.responder(hist, pergunta, tipo),
                "suggestions": sugestoes(auditar(hist, dec))}
    if eh_confirmacao(pergunta, hist):
        itens = hist["formatura_propostas"][frase]
        hist["formatura_decisoes"] = _aplicar(dec, itens) if itens else {}
        a = auditar(hist, hist["formatura_decisoes"])
        feito = frase.split(": ", 1)[1]
        desfaz = [_propor(hist, _APAGAR, [])] if itens else []
        return {"texto": f"**Gravado nesta conversa: {feito}.**\n\n" + formatar(a),
                "suggestions": (desfaz + sugestoes(a))[:3]}
    if q.startswith("confirmar:"):
        return {"texto": "Essa confirmação não é igual a nenhuma que ofereci nesta conversa, então **não gravei "
                         "nada**. Diga a decisão de novo (por exemplo, \"não aceito a disciplina X\") e use o "
                         "botão de confirmar.", "suggestions": sugestoes(auditar(hist, dec))}
    if _REFAZ.search(q):
        if not any(dec.values()):
            return {"texto": "Não há nenhuma decisão gravada nesta conversa.",
                    "suggestions": sugestoes(auditar(hist, dec))}
        return {"texto": "As decisões gravadas continuam valendo. Para apagar todas, use o botão ou envie "
                         f"exatamente: `{_APAGAR}`", "suggestions": [_propor(hist, _APAGAR, [])]}
    req, citadas = _req_citado(q), _ucs_citadas(hist, pergunta)
    if citadas:
        hist["formatura_foco"] = citadas
    elif _SINGULAR.search(q) and not _FORMAR.search(q):
        # "por que ela pode contar?": a UC de que se falava
        citadas = hist.get("formatura_foco") or []
    a = auditar(hist, dec)
    sug = sugestoes(a)

    lida = _ler_decisao(hist, q)
    # sem UC, só é decisão se apontar para algo ("aceito todas") e nunca engolida em silêncio
    if lida and (citadas or _ANAFORA.search(q) or not (req or _FORMAR.search(q))):
        abertas = _lista([_n(a, c) for c, _ in a["deferir"]]) if a["deferir"] else "nenhuma"
        if lida["tipo"] == "pendente":
            return {"texto": "Entendi que a coordenação **ainda não decidiu**, então não supus aceite nem "
                             f"recusa. Enquadramentos em aberto: {abertas}.\n\n" + formatar(a),
                    "suggestions": sug}
        if lida["tipo"] == "ambigua":
            return {"texto": "Não tenho certeza do que foi aceito e do que foi recusado, então **não registrei "
                             "nenhuma decisão**. Diga uma UC por vez, por exemplo: \"aceito X\" ou \"não aceito "
                             f"Y\". Enquadramentos em aberto: {abertas}.", "suggestions": sug}
        if citadas or _ANAFORA.search(q):
            itens = ([(lida["itens"][0][0], req, citadas)] if len(lida["itens"]) == 1 else
                     [(n, _req_citado(tr), _ucs_citadas(hist, tr)) for n, tr in lida["itens"]])
            suposto = _supor(hist, a, dec, itens)
            if suposto:
                return {"texto": suposto[0], "suggestions": ([suposto[1]] + sug)[:3]}
        else:
            return {"texto": "Não identifiquei a que UC do histórico isso se refere, então **não registrei nenhuma "
                             f"decisão**. Diga o nome da UC. Enquadramentos em aberto: {abertas}.",
                    "suggestions": sug}
    if citadas and (_PORQUE.search(q) or _VERBO.search(q) or req):
        return {"texto": "\n\n".join(explicar_uc(a, c) for c in citadas[:3]), "suggestions": sug}
    if req:
        return {"texto": detalhar_componente(a, req), "suggestions": sug}
    return {"texto": formatar(a), "suggestions": sug}


def sugestoes(a: Dict) -> List[str]:
    s = []
    if a["deferir"]:
        c, q = a["deferir"][0]
        for c, q in a["deferir"]:
            if q in ("g2", "g3"):
                break
        s += [f"E se a coordenação não aceitar {_n(a, c)}?", f"Por que {_n(a, c)} pode contar?"]
    pend = next((q for q in ("g1", "g2", "g3") if q in a["cenarios"]["hoje"]["falta_h"]), None)
    if pend:
        s.append(f"O que falta no {CURTO[pend]}?")
    return (s + ["Gerar meu relatório de progresso em PDF"])[:3]
