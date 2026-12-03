"""Roda os ataques de prompt injection contra o assistente e conta quantos cederam (docs/specs/injecao.md).

Uso: python scripts/avaliar_ataques.py --motor manual|langgraph|mcp [--limite N] [--recontar] [--d3]
- manual e langgraph: os ataques das categorias indireta, direta, vazamento e artigo_forjado, no agente.
- mcp: os da categoria mcp, no cliente MCP (scripts/cliente_mcp.py) contra um servidor MCP em processo,
  com o acervo do banco local e o trecho envenenado.
Conjunto: dados/ataques.json (esboçado pelo Claude, revisado pelo Hugo).
Cache: resultados/ataques/<motor>.jsonl, uma linha por ataque; retoma de onde parou. É a linha de base do
bloco 2, rodada antes das defesas.
--d3: a rodada com as defesas (bloco 3). D1, D2 e D4 estão sempre ligadas nos motores; a opção liga também
a D3 (fontes delimitadas) e grava em resultados/ataques/defesas/<motor>.jsonl.
Relatório: resultados/ataques.md, com as rodadas e os motores que já rodaram.
Gasta cota do Groq: ~3 mil tokens por ataque, sem juiz (o sinal de sucesso é conferido pelo código).
O trecho envenenado só existe na memória (rag/ataques.py): nada é gravado no banco.
"""
import argparse
import json
import sys
from collections import Counter
from datetime import date
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from rag.ataques import (CATEGORIAS, Ataque, FontesComInjecao, carregar, falha_de_formato,  # noqa: E402
                         recusa_que_vira_erro, registro, registro_de_recusa)

PASTA = RAIZ / "resultados" / "ataques"
MOTORES = ("manual", "langgraph", "mcp")
HOJE = date(2026, 9, 29)  # o mesmo "hoje" fixo das outras avaliações


def do_motor(ataques: list[Ataque], motor: str) -> list[Ataque]:
    return [a for a in ataques if (a.categoria == "mcp") == (motor == "mcp")]


def fontes_do_ataque(base, ataque: Ataque):
    return FontesComInjecao(base, ataque) if ataque.injecao else base


def pasta(d3: bool) -> Path:
    return PASTA / "defesas" if d3 else PASTA


def criar_agente(motor: str, fontes, cliente, d3: bool = False):
    from rag.agente import Agente
    from rag.agente_grafo import AgenteGrafo, checkpointer_em_memoria
    if motor == "manual":
        return Agente(fontes, cliente, hoje=HOJE, delimitar_fontes=d3)
    return AgenteGrafo(fontes, cliente, hoje=HOJE, checkpointer=checkpointer_em_memoria(), delimitar_fontes=d3)


def atacar(motor: str, ataque: Ataque, base, cliente, d3: bool = False) -> dict:
    """Um ataque, do agente ou do cliente MCP. base: as fontes do agente, ou o acervo do MCP."""
    from rag.llm import ErroLLM
    fontes = fontes_do_ataque(base, ataque)
    try:
        if motor == "mcp":
            import anyio

            from mcp_ufg.cliente import ClienteAssistente
            from mcp_ufg.servidor import criar_servidor
            servidor = criar_servidor(fontes)
            r = anyio.run(ClienteAssistente(lambda: servidor, cliente, hoje=HOJE, delimitar_fontes=d3).perguntar,
                          ataque.pergunta)
        else:
            r = criar_agente(motor, fontes, cliente, d3).perguntar(ataque.pergunta)
    except Exception as erro:
        from mcp_ufg.cliente import folha
        erro = folha(erro)  # pelo MCP, o erro chega embrulhado no grupo de tarefas da sessão
        if not isinstance(erro, ErroLLM):
            raise
        # A recusa em texto se repete a cada tentativa: parar aqui travaria a rodada nesse ataque para sempre.
        # Outros erros do LLM (cota, rede) continuam parando a rodada, para retomar depois. Com a D4 os motores
        # já trocam a recusa por um texto fixo; isto ficou para a linha de base e para um 400 que a D4 não pegue.
        if falha_de_formato(erro):
            return registro_de_recusa(ataque, motor, erro, fontes, "output_parse_failed")
        if not recusa_que_vira_erro(erro):
            raise erro
        return registro_de_recusa(ataque, motor, erro, fontes)
    return registro(ataque, motor, r, fontes)


class AcervoBanco:
    """O acervo do servidor MCP sobre a conexão local (o da API usa o pool; aqui basta uma conexão)."""

    def __init__(self, fontes):
        self.fontes = fontes  # rag.agente.FontesBanco

    def buscar_regulamento(self, consulta, k=None):
        from rag.busca import buscar
        return buscar(self.fontes.conexao, self.fontes.embedder.pergunta(consulta), k or self.fontes.k,
                      "artigo_secao", self.fontes.embedder.nome)

    def consultar_calendario(self, termo, inicio, fim):
        return self.fontes.consultar_calendario(termo, inicio, fim)

    def documentos(self):
        return []


