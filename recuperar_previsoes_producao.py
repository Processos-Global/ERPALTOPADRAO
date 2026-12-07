"""Recuperação pontual de cinco recebimentos identificados no diagnóstico de 01/12/2026.
Padrão: somente leitura. Exclusivo para o fluxo anterior à migration 0018.
Não corrige documentos, valores, estoque, frete ou parcelas contratuais.
"""
import argparse
import os
from decimal import Decimal

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
import django

django.setup()

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.db.models import Q
from django.db.migrations.recorder import MigrationRecorder
from compras.models import PedidoCompra, RecebimentoPedido
from financeiro.models import TituloPagar, LiberacaoFinanceiraPedido, Pagamento
from financeiro.services.solicitacoes_recebimentos import (
    _conferir_recebimento, _fluxo_condicional, gerar_solicitacao_pendente,
    registrar_solicitacao_recebimento,
)
from financeiro.services.titulos import atualizar_titulo
from financeiro.services.aprovacoes import enviar_para_aprovacao
from financeiro.services.auditoria import registrar_evento
from financeiro.services.permissoes import possui_acao_financeiro

# id do título legado: (pedido, recebimento, liberação esperada, valor, NF)
CASOS = {
    411: (188, 167, None, '946.60', '3166991'),
    507: (220, 195, 19, '1554.00', '133524'),
    512: (221, 198, 22, '1294.56', '32169'),
    514: (223, 201, 25, '757.64', '284'),
    515: (224, 200, 24, '768.07', '280'),
}

class Bloqueio(Exception):
    pass


def exigir(condicao, motivo):
    if not condicao:
        raise Bloqueio(motivo)


def conferir_caso(tid, bloqueio=False):
    pid, rid, lid, valor, nf = CASOS[tid]
    valor = Decimal(valor)
    pq = PedidoCompra.objects.all()
    rq = RecebimentoPedido.objects.all()
    lq = LiberacaoFinanceiraPedido.objects.all()
    tq = TituloPagar.objects.all()
    if bloqueio:
        pq, rq, lq, tq = (q.select_for_update() for q in (pq, rq, lq, tq))
    p = pq.get(pk=pid, numero=f'PED-2026-{pid:04d}')
    r = rq.get(pk=rid, pedido_id=pid)
    libs = list(lq.filter(pedido_id=pid).order_by('pk'))
    titulos = list(tq.filter(Q(pedido_id=pid) | Q(recebimento__pedido_id=pid) |
                            Q(previsao_origem__pedido_id=pid)).order_by('pk'))
    exigir(len(titulos) == 1 and titulos[0].pk == tid,
           'O conjunto de títulos do pedido mudou; conciliar antes de recuperar.')
    t = titulos[0]
    exigir(t.numero == f'FIN-2026-{tid:05d}' and t.status == 'PREVISTA' and
           t.referencia_externa == f'COMPRA_PEDIDO:{pid}' and t.origem == 'COMPRA' and
           t.recebimento_id is None and t.ciclo_aprovacao == 0,
           'O título não corresponde mais à previsão legada esperada.')
    exigir(p.status == 'ENTREGUE' and not _fluxo_condicional(p) and
           not p.parcelas_previstas.exists() and p.recebimentos.count() == 1,
           'Pedido não é mais uma compra comum, integral e de parcela única.')
    exigir(t.valor_original == p.valor_total == r.valor_total_nota == valor and
           str(r.numero_nota_fiscal) == nf,
           'Valor ou nota mudou em relação ao diagnóstico.')
    exigir(t.vencimento and t.plano_financeiro_id and not r.vencimento_nota,
           'Vencimento/apropriação ausente ou vencimento da NF já alterado; revisar.')
    exigir(t.fornecedor_id == p.fornecedor_id and t.obra_id == p.obra_id and
           t.fornecedor_id is not None and t.obra_id is not None,
           'Beneficiário ou obra não corresponde ao pedido.')
    exigir(not t.aprovacoes.exists() and not Pagamento.objects.filter(titulo_id=tid).exists() and
           not t.itens_relatorio_pagamento.exists() and
           getattr(t, 'programacao_pagamento', None) is None,
           'Existe histórico de aprovação, pagamento, malote ou programação.')
    exigir(not any((t.desconto, t.juros, t.multa, t.outros_acrescimos)),
           'Existem ajustes financeiros no título; preservar mediante conciliação manual.')
    exigir(not t.arquivo_documento and not t.anexos.exists() and not t.materiais.exists(),
           'O título legado possui documentos adicionais ou materiais; conciliação manual necessária.')
    exigir(not t.documento_numero or str(t.documento_numero) == nf,
           'Documento do título legado difere da NF; revisar antes de substituir.')
    exigir(not t.previsao_origem_id and not t.solicitacao_avulsa_id,
           'Há vínculo adicional no título que exige conciliação.')
    if lid is None:
        exigir(not libs, 'Já existe uma liberação financeira para o pedido.')
        lib = None
    else:
        exigir(len(libs) == 1 and libs[0].pk == lid, 'Conjunto de liberações mudou.')
        lib = libs[0]
        exigir(lib.status == 'PENDENTE' and lib.tipo == 'RECEBIMENTO' and
               lib.recebimento_id == rid and lib.titulo_id is None and
               lib.valor_compensado == 0 and lib.valor == valor and
               not lib.divergencia and not lib.divergencias_comerciais,
               'Liberação não está mais pendente nas condições esperadas.')
    fiscal, comercial, detalhes = _conferir_recebimento(r, p)
    exigir(not fiscal and not comercial and Decimal(detalhes['valor_documentado']) == valor and
           Decimal(detalhes['valor_esperado']) == valor,
           f'Conferência atual não está limpa: {fiscal} / {comercial}.')
    return t, p, r, lib


