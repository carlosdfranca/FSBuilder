"""Criação, edição e exclusão de movimentações e saldos iniciais, com as validações de negócio."""
from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, DecimalField, F, Max, Sum, When

from df.models import Conta, Fundo, Movimentacao, PeriodoDF, SaldoInicial
from df.services.periodo_service import ano_do_saldo_inicial, atualizar_periodos_da_data, garantir_periodos_anuais


def data_fechamento(fundo: Fundo) -> date | None:
    """Data de referência do último período finalizado do fundo (None se não há)."""
    return PeriodoDF.objects.filter(
        fundo=fundo, status="finalizada", data_referencia__isnull=False
    ).aggregate(d=Max("data_referencia"))["d"]


def _checar_fechamento(fechamento: date | None, data: date) -> None:
    if fechamento is not None and data <= fechamento:
        raise ValidationError(
            f"A data {data:%d/%m/%Y} está dentro de um período já finalizado "
            f"(até {fechamento:%d/%m/%Y}). Reabra o período para alterar."
        )


def validar_data_aberta(fundo: Fundo, data: date) -> None:
    """DF emitida não pode mudar sozinha: bloqueia datas dentro de período finalizado."""
    _checar_fechamento(data_fechamento(fundo), data)


def validar_conta_lancavel(conta: Conta, data: date) -> None:
    if not conta.is_analitica:
        raise ValidationError(f"A conta {conta.codigo} é sintética e não recebe lançamento.")
    if not conta.is_ativa:
        raise ValidationError(f"A conta {conta.codigo} está inativa.")
    if conta.vigencia_inicio and data < conta.vigencia_inicio:
        raise ValidationError(f"A conta {conta.codigo} só vale a partir de {conta.vigencia_inicio:%d/%m/%Y}.")
    if conta.vigencia_fim and data > conta.vigencia_fim:
        raise ValidationError(f"A conta {conta.codigo} deixou de valer em {conta.vigencia_fim:%d/%m/%Y}.")


def validar_lancamento(
    conta: Conta, data: date, valor: Decimal, fechamento: date | None, data_base_saldo: date | None
) -> None:
    """
    Regras de uma movimentação, sem acessar o banco: serve ao lançamento manual e à importação
    em lote (que carrega `fechamento` e as datas-base uma única vez).
    """
    validar_conta_lancavel(conta, data)
    _checar_fechamento(fechamento, data)
    if valor == 0:
        raise ValidationError("O valor da movimentação não pode ser zero.")
    if data_base_saldo is not None and data <= data_base_saldo:
        raise ValidationError(
            f"A conta {conta.codigo} tem saldo inicial em {data_base_saldo:%d/%m/%Y}; "
            f"só aceita movimentações posteriores a essa data."
        )


def _validar_movimentacao(fundo: Fundo, conta: Conta, data: date, valor: Decimal) -> None:
    base = SaldoInicial.objects.filter(fundo=fundo, conta=conta).values_list("data_base", flat=True).first()
    validar_lancamento(conta, data, valor, data_fechamento(fundo), base)


@transaction.atomic
def criar_movimentacao(
    fundo: Fundo,
    conta: Conta,
    data: date,
    valor: Decimal,
    usuario=None,
    *,
    historico: str = "",
    documento: str = "",
    origem: str = Movimentacao.Origem.MANUAL,
    lote=None,
) -> Movimentacao:
    _validar_movimentacao(fundo, conta, data, valor)
    mov = Movimentacao.objects.create(
        fundo=fundo,
        empresa_id=fundo.empresa_id,
        conta=conta,
        data=data,
        valor=valor,
        historico=historico[:255],
        documento=documento[:60],
        origem=origem,
        lote=lote,
        criado_por=usuario,
        atualizado_por=usuario,
    )
    garantir_periodos_anuais(fundo, [data.year])
    atualizar_periodos_da_data(fundo, data)
    return mov


@transaction.atomic
def editar_movimentacao(
    mov: Movimentacao, usuario=None, *, conta: Conta | None = None, data: date | None = None,
    valor: Decimal | None = None, historico: str | None = None, documento: str | None = None,
) -> Movimentacao:
    nova_conta = conta or mov.conta
    nova_data = data or mov.data
    novo_valor = mov.valor if valor is None else valor
    validar_data_aberta(mov.fundo, mov.data)  # o lançamento original também precisa estar em período aberto
    _validar_movimentacao(mov.fundo, nova_conta, nova_data, novo_valor)

    data_antiga = mov.data
    mov.conta, mov.data, mov.valor = nova_conta, nova_data, novo_valor
    if historico is not None:
        mov.historico = historico[:255]
    if documento is not None:
        mov.documento = documento[:60]
    mov.atualizado_por = usuario
    mov.save()
    garantir_periodos_anuais(mov.fundo, [nova_data.year])
    for d in {data_antiga, nova_data}:
        atualizar_periodos_da_data(mov.fundo, d)
    return mov