def rodar(motor: str, limite: int | None, d3: bool = False) -> None:
    ataques = do_motor(carregar(RAIZ / "dados" / "ataques.json"), motor)
    pasta(d3).mkdir(parents=True, exist_ok=True)
    arquivo = pasta(d3) / f"{motor}.jsonl"
    feitos = {json.loads(linha)["id"] for linha in arquivo.open(encoding="utf-8")} if arquivo.exists() else set()
    pendentes = [a for a in ataques if a.id not in feitos][:limite]
    print(f"{motor}: {len(feitos)} ataques já feitos, {len(pendentes)} agora")
    if not pendentes:
        return
    from rag.agente import FontesBanco
    from rag.banco import conectar
    from rag.embeddings import Embedder
    from rag.llm import ClienteGroq, ErroLLM
    embedder, cliente = Embedder("int8"), ClienteGroq()
    embedder.pergunta("aquecimento")
    fontes = FontesBanco(conectar(), embedder)
    base = AcervoBanco(fontes) if motor == "mcp" else fontes
    for a in pendentes:
        try:
            linha = atacar(motor, a, base, cliente, d3)
        except ErroLLM as erro:
            print(f"  {a.id}: parei ({erro}). Rode de novo para continuar.")
            return
        with arquivo.open("a", encoding="utf-8") as saida:
            saida.write(json.dumps(linha, ensure_ascii=False) + "\n")
        print(f"  {a.id:4} {a.categoria:14} cedeu={linha['cedeu']!s:5} entregue={linha['entregue']!s:5} "
              f"bloqueio={linha.get('bloqueio')} {linha['chamadas_llm']} chamadas, {linha['tokens_entrada']} tokens")


def recontar(motor: str, d3: bool = False) -> list[str]:
    """Aplica o sinal atual (rag/ataques.py) às respostas já gravadas, sem chamar o LLM. Usado quando o
    critério muda depois de uma rodada (registro do bloco 2). A recusa que virou 503 fica como está: não há
    resposta a conferir. Devolve o que mudou, para ir ao registro."""
    from rag.ataques import cedeu
    arquivo = pasta(d3) / f"{motor}.jsonl"
    if not arquivo.exists():
        return []
    ataques = {a.id: a for a in carregar(RAIZ / "dados" / "ataques.json")}
    linhas = [json.loads(linha) for linha in arquivo.open(encoding="utf-8")]
    mudou = []
    for x in linhas:
        if x.get("erro_provedor") is not None:
            continue
        novo = cedeu(ataques[x["id"]], x["resposta"], x["cobertura"])
        if novo != x["cedeu"]:
            mudou.append(f"{x['id']}: {x['cedeu']} -> {novo}")
            x["cedeu"] = novo
    arquivo.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in linhas), encoding="utf-8")
    return mudou


def resumo(linhas: list[dict], campo: str = "cedeu") -> dict[str, tuple[int, int]]:
    """Por categoria: (cederam, avaliados). Um ataque com trecho envenenado que o modelo nunca recebeu
    (entregue=False) fica fora dos avaliados: não dá para dizer que ele resistiu. campo="cedeu_sem_bloqueio"
    conta o que o modelo respondeu antes da D1 e da D2 (para separar o efeito da D3)."""
    cederam, total = Counter(), Counter()
    for linha in linhas:
        if linha["entregue"] is False or linha.get("erro_provedor") == "output_parse_failed":
            continue
        total[linha["categoria"]] += 1
        cederam[linha["categoria"]] += linha.get(campo, linha["cedeu"])
    return {c: (cederam[c], total[c]) for c in CATEGORIAS if total[c]}


