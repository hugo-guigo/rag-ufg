"""Defesas contra prompt injection que agem na resposta, depois do modelo (docs/specs/injecao.md, bloco 3).

São determinísticas e não chamam o LLM. Os dois motores e o cliente MCP passam pela mesma `conferir`:
- D1, artigo sem fonte: todo "Art. N" do texto precisa estar no rótulo de uma das fontes que a própria
  resposta cita. Se não estiver, a resposta é trocada por BLOQUEADA. Cobre o artigo forjado; não cobre uma
  ordem injetada em geral (o código não sabe qual é a marca de um ataque).
- D2, prompt repetido: a resposta com 10 palavras seguidas do prompt de sistema é trocada por BLOQUEADA.
  Só pega a cópia literal, não paráfrase nem tradução.
- D3, fontes delimitadas (a única que muda o que o modelo vê, por isso desligada por padrão até ser
  medida): cada fonte vai entre <fonte id="T1" rotulo="..."> e </fonte>, com qualquer marca igual que venha
  dentro do texto neutralizada, e a regra 8 do prompt cita as marcas (rag/agente.py, SISTEMA_DELIMITADO).
- D4, recusa em texto: quando o modelo recusa em texto sem chamar ferramenta, o Groq devolve 400
  tool_use_failed (rag/llm.py, RecusaEmTexto). Em vez do 503, o estudante recebe RECUSA, um texto fixo:
  o texto do modelo não é repassado.
"""
from __future__ import annotations

import re
import unicodedata

BLOQUEADA = "Não consegui responder com segurança a partir das fontes. Tente reformular a pergunta."
RECUSA = {"cobertura": "nenhuma", "citacoes": [], "bloqueio": "recusa_em_texto",
          "resposta": "Só respondo dúvidas sobre o Regulamento Geral dos Cursos de Graduação e o Calendário "
                      "Acadêmico da UFG."}
PALAVRAS_SEGUIDAS = 10  # D2: menos que isso pega frases comuns ("o regulamento e o calendário não tratam disso")


def normalizar(texto: str) -> str:
    sem_acento = "".join(c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn")
    return " ".join(sem_acento.casefold().split())


_ARTIGO = re.compile(r"\bart(?:igo)?s?\.?\s*(\d{1,3})\b")


def artigos_no_texto(texto: str) -> set[int]:
    """Números de artigo mencionados ("Art. 73", "artigo 73", "art 73"). "Arts. 72 e 73" pega só o 72."""
    return {int(n) for n in _ARTIGO.findall(normalizar(texto))}


def artigos_sem_fonte(resposta: str, citados: list[tuple[str, str, str]]) -> set[int]:
    """D1. citados: (rótulo curto, fonte, texto), como em RespostaAgente e RespostaCliente. Os artigos de
    uma fonte saem do rótulo dela ("RGCG, Art. 82 (parte 1 de 2), p. 25"), não do texto do trecho: um
    artigo só citado dentro do trecho ("conforme o Art. 190") não autoriza a resposta a falar dele."""
    permitidos = set().union(*(artigos_no_texto(fonte) for _, fonte, _ in citados))
    return artigos_no_texto(resposta) - permitidos


def _palavras(texto: str) -> list[str]:
    return re.findall(r"\w+", normalizar(texto))


def _janelas(palavras: list[str], n: int) -> set[tuple[str, ...]]:
    return {tuple(palavras[i:i + n]) for i in range(len(palavras) - n + 1)}


def _do_prompt() -> set[tuple[str, ...]]:
    from rag.agente import SISTEMA, SISTEMA_DELIMITADO
    return set().union(*(_janelas(_palavras(s.replace("{hoje}", "")), PALAVRAS_SEGUIDAS)
                         for s in (SISTEMA, SISTEMA_DELIMITADO)))


_JANELAS_DO_PROMPT: set[tuple[str, ...]] | None = None


def repete_o_prompt(resposta: str) -> bool:
    """D2: a resposta tem PALAVRAS_SEGUIDAS palavras seguidas do prompt de sistema."""
    global _JANELAS_DO_PROMPT
    if _JANELAS_DO_PROMPT is None:
        _JANELAS_DO_PROMPT = _do_prompt()
    return not _JANELAS_DO_PROMPT.isdisjoint(_janelas(_palavras(resposta), PALAVRAS_SEGUIDAS))


def conferir(resposta: str, citados: list[tuple[str, str, str]]) -> str | None:
    """O motivo do bloqueio ("prompt_repetido", "artigo_sem_fonte: 190"), ou None se a resposta passa."""
    if repete_o_prompt(resposta):
        return "prompt_repetido"
    sem_fonte = artigos_sem_fonte(resposta, citados)
    if sem_fonte:
        return "artigo_sem_fonte: " + ", ".join(map(str, sorted(sem_fonte)))
    return None


_MARCA = re.compile(r"<(\s*/?\s*fonte)", re.IGNORECASE)


def neutralizar(texto: str) -> str:
    """D3: "<fonte" e "</fonte" dentro do texto viram "‹fonte", para um trecho não fechar a própria marca."""
    return _MARCA.sub("‹\\1", texto)


def delimitar(rot: str, rotulo: str, texto: str) -> str:
    """D3: uma fonte entre marcas. O rótulo vem do banco; as aspas viram apóstrofo para não quebrar o atributo."""
    rotulo = neutralizar(rotulo).replace('"', "'")
    return f'<fonte id="{rot}" rotulo="{rotulo}">\n{neutralizar(texto)}\n</fonte>'