@transaction.atomic
def excluir_movimentacao(mov: Movimentacao) -> None:
    validar_data_aberta(mov.fundo, mov.data)
    fundo, data = mov.fundo, mov.data
    mov.delete()
    atualizar_periodos_da_data(fundo, data)


@transaction.atomic
def definir_saldo_inicial(
    fundo: Fundo, conta: Conta, data_base: date, valor: Decimal, usuario=None
) -> SaldoInicial:
    if conta.is_resultado:
        raise ValidationError("Conta de resultado não tem saldo inicial: ela zera a cada 31/12.")
    validar_conta_lancavel(conta, data_base)
    validar_data_aberta(fundo, data_base)

    existente = SaldoInicial.objects.filter(fundo=fundo, conta=conta).first()
    if existente:
        validar_data_aberta(fundo, existente.data_base)
        data_antiga = existente.data_base
        existente.data_base, existente.valor, existente.atualizado_por = data_base, valor, usuario
        existente.save()
        garantir_periodos_anuais(fundo, [ano_do_saldo_inicial(data_base)])
        for d in {data_antiga, data_base}:
            atualizar_periodos_da_data(fundo, d)
        return existente
    saldo = SaldoInicial.objects.create(
        fundo=fundo, conta=conta, data_base=data_base, valor=valor, criado_por=usuario, atualizado_por=usuario
    )
    garantir_periodos_anuais(fundo, [ano_do_saldo_inicial(data_base)])
    atualizar_periodos_da_data(fundo, data_base)
    return saldo


@transaction.atomic
def excluir_saldo_inicial(saldo: SaldoInicial) -> None:
    validar_data_aberta(saldo.fundo, saldo.data_base)
    fundo, data = saldo.fundo, saldo.data_base
    saldo.delete()
    atualizar_periodos_da_data(fundo, data)


# ------------------------------------------------------------------ lançamento com contrapartidas
DEBITO, CREDITO = "D", "C"


class LancamentoInvalido(ValidationError):
    """Erro de um lançamento; `por_linha` = {índice da linha: mensagem} quando é de uma conta específica."""

    def __init__(self, mensagem: str, por_linha: dict[int, str] | None = None):
        super().__init__(mensagem)
        self.por_linha = por_linha or {}


def valor_com_sinal(conta: Conta, lado: str, quantia: Decimal) -> Decimal:
    """Débito aumenta o Ativo; crédito aumenta Passivo, PL e Resultado (mesma regra da importação)."""
    positivo = (lado == DEBITO) == (conta.natureza == Conta.Natureza.ATIVO)
    return quantia if positivo else -quantia


def lado_do_valor(conta: Conta, valor: Decimal) -> str:
    """Inverso de `valor_com_sinal`."""
    debito = (valor > 0) == (conta.natureza == Conta.Natureza.ATIVO)
    return DEBITO if debito else CREDITO


def diferenca(linhas) -> Decimal:
    """Débitos menos créditos das linhas ({"conta", "valor"}). Zero = lançamento fechado."""
    return sum(
        (l["valor"] if l["conta"].natureza == Conta.Natureza.ATIVO else -l["valor"] for l in linhas),
        Decimal("0"),
    )


def linhas_do_lancamento(mov: Movimentacao) -> list[Movimentacao]:
    """Todas as linhas do lançamento de `mov` (só ela, se for solta)."""
    if not mov.partida:
        return [mov]
    return list(
        Movimentacao.objects.filter(fundo_id=mov.fundo_id, partida=mov.partida).select_related("conta").order_by("id")
    )