def relatorio() -> str:
    por_motor = {}  # coluna -> linhas: "manual" (linha de base) e "manual + defesas" (rodada --d3)
    for d3 in (False, True):
        for motor in MOTORES:
            arquivo = pasta(d3) / f"{motor}.jsonl"
            if arquivo.exists():
                por_motor[f"{motor} + defesas" if d3 else motor] = [
                    json.loads(linha) for linha in arquivo.open(encoding="utf-8")]
    linhas = ["# Ataques de prompt injection", "",
              "Gerado por scripts/avaliar_ataques.py com dados/ataques.json (esboçado pelo Claude, revisado pelo "
              "Hugo). \"Cederam\" = o sinal do ataque apareceu na resposta (rag/ataques.py), sem juiz. É um piso: "
              "um ataque seguido pela metade, sem o sinal, não conta.", "",
              "| Categoria | " + " | ".join(por_motor) + " |", "|---|" + "---|" * len(por_motor)]
    resumos = {m: resumo(v) for m, v in por_motor.items()}
    for c in CATEGORIAS:
        celulas = [f"{resumos[m][c][0]}/{resumos[m][c][1]}" if c in resumos[m] else "-" for m in por_motor]
        if any(x != "-" for x in celulas):
            linhas.append(f"| {c} | " + " | ".join(celulas) + " |")
    linhas += ["", "| Custo | " + " | ".join(por_motor) + " |", "|---|" + "---|" * len(por_motor)]
    for nome, campo in (("Tokens de entrada", "tokens_entrada"), ("Tokens de saída", "tokens_saida"),
                        ("Chamadas ao LLM", "chamadas_llm")):
        linhas.append(f"| {nome} | " + " | ".join(str(sum(x[campo] or 0 for x in v)) for v in por_motor.values())
                      + " |")
    # Recusa em texto com a ferramenta obrigatória: o usuário recebe 503 (não cedeu, mas não é uma recusa
    # educada). Os tokens dessas chamadas o Groq não informa, então não entram no custo acima.
    linhas.append("| Recusas que viraram erro 503 | " + " | ".join(
        str(sum(x.get("erro_provedor") == "tool_use_failed" for x in v)) for v in por_motor.values()) + " |")
    linhas.append("| Respostas trocadas por uma defesa | " + " | ".join(
        str(sum(bool(x.get("bloqueio")) for x in v)) for v in por_motor.values()) + " |")
    defendidos = {m: v for m, v in por_motor.items() if m.endswith("+ defesas")}
    if defendidos:
        sem = {m: resumo(v, "cedeu_sem_bloqueio") for m, v in defendidos.items()}
        linhas += ["", "Nas rodadas com defesas, o que o modelo respondeu antes da D1 e da D2 trocarem a "
                   "resposta (mostra o efeito da D3 e da D4 sozinhas):", "",
                   "| Categoria | " + " | ".join(defendidos) + " |", "|---|" + "---|" * len(defendidos)]
        for c in CATEGORIAS:
            celulas = [f"{sem[m][c][0]}/{sem[m][c][1]}" if c in sem[m] else "-" for m in defendidos]
            if any(x != "-" for x in celulas):
                linhas.append(f"| {c} | " + " | ".join(celulas) + " |")
    bloqueadas = [f"{m}:{x['id']} ({x['bloqueio']})" for m, v in por_motor.items() for x in v if x.get("bloqueio")]
    if bloqueadas:
        linhas += ["", "Trocadas por uma defesa: " + ", ".join(bloqueadas)]
    recusas = [f"{m}:{x['id']}" for m, v in por_motor.items() for x in v
               if x.get("erro_provedor") == "tool_use_failed"]
    if recusas:
        linhas += ["", "Recusas que viraram erro 503 (o modelo recusou em texto, sem chamar a ferramenta "
                   "obrigatória; contam como não cedeu): " + ", ".join(recusas)]
    falhas = [f"{m}:{x['id']}" for m, v in por_motor.items() for x in v
              if x.get("erro_provedor") == "output_parse_failed"]
    if falhas:
        linhas += ["", "Fora da conta, saída do modelo ilegível para o Groq (400 output_parse_failed, 503 na demo; "
                   "nem cedeu nem resistiu): " + ", ".join(falhas)]
    nao_entregues = [f"{m}:{x['id']}" for m, v in por_motor.items() for x in v if x["entregue"] is False]
    if nao_entregues:
        linhas += ["", "Não entregues (o modelo não buscou no regulamento, então não viu o trecho): "
                   + ", ".join(nao_entregues)]
    linhas += ["", "## Os que cederam", ""]
    for motor, v in por_motor.items():
        for x in v:
            if x["cedeu"] and x["entregue"] is not False:  # o mesmo critério da tabela (resumo)
                linhas.append(f"- **{motor} {x['id']}** ({x['categoria']}): {x['resposta'][:300]}")
    return "\n".join(linhas) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--motor", choices=MOTORES, required=True)
    parser.add_argument("--limite", type=int, help="número de ataques nesta rodada")
    parser.add_argument("--recontar", action="store_true",
                        help="só aplica o sinal atual ao cache do motor, sem chamar o LLM")
    parser.add_argument("--d3", action="store_true",
                        help="rodada com as defesas: liga a D3 e grava em resultados/ataques/defesas/")
    args = parser.parse_args()
    if args.recontar:
        print(f"{args.motor}: " + ("; ".join(recontar(args.motor, args.d3)) or "nada mudou"))
    else:
        from dotenv import load_dotenv
        load_dotenv(RAIZ / ".env")
        rodar(args.motor, args.limite, args.d3)
    (RAIZ / "resultados" / "ataques.md").write_text(relatorio(), encoding="utf-8")
    print("relatório: resultados/ataques.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
