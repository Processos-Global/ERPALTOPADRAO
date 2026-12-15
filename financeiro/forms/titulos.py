from copy import copy
from hashlib import sha256
from json import dumps
from uuid import UUID, uuid4

from django import forms
from django.core import signing
from django.core.exceptions import ValidationError
from django.db.models import Q

from core.validators import validar_documento_upload
from cadastros.models import Material
from financeiro.models import Pagamento, PrevisaoFinanceira, TituloPagar
from .cadastros import ERPModelForm


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    def clean(self, data, initial=None):
        single_clean = super().clean
        if not data:
            return []
        arquivos = data if isinstance(data, (list, tuple)) else [data]
        return [single_clean(arquivo, initial) for arquivo in arquivos]


class CatalogoOptions:
    def optgroups(self, name, value, attrs=None):
        # Limita a renderização sem restringir o queryset usado para validar o POST.
        originais = self.choices
        selecionados = [
            int(item) for item in value
            if item and item.isascii() and item.isdecimal() and len(item) <= 19 and int(item) <= 2**63 - 1
        ]
        escolhas = copy(originais)
        escolhas.queryset = originais.queryset.filter(pk__in=selecionados)
        self.choices = escolhas
        try:
            return super().optgroups(name, value, attrs)
        finally:
            self.choices = originais


class CatalogoSelect(CatalogoOptions, forms.Select):
    pass


class CatalogoSelectMultiple(CatalogoOptions, forms.SelectMultiple):
    pass