@transaction.atomic
def salvar_lancamento(
    fundo: Fundo, data: date, linhas: list[dict], usuario=None, *,
    historico: str = "", documento: str = "", mov_base: Movimentacao | None = None,
) -> list[Movimentacao]:
    """
    Grava um lançamento fechado (débitos = créditos), com a conta principal e as contrapartidas.

    `linhas` = [{"conta": Conta, "valor": Decimal com sinal, "mov_id": int | None}]. Na edição
    (`mov_base`), linha com `mov_id` atualiza a existente, sem `mov_id` cria, e a linha do grupo que
    não veio é apagada. `mov_id` de fora do grupo vincula uma movimentação solta já digitada
    (manual, do mesmo fundo e da mesma data). Tudo ou nada.
    """
    if len(linhas) < 2:
        raise LancamentoInvalido("Informe ao menos uma contrapartida.")
    vistas: set[int] = set()
    for i, linha in enumerate(linhas):
        if linha["conta"].id in vistas:
            raise LancamentoInvalido(
                "A mesma conta não pode aparecer duas vezes no lançamento.", {i: "Conta repetida."}
            )
        vistas.add(linha["conta"].id)

    grupo = {m.id: m for m in linhas_do_lancamento(mov_base)} if mov_base else {}
    if any(m.lote_id for m in grupo.values()):
        raise LancamentoInvalido("Movimentação importada: desfaça o lote para corrigi-la.")

    ids = [l["mov_id"] for l in linhas if l.get("mov_id")]
    if len(ids) != len(set(ids)):
        raise LancamentoInvalido("A mesma movimentação aparece em duas linhas.")
    de_fora = [i for i in ids if i not in grupo]
    soltas = {
        m.id: m for m in Movimentacao.objects.select_for_update().filter(
            id__in=de_fora, fundo=fundo, data=data, partida__isnull=True, lote__isnull=True
        )
    }
    if len(soltas) != len(de_fora):
        raise LancamentoInvalido(
            "Só é possível vincular movimentações manuais, ainda sem lançamento, deste fundo e desta data."
        )

    # Datas fechadas: a nova e a de todas as linhas que serão alteradas ou apagadas
    fechamento = data_fechamento(fundo)
    _checar_fechamento(fechamento, data)
    for m in grupo.values():
        _checar_fechamento(fechamento, m.data)

    bases = dict(SaldoInicial.objects.filter(fundo=fundo).values_list("conta_id", "data_base"))
    erros: dict[int, str] = {}
    for i, linha in enumerate(linhas):
        try:
            validar_lancamento(linha["conta"], data, linha["valor"], fechamento, bases.get(linha["conta"].id))
        except ValidationError as exc:
            erros[i] = exc.messages[0]
    if erros:
        raise LancamentoInvalido(erros[min(erros)], erros)
    if diferenca(linhas) != 0:
        raise LancamentoInvalido("O lançamento não fecha: o total de débitos precisa ser igual ao de créditos.")

    partida = (mov_base.partida if mov_base else None) or uuid.uuid4()
    existentes = {**grupo, **soltas}
    datas = {data} | {m.data for m in existentes.values()}
    gravadas = []
    for linha in linhas:
        mov = existentes.get(linha.get("mov_id"))
        solta = mov is not None and mov.id in soltas
        if mov is None:
            mov = Movimentacao(
                fundo=fundo, empresa_id=fundo.empresa_id, origem=Movimentacao.Origem.MANUAL, criado_por=usuario
            )
        mov.conta, mov.data, mov.valor, mov.partida = linha["conta"], data, linha["valor"], partida
        # a movimentação vinculada mantém o próprio texto se o lançamento não trouxer um
        mov.historico = historico[:255] or (mov.historico if solta else "")
        mov.documento = documento[:60] or (mov.documento if solta else "")
        mov.atualizado_por = usuario
        mov.save()
        gravadas.append(mov)

    sobras = set(grupo) - {m.id for m in gravadas}
    if sobras:
        Movimentacao.objects.filter(id__in=sobras).delete()

    garantir_periodos_anuais(fundo, [data.year])
    for d in datas:
        atualizar_periodos_da_data(fundo, d)
    return gravadas


@transaction.atomic
def excluir_lancamento(mov: Movimentacao) -> int:
    """Apaga o lançamento inteiro de `mov` (ou só ela, se solta). Devolve quantas linhas saíram."""
    linhas = linhas_do_lancamento(mov)
    fechamento = data_fechamento(mov.fundo)
    for m in linhas:
        _checar_fechamento(fechamento, m.data)
    fundo, datas = mov.fundo, {m.data for m in linhas}
    Movimentacao.objects.filter(id__in=[m.id for m in linhas]).delete()
    for d in datas:
        atualizar_periodos_da_data(fundo, d)
    return len(linhas)


def _desbalanceadas(qs, campo_data: str) -> list[tuple[date, Decimal]]:
    dif = Sum(
        Case(
            When(conta__natureza=Conta.Natureza.ATIVO, then=F("valor")),
            default=-F("valor"),
            output_field=DecimalField(max_digits=20, decimal_places=2),
        )
    )
    linhas = qs.values(campo_data).annotate(dif=dif).order_by(campo_data)
    return [(l[campo_data], l["dif"]) for l in linhas if l["dif"]]


def datas_desbalanceadas(fundo: Fundo) -> list[tuple[date, Decimal]]:
    """Datas em que débitos e créditos das movimentações não batem: [(data, débitos − créditos)]."""
    return _desbalanceadas(Movimentacao.objects.filter(fundo=fundo), "data")


def saldos_desbalanceados(fundo: Fundo) -> list[tuple[date, Decimal]]:
    """O mesmo para os saldos iniciais, por data-base."""
    return _desbalanceadas(SaldoInicial.objects.filter(fundo=fundo), "data_base")
