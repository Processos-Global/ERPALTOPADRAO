"""Conciliação no próprio título dos cinco recebimentos diagnosticados em 01/12/2026.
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
from django.utils import timezone
from django.db.migrations.recorder import MigrationRecorder
from compras.models import PedidoCompra, RecebimentoPedido
from financeiro.models import TituloPagar, LiberacaoFinanceiraPedido, Pagamento
from financeiro.services.solicitacoes_recebimentos import (
    _conferir_recebimento, _fluxo_condicional, _parcelar_recebimento, _compensacao,
)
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

ANEXOS = {411: (526, 527), 507: (509, 510), 512: (518, 519),
          514: (511, 512), 515: (496,)}
VENCIMENTOS = {411: '2026-12-14', 507: '2026-12-22', 512: '2026-12-15',
               514: '2026-12-21', 515: '2026-12-19'}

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
    libs = list(lq.filter(Q(pedido_id=pid) | Q(recebimento_id=rid) | Q(titulo_id=tid) | Q(referencia=f"RECEBIMENTO:{rid}")).order_by('pk'))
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
    exigir(str(t.vencimento) == VENCIMENTOS[tid] and t.plano_financeiro_id and not r.vencimento_nota,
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
    anexos = t.anexos.all()
    if bloqueio:
        anexos = anexos.select_for_update()
    anexos = list(anexos.order_by('pk'))
    exigir(tuple(a.pk for a in anexos) == ANEXOS[tid] and all(a.arquivo.name for a in anexos)
           and not t.arquivo_documento and not t.materiais.exists() and t.meio_pagamento == 'BOLETO',
           'Documentos, materiais ou meio de pagamento mudaram desde o diagnóstico.')
    exigir(t.valor_liquido == valor and t.conferencia == 'NAO_CONFERIDO' and not t.cancelado_em,
           'Valor líquido, conferência ou cancelamento inesperado.')
    exigir(not RecebimentoPedido.objects.filter(pedido__fornecedor_id=p.fornecedor_id,
           numero_nota_fiscal=nf).exclude(pk=rid).exists(),
           'Outra nota com mesmo número e fornecedor; requer conciliação documental.')
    exigir(not TituloPagar.objects.filter(fornecedor_id=p.fornecedor_id, documento_numero=nf
           ).exclude(pk=tid).exclude(status='CANCELADO').exists(),
           'Outro título ativo possui o mesmo número de documento e fornecedor.')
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
        exigir(lib.status == 'PENDENTE' and lib.tipo == 'RECEBIMENTO' and lib.pedido_id == pid and
               lib.referencia == f'RECEBIMENTO:{rid}' and not lib.parcela_id and
               lib.recebimento_id == rid and lib.titulo_id is None and
               lib.valor_compensado == 0 and lib.valor == valor and
               not lib.divergencia and not lib.divergencias_comerciais,
               'Liberação não está mais pendente nas condições esperadas.')
    fiscal, comercial, detalhes = _conferir_recebimento(r, p)
    exigir(not fiscal and not comercial and Decimal(detalhes['valor_documentado']) == valor and
           Decimal(detalhes['valor_esperado']) == valor,
           f'Conferência atual não está limpa: {fiscal} / {comercial}.')
    exigir(_compensacao(p, valor) == 0, 'Há compensação de antecipação; conciliação manual.')
    exigir(_parcelar_recebimento(p, r, valor) == [(1, 1, 'Pagamento único', valor, r.vencimento_nota)],
           'Parcelamento não é mais de pagamento único.')
    if lib:
        exigir(not TituloPagar.objects.filter(referencia_externa__startswith=f'COMPRA_LIBERACAO:{lib.pk}:').exists()
               and not TituloPagar.objects.filter(referencia_externa=f'COMPRA_LIBERACAO:{lib.pk}').exists(),
               'Referência financeira já utilizada.')
    return t, p, r, lib


def recuperar(tid, usuario):
    t, p, r, lib = conferir_caso(tid, bloqueio=True)
    valor = t.valor_original
    referencia_antiga = t.referencia_externa
    # Registrar apenas a conciliação da obrigação fiscal; aprovação do gestor permanece pendente.
    fiscal, comercial, detalhes = _conferir_recebimento(r, p)
    exigir(not fiscal and not comercial, 'Conferência mudou durante a operação.')
    anexos_antes = list(t.anexos.order_by('pk').values_list('pk', 'arquivo', 'nome_original', 'enviado_por_id', 'criado_em'))
    historicos_antes = set(t.historico.values_list('pk', flat=True))
    campos_alteraveis = {'recebimento', 'referencia_externa', 'conferencia', 'documento_numero',
                         'parcela_ordem', 'parcela_total', 'parcela_descricao', 'gatilho_pagamento',
                         'especificacao_pagamento', 'status', 'ciclo_aprovacao', 'atualizado_em'}
    preservados = {f.attname: getattr(t, f.attname) for f in t._meta.concrete_fields
                   if f.name not in campos_alteraveis}
    if lib is None:
        lib = LiberacaoFinanceiraPedido.objects.create(
            pedido=p, recebimento=r, referencia=f'RECEBIMENTO:{r.pk}', tipo='RECEBIMENTO', criado_por=usuario)
    nova_referencia = f'COMPRA_LIBERACAO:{lib.pk}'
    exigir(not TituloPagar.objects.filter(Q(referencia_externa=nova_referencia) |
           Q(referencia_externa__startswith=nova_referencia + ':')).exists(), 'Referência já existente.')
    t.recebimento = r
    t.referencia_externa = nova_referencia
    t.conferencia = TituloPagar.Conferencia.CONFERIDO
    t.documento_numero = t.documento_numero or r.numero_nota_fiscal
    t.parcela_ordem = t.parcela_total = 1
    t.parcela_descricao = 'Pagamento único'
    t.gatilho_pagamento = 'Recebimento'
    if not (t.especificacao_pagamento or '').strip():
        t.especificacao_pagamento = '\n'.join(f"{i['descricao']} · {i['quantidade_recebida']} {i['unidade']}" for i in detalhes['itens'])
    t.save(update_fields=['recebimento', 'referencia_externa', 'conferencia', 'documento_numero',
                          'parcela_ordem', 'parcela_total', 'parcela_descricao', 'gatilho_pagamento',
                          'especificacao_pagamento', 'atualizado_em'])
    lib.valor = lib.valor_origem = lib.valor_esperado = valor
    lib.valor_compensado = Decimal('0')
    lib.divergencia = ''
    lib.divergencias_comerciais = []
    lib.status = LiberacaoFinanceiraPedido.Status.AUTORIZADA
    lib.autorizado_em = timezone.now()
    lib.titulo = t
    lib.save(update_fields=['valor', 'valor_origem', 'valor_esperado', 'valor_compensado', 'divergencia',
                            'divergencias_comerciais', 'status', 'autorizado_em', 'titulo'])
    registrar_evento(t, 'RECUPERACAO_PREVISAO_LEGADA',
                     'Previsão legada conciliada com recebimento, preservando o próprio título e os anexos.', usuario,
                     {'referencia_anterior': referencia_antiga, 'referencia_nova': nova_referencia,
                      'recebimento_id': r.pk, 'liberacao_id': lib.pk, 'anexos_preservados': list(ANEXOS[tid]),
                      'conferencia_fiscal': detalhes})
    enviar_para_aprovacao(t, usuario=usuario)
    t.refresh_from_db()
    lib.refresh_from_db()
    exigir(t.status == 'AGUARDANDO_APROVACAO' and t.ciclo_aprovacao == 1 and t.valor_liquido == valor
           and t.recebimento_id == r.pk and t.referencia_externa == nova_referencia
           and lib.titulo_id == t.pk and lib.status == 'AUTORIZADA' and lib.valor == valor
           and not t.aprovacoes.exists() and not Pagamento.objects.filter(titulo_id=t.pk).exists(),
           'Validação do fluxo final falhou.')
    exigir(all(getattr(t, k) == v for k, v in preservados.items()), 'Campo protegido alterado; revertendo.')
    exigir(anexos_antes == list(t.anexos.order_by('pk').values_list('pk', 'arquivo', 'nome_original', 'enviado_por_id', 'criado_em'))
           and historicos_antes.issubset(set(t.historico.values_list('pk', flat=True))), 'Anexos ou histórico alterados.')
    exigir(list(TituloPagar.objects.filter(Q(pedido_id=p.pk) | Q(recebimento__pedido_id=p.pk) |
           Q(previsao_origem__pedido_id=p.pk)).values_list('pk', flat=True)) == [t.pk], 'Conjunto de títulos alterado.')
    return t.numero, t.numero, str(valor)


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
    if connection.settings_dict['NAME'] != 'processosglobal$erpaltopadrao':
        raise SystemExit('Abortado: banco diferente do banco diagnosticado.')
    print('Banco:', connection.settings_dict['NAME'])
    print('Modo:', 'APLICAÇÃO' if args.aplicar else 'SOMENTE LEITURA')
    bloqueados = []
    for tid in ids:
        try:
            t, p, r, lib = conferir_caso(tid)
            print(f'ELEGÍVEL {t.numero} / {p.numero} / NF {r.numero_nota_fiscal} / R$ {t.valor_original} / vencimento {t.vencimento} / {t.anexos.count()} anexos preservados')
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
    if input(f'Confirme backup, conferência dos boletos/NFs e janela sem edição concorrente. Digite {texto}: ') != texto:
        raise SystemExit('Cancelado. Nenhum registro alterado.')
    resultados = []
    with transaction.atomic():
        for tid in ids:
            resultados.append(recuperar(tid, usuario))
    for antigo, novo, valor in resultados:
        print(f'GRAVADO: {antigo} (mesmo ID e número) | R$ {valor} | AGUARDANDO_APROVACAO')
    print('Recuperação concluída. Nenhum pagamento ou aprovação de gestor realizado.')

if __name__ == '__main__':
    main()