class TituloPagarForm(ERPModelForm):
    """Formulário enxuto para solicitação avulsa e manutenção de contas."""

    tipo_pagamento = forms.ChoiceField(
        choices=(("OUTRO", "Outro pagamento"), ("MATERIAL", "Materiais"), ("SERVICO", "Serviços"), ("REEMBOLSO", "Reembolso")),
        initial="OUTRO",
        label="Classificação",
    )
    materiais = forms.ModelMultipleChoiceField(
        queryset=Material.objects.select_related("unidade"),
        required=False,
        label="Materiais",
        widget=CatalogoSelectMultiple(attrs={"data-fin-catalogo": "material", "data-no-search": ""}),
    )
    quantidade_parcelas = forms.IntegerField(
        min_value=1,
        max_value=60,
        initial=1,
        required=False,
        label="Quantidade de parcelas",
        help_text="Use 1 para pagamento único. Em lançamento manual, o valor será dividido igualmente.",
    )
    intervalo_dias = forms.IntegerField(
        min_value=1,
        max_value=365,
        initial=30,
        required=False,
        label="Intervalo entre parcelas (dias)",
        help_text="Aplicado a partir do primeiro vencimento.",
    )

    anexos = MultipleFileField(
        required=False,
        label="Anexos",
        widget=MultipleFileInput(attrs={"multiple": True}),
        help_text="Você pode selecionar vários documentos de uma só vez.",
    )

    class Meta:
        model = TituloPagar
        fields = (
            "obra",
            "fornecedor",
            "beneficiario_nome",
            "beneficiario_documento",
            "beneficiario_banco",
            "beneficiario_agencia",
            "beneficiario_conta_corrente",
            "beneficiario_operacao",
            "beneficiario_pix",
            "beneficiario_titular",
            "plano_financeiro",
            "materiais",
            "descricao",
            "especificacao_pagamento",
            "documento_numero",
            "meio_pagamento",
            "anexos",
            "data_emissao",
            "competencia",
            "vencimento",
            "condicao_pagamento",
            "valor_original",
            "desconto",
            "juros",
            "multa",
            "outros_acrescimos",
            "observacao",
        )
        widgets = {
            "obra": CatalogoSelect(attrs={"data-fin-catalogo": "obra", "data-no-search": ""}),
            "fornecedor": CatalogoSelect(attrs={"data-fin-catalogo": "fornecedor", "data-no-search": ""}),
            "plano_financeiro": CatalogoSelect(attrs={"data-fin-catalogo": "apropriacao", "data-no-search": ""}),
            "data_emissao": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "competencia": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "vencimento": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "especificacao_pagamento": forms.Textarea(attrs={"rows": 3, "placeholder": "Descreva o serviço, taxa ou outro pagamento."}),
            "observacao": forms.Textarea(attrs={"rows": 3}),
        }
        labels = {
            "fornecedor": "Fornecedor cadastrado",
            "beneficiario_nome": "Beneficiário / favorecido",
            "beneficiario_documento": "CPF / CNPJ do beneficiário",
            "beneficiario_banco": "Banco",
            "beneficiario_agencia": "Agência",
            "beneficiario_conta_corrente": "Conta corrente",
            "beneficiario_operacao": "Operação",
            "beneficiario_pix": "PIX",
            "beneficiario_titular": "Titular",
            "plano_financeiro": "Apropriação financeira",
            "descricao": "Descrição do pagamento",
            "especificacao_pagamento": "O que está sendo pago",
            "especificacao_pagamento": "O que está sendo pago",
            "documento_numero": "Documento / NF",
            "meio_pagamento": "Forma de pagamento",
            "data_emissao": "Emissão do documento",
            "competencia": "Competência",
            "condicao_pagamento": "Condição de pagamento",
            "valor_original": "Valor bruto",
            "desconto": "Desconto",
            "juros": "Juros",
            "multa": "Multa",
            "outros_acrescimos": "Outros acréscimos",
            "observacao": "Observação",
        }

    def __init__(self, *args, titulo_integrado=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.titulo_integrado = titulo_integrado
        self.fields["fornecedor"].empty_label = "Selecione o beneficiário / fornecedor"
        self.fields["obra"].empty_label = "Selecione a obra"
        self.fields["plano_financeiro"].empty_label = "Selecione a apropriação"
        apropriacoes_qs = self.fields["plano_financeiro"].queryset
        filtro_apropriacao = Q(ativo=True, pai__isnull=False)
        # Na edição, mantém disponível a apropriação já gravada mesmo que ela
        # tenha sido posteriormente inativada. Assim o select nunca aparece
        # vazio nem troca o valor existente apenas por abrir a tela.
        if self.instance and self.instance.pk and self.instance.plano_financeiro_id:
            filtro_apropriacao |= Q(pk=self.instance.plano_financeiro_id)
        self.fields["plano_financeiro"].queryset = (
            apropriacoes_qs.filter(filtro_apropriacao)
            .select_related("pai").distinct().order_by("pai__codigo", "codigo", "nome")
        )
        self.fields["obra"].required = True
        self.fields["vencimento"].required = True
        self.fields["meio_pagamento"].required = True  # o malote usa a forma aprovada e não a define
        self.fields["plano_financeiro"].required = True
        self.fields["descricao"].required = False
        self.fields["especificacao_pagamento"].required = False
        self.fields["beneficiario_nome"].required = False

        if self.instance and self.instance.pk and self.instance.classificacao:
            self.fields["tipo_pagamento"].initial = self.instance.classificacao
        elif self.instance and self.instance.pk and self.instance.materiais.exists():
            self.fields["tipo_pagamento"].initial = "MATERIAL"
        elif self.instance and self.instance.pk and (self.instance.descricao or "").strip().upper() == "REEMBOLSO":
            self.fields["tipo_pagamento"].initial = "REEMBOLSO"
        else:
            self.fields["tipo_pagamento"].initial = "OUTRO"

        if not (titulo_integrado and titulo_integrado.integrada):
            self.fields["fornecedor"].required = True
            self.fields["beneficiario_nome"].widget = forms.HiddenInput()

        if self.instance and self.instance.pk:
            self.fields["quantidade_parcelas"].widget = forms.HiddenInput()
            self.fields["intervalo_dias"].widget = forms.HiddenInput()

        for field in self.fields.values():
            cls = field.widget.attrs.get("class", "")
            field.widget.attrs["class"] = (cls + " fin-control").strip()

        if titulo_integrado and titulo_integrado.integrada:
            # Dados estruturais vindos da origem não podem ser trocados no Financeiro.
            # Vencimento e apropriação permanecem editáveis para completar a solicitação.
            for campo in (
                "fornecedor", "beneficiario_nome", "beneficiario_documento",
                "beneficiario_banco", "beneficiario_agencia", "beneficiario_conta_corrente",
                "beneficiario_operacao", "beneficiario_pix", "beneficiario_titular",
                "valor_original", "condicao_pagamento", "competencia", "data_emissao",
            ):
                self.fields[campo].disabled = True
            self.fields["tipo_pagamento"].widget = forms.HiddenInput()
            self.fields["materiais"].widget = forms.HiddenInput()

    def clean_anexos(self):
        arquivos = self.cleaned_data.get("anexos") or []
        return [validar_documento_upload(arquivo) for arquivo in arquivos]

    def clean(self):
        cleaned = super().clean()
        fornecedor = cleaned.get("fornecedor")
        beneficiario = (cleaned.get("beneficiario_nome") or "").strip()
        if not self.titulo_integrado or not self.titulo_integrado.integrada:
            if not fornecedor:
                raise ValidationError("Selecione um beneficiário / fornecedor cadastrado.")
        elif not fornecedor and not beneficiario:
            raise ValidationError("A conta integrada precisa possuir um beneficiário identificado na origem.")
        # Nos lançamentos manuais o fornecedor cadastrado é a fonte do nome;
        # o campo beneficiario_nome fica oculto e pode conter o valor anterior.
        if fornecedor and (not self.titulo_integrado or not self.titulo_integrado.integrada):
            cleaned["beneficiario_nome"] = getattr(fornecedor, "nome_exibicao", None) or str(fornecedor)
            if self.instance and self.instance.pk and self.instance.fornecedor_id != fornecedor.pk:
                cleaned["beneficiario_documento"] = (getattr(fornecedor, "documento", "") or "").strip()
        elif fornecedor and not beneficiario:
            cleaned["beneficiario_nome"] = getattr(fornecedor, "nome_exibicao", None) or str(fornecedor)
        if fornecedor and not (cleaned.get("beneficiario_documento") or "").strip():
            cleaned["beneficiario_documento"] = (getattr(fornecedor, "documento", "") or "").strip()

        if not self.titulo_integrado or not self.titulo_integrado.integrada:
            tipo = cleaned.get("tipo_pagamento") or "OUTRO"
            materiais = cleaned.get("materiais")
            if tipo == "MATERIAL":
                if not materiais:
                    self.add_error("materiais", "Selecione ao menos um material.")
                else:
                    nomes = [str(material).strip() for material in materiais]
                    cleaned["descricao"] = "MATERIAIS"
                    cleaned["especificacao_pagamento"] = "\n".join(nomes)
            elif tipo == "REEMBOLSO":
                especificacao = (cleaned.get("especificacao_pagamento") or "").strip()
                cleaned["descricao"] = "REEMBOLSO"
                if not especificacao:
                    self.add_error("especificacao_pagamento", "Informe o que está sendo reembolsado.")
                cleaned["materiais"] = Material.objects.none()
            else:
                descricao = (cleaned.get("descricao") or "").strip()
                especificacao = (cleaned.get("especificacao_pagamento") or "").strip()
                if not descricao:
                    self.add_error("descricao", "Informe a descrição do pagamento.")
                else:
                    cleaned["descricao"] = descricao.upper()
                if not especificacao:
                    self.add_error("especificacao_pagamento", "Informe o que está sendo pago.")
                cleaned["materiais"] = Material.objects.none()

        quantidade = cleaned.get("quantidade_parcelas") or 1
        if quantidade > 1 and not cleaned.get("intervalo_dias"):
            raise ValidationError("Informe o intervalo entre as parcelas.")
        return cleaned


class SolicitacaoAvulsaForm(TituloPagarForm):
    chave_idempotencia = forms.CharField(max_length=256, widget=forms.HiddenInput)
    _assinador = signing.Signer(salt="financeiro.solicitacao_avulsa")

    def __init__(self, *args, usuario, **kwargs):
        super().__init__(*args, **kwargs)
        self.usuario = usuario
        if not self.is_bound:
            self.initial["chave_idempotencia"] = self._assinador.sign_object([usuario.pk, uuid4().hex])

    def chave_da_tentativa(self):
        try:
            campo = self["chave_idempotencia"]
            chave_assinada = campo.field.clean(campo.data)
            usuario_id, chave = self._assinador.unsign_object(chave_assinada)
            if usuario_id == self.usuario.pk:
                return UUID(hex=chave)
        except (signing.BadSignature, ValidationError, ValueError, TypeError):
            pass
        raise ValidationError("Tentativa inválida. Abra uma nova solicitação e envie novamente.")

    def impressao_da_tentativa(self):
        # Os valores enviados são estáveis mesmo se um cadastro usado no formulário mudar.
        campos = {
            nome: valores for nome, valores in self.data.lists()
            if nome not in {self.add_prefix("chave_idempotencia"), "csrfmiddlewaretoken"}
        }
        anexos = []
        for arquivo in self.files.getlist(self.add_prefix("anexos")):
            try:
                validar_documento_upload(arquivo)
            except ValidationError as erro:
                raise ValidationError({"anexos": erro}) from erro
            conteudo = sha256()
            for bloco in arquivo.chunks():
                conteudo.update(bloco)
            arquivo.seek(0)
            anexos.append((arquivo.name, arquivo.content_type, conteudo.hexdigest()))
        carga = dumps({"campos": campos, "anexos": anexos}, sort_keys=True, ensure_ascii=False)
        return sha256(carga.encode("utf-8")).hexdigest()


class PrevisaoFinanceiraForm(ERPModelForm):
    class Meta:
        model = PrevisaoFinanceira
        fields = (
            "descricao",
            "obra",
            "fornecedor",
            "plano_financeiro",
            "data_prevista",
            "valor_previsto",
            "observacao",
        )
        labels = {"descricao": "Descrição", "plano_financeiro": "Apropriação financeira", "observacao": "Observação"}
        widgets = {
            "data_prevista": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "especificacao_pagamento": forms.Textarea(attrs={"rows": 3, "placeholder": "Descreva o serviço, taxa ou outro pagamento."}),
            "observacao": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["obra"].required = True
        self.fields["data_prevista"].required = True
        for field in self.fields.values():
            cls = field.widget.attrs.get("class", "")
            field.widget.attrs["class"] = (cls + " fin-control").strip()


class PagamentoForm(forms.Form):
    pago = forms.BooleanField(
        required=False,
        label="Pago",
        help_text="Marque esta opção somente quando o pagamento já tiver sido realizado.",
        widget=forms.CheckboxInput(attrs={"class": "fin-check"}),
    )
