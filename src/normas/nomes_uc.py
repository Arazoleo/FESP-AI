"""Chave canônica de nome de UC: o histórico, o PPC e a DAE grafam diferente."""

import re
import unicodedata

_VAZIAS = {"de", "da", "do", "das", "dos", "a", "as", "o", "os", "e", "em", "no", "na",
           "ao", "aos", "para", "por"}
# Mesma UC com nomes diferentes nos documentos oficiais.
_SINONIMOS = (
    (r"\btcc\b", "trabalho conclusao curso"),
    (r"^interface humano computador", "interacao humano computador"),
    (r"^ciencia tecnologia sociedade meio ambiente$", "ciencia tecnologia sociedade ambiente"),
    (r"^serie equacao diferencial$", "serie equacao diferencial ordinaria"),
    (r"\bux$", ""),
    # PPC 2023, 7.4: a eletiva virou a fixa "... e Experiência do Usuário"
    (r"^interacao humano computador$", "interacao humano computador experiencia usuario"),
)


def _singular(p: str) -> str:
    if len(p) <= 3:
        return p
    for fim, sub in (("oes", "ao"), ("ais", "al"), ("eis", "el"), ("ns", "m")):
        if p.endswith(fim):
            return p[:-len(fim)] + sub
    if p.endswith(("res", "zes")):
        return p[:-2]
    return p[:-1] if p.endswith("s") and not p.endswith("ss") else p


def chave(nome: str) -> str:
    t = "".join(c for c in unicodedata.normalize("NFD", (nome or "").lower())
                if unicodedata.category(c) != "Mn")
    t = " ".join(_singular(p) for p in re.findall(r"[a-z0-9]+", t) if p not in _VAZIAS)
    for pat, sub in _SINONIMOS:
        t = re.sub(pat, sub, t).strip()
    return t