def recuperar(tid, usuario):
    t, p, r, lib = conferir_caso(tid, bloqueio=True)
    valor = t.valor_original
    dados = {'vencimento': t.vencimento, 'plano_financeiro': t.plano_financeiro}
    for campo in ('beneficiario_nome', 'beneficiario_documento', 'beneficiario_banco',
                  'beneficiario_agencia', 'beneficiario_conta_corrente', 'beneficiario_operacao',
                  'beneficiario_pix', 'beneficiario_titular', 'meio_pagamento', 'observacao',
                  'especificacao_pagamento', 'data_emissao', 'competencia'):
        if getattr(t, campo):
            dados[campo] = getattr(t, campo)
    if lib is None:
        lib = registrar_solicitacao_recebimento(r, usuario=usuario)
    else:
        lib = gerar_solicitacao_pendente(lib, r, p, usuario)
    lib.refresh_from_db()
    t.refresh_from_db()
    exigir(lib.status == 'AUTORIZADA' and lib.valor == valor and lib.valor_compensado == 0 and
           lib.titulo_id and t.status == 'CANCELADO', 'Resultado inesperado da integração; revertendo.')
    novo = TituloPagar.objects.select_for_update().get(pk=lib.titulo_id)
    exigir(novo.pk != t.pk and novo.status == 'PREVISTA' and novo.recebimento_id == r.pk and
           novo.pedido_id == p.pk and novo.valor_original == valor and
           novo.referencia_externa == f'COMPRA_LIBERACAO:{lib.pk}' and
           novo.fornecedor_id == p.fornecedor_id and novo.obra_id == p.obra_id,
           'Novo título não corresponde à obrigação esperada.')
    atualizar_titulo(novo, usuario=usuario, dados=dados,
                     motivo='Dados financeiros preservados da previsão legada na recuperação controlada.')
    novo.refresh_from_db()
    registrar_evento(novo, 'RECUPERACAO_PREVISAO_LEGADA',
                     'Recebimento histórico convertido em solicitação financeira.', usuario,
                     {'titulo_anterior_id': t.pk, 'titulo_anterior_numero': t.numero,
                      'recebimento_id': r.pk, 'liberacao_id': lib.pk})
    registrar_evento(t, 'VINCULO_RECUPERACAO', 'Previsão substituída por solicitação do recebimento.',
                     usuario, {'novo_titulo_id': novo.pk, 'novo_titulo_numero': novo.numero})
    enviar_para_aprovacao(novo, usuario=usuario)
    novo.refresh_from_db()
    exigir(novo.status == 'AGUARDANDO_APROVACAO' and novo.ciclo_aprovacao > 0 and
           novo.vencimento == t.vencimento and novo.plano_financeiro_id == t.plano_financeiro_id and
           novo.valor_original == valor and novo.valor_liquido == valor and
           not Pagamento.objects.filter(titulo_id=novo.pk).exists(),
           'Validação final falhou; revertendo.')
    ativos = TituloPagar.objects.filter(pedido_id=p.pk).exclude(status='CANCELADO')
    exigir(list(ativos.values_list('pk', flat=True)) == [novo.pk],
           'Foi encontrada mais de uma obrigação ativa; revertendo.')
    return t.numero, novo.numero, str(valor)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ids', nargs='+', type=int, choices=list(CASOS), default=list(CASOS))
    parser.add_argument('--aplicar', action='store_true')
    parser.add_argument('--usuario', help='Login do operador autorizado (necessário para aplicar).')
    args = parser.parse_args()
    ids = list(dict.fromkeys(args.ids))
    if connection.vendor != 'mysql':
        raise SystemExit('Abortado: rotina exclusiva para a versão MySQL em produção.')
    if MigrationRecorder(connection).migration_qs.filter(app='financeiro', name__startswith='0018').exists() or hasattr(TituloPagar.Status, 'AGUARDANDO_CONFERENCIA'):
        raise SystemExit('Abortado: a nova versão financeira já está presente. Não use esta rotina.')
    if not MigrationRecorder(connection).migration_qs.filter(app='financeiro', name='0017_solicitacoes_recebimentos').exists():
        raise SystemExit('Abortado: migration 0017 não localizada.')
    print('Banco:', connection.settings_dict['NAME'])
    print('Modo:', 'APLICAÇÃO' if args.aplicar else 'SOMENTE LEITURA')
    bloqueados = []
    for tid in ids:
        try:
            t, p, r, lib = conferir_caso(tid)
            print(f'ELEGÍVEL {t.numero} / {p.numero} / NF {r.numero_nota_fiscal} / R$ {t.valor_original} / vencimento {t.vencimento}')
        except Bloqueio as e:
            bloqueados.append(tid)
            print(f'BLOQUEADO {tid}: {e}')
        except Exception as e:
            bloqueados.append(tid)
            print(f'BLOQUEADO {tid}: {type(e).__name__}: {e}')
    if not args.aplicar:
        print(f'Prévia concluída: {len(ids)-len(bloqueados)} elegíveis, {len(bloqueados)} bloqueados. Nenhum registro alterado.')
        return
    if bloqueados:
        raise SystemExit('Nenhuma alteração: há casos bloqueados na seleção. Revise ou selecione somente os elegíveis com --ids.')
    if not args.usuario:
        raise SystemExit('Informe --usuario com o seu login real.')
    usuario = get_user_model().objects.get(username=args.usuario, is_active=True)
    if not possui_acao_financeiro(usuario, 'EDITAR_TITULOS'):
        raise SystemExit('Operador sem permissão de edição financeira.')
    texto = 'RECUPERAR ' + str(connection.settings_dict['NAME'])
    if input(f'Confirme backup e janela sem edição concorrente. Digite {texto}: ') != texto:
        raise SystemExit('Cancelado. Nenhum registro alterado.')
    resultados = []
    with transaction.atomic():
        for tid in ids:
            resultados.append(recuperar(tid, usuario))
    for antigo, novo, valor in resultados:
        print(f'GRAVADO: {antigo} -> {novo} | R$ {valor} | AGUARDANDO_APROVACAO')
    print('Recuperação concluída. Nenhum pagamento ou aprovação de gestor realizado.')

if __name__ == '__main__':
    main()
