from django import forms

from core.validators import validar_documento_upload
from financeiro.models import AnexoTituloPagar, PlanoFinanceiro, TituloPagar
from financeiro.services.conferencia import CAMPOS_CONFERENCIA

from .cadastros import ERPModelForm
from .titulos import CatalogoSelect, MultipleFileField, MultipleFileInput


class ConferenciaForm(ERPModelForm):
    """Dados financeiros da conta. Os valores comerciais são apenas consultados."""

    motivo_ajuste = forms.CharField(
        required=False, max_length=500, label="Motivo do ajuste de valor",
        help_text="Obrigatório quando o valor a pagar é alterado.",
    )

    class Meta:
        model = TituloPagar
        fields = CAMPOS_CONFERENCIA
        widgets = {
            "plano_financeiro": CatalogoSelect(attrs={"data-fin-catalogo": "apropriacao", "data-no-search": ""}),
            **{campo: forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}) for campo in ("vencimento", "data_emissao", "competencia")},
            "observacao": forms.Textarea(attrs={"rows": 3}),
        }
        labels = {
            "valor_original": "Valor da parcela", "desconto": "Desconto financeiro", "outros_acrescimos": "Outros acréscimos",
            "data_emissao": "Emissão do documento", "competencia": "Competência", "plano_financeiro": "Apropriação financeira",
            "documento_numero": "Número da NF ou documento", "meio_pagamento": "Forma de pagamento", "observacao": "Observações",
            "beneficiario_nome": "Beneficiário", "beneficiario_documento": "CNPJ / CPF", "beneficiario_banco": "Banco",
            "beneficiario_agencia": "Agência", "beneficiario_conta_corrente": "Conta corrente",
            "beneficiario_operacao": "Operação", "beneficiario_pix": "Chave PIX", "beneficiario_titular": "Titular",
        }

    def __init__(self, *args, somente_leitura=False, **kwargs):
        super().__init__(*args, **kwargs)
        apropriacoes = PlanoFinanceiro.objects.filter(ativo=True, pai__isnull=False)
        if self.instance.plano_financeiro_id:
            apropriacoes |= PlanoFinanceiro.objects.filter(pk=self.instance.plano_financeiro_id)
        self.fields["plano_financeiro"].queryset = apropriacoes.select_related("pai")
        self.fields["plano_financeiro"].empty_label = "Selecione a apropriação"
        for campo in ("valor_original", "desconto", "juros", "multa", "outros_acrescimos"):
            self.fields[campo].min_value = 0
            self.fields[campo].widget.attrs.update({"min": "0", "step": "0.01", "inputmode": "decimal"})
        for field in self.fields.values():
            field.widget.attrs["class"] = f"{field.widget.attrs.get('class', '')} fin-control".strip()
            field.disabled = somente_leitura

    def clean(self):
        dados = super().clean()
        for campo in ("desconto", "juros", "multa", "outros_acrescimos"):
            if campo in dados and dados[campo] is None:
                dados[campo] = 0
            if (dados.get(campo) or 0) < 0:
                self.add_error(campo, "Informe um valor maior ou igual a zero.")
        return dados


class AnexosConferenciaForm(forms.Form):
    tipo = forms.ChoiceField(choices=AnexoTituloPagar.Tipo.choices, label="Tipo de documento")
    arquivos = MultipleFileField(label="Arquivos", widget=MultipleFileInput(attrs={"multiple": True}))
    compartilhar = forms.BooleanField(required=False, label="Usar também nas demais parcelas deste pedido")

    def clean_arquivos(self):
        return [validar_documento_upload(arquivo) for arquivo in self.cleaned_data["arquivos"]]
