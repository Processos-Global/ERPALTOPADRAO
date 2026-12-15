(() => {
  'use strict';

  const moeda = centavos => {
    const sinal = centavos < 0n ? '-' : '';
    const valor = centavos < 0n ? -centavos : centavos;
    return `${sinal}R$ ${(valor / 100n).toLocaleString('pt-BR')},${String(valor % 100n).padStart(2, '0')}`;
  };
  // Valores monetários são somados em centavos inteiros, sem ponto flutuante.
  const centavos = texto => {
    let valor = String(texto ?? '').replace(/[R$\s]/g, '');
    if (valor.includes(',')) valor = valor.replace(/\./g, '').replace(',', '.');
    const partes = /^(-?)(\d*)(?:\.(\d*))?$/.exec(valor);
    if (!partes || !(partes[2] || partes[3])) return null;
    const total = BigInt(partes[2] || '0') * 100n + BigInt((partes[3] || '').padEnd(2, '0').slice(0, 2));
    return partes[1] ? -total : total;
  };
  const dataBr = iso => iso ? iso.split('-').reverse().join('/') : '';

  /* ---------------------------------------------------------- menus e diálogos */
  document.addEventListener('pointerdown', evento => {
    document.querySelectorAll('details.fin-menu[open], details.fin-obras[open]').forEach(menu => {
      if (!menu.contains(evento.target)) menu.open = false;
    });
  });
  document.addEventListener('keydown', evento => {
    if (evento.key !== 'Escape') return;
    document.querySelectorAll('details.fin-menu[open], details.fin-obras[open]').forEach(menu => {
      menu.open = false;
      menu.querySelector('summary').focus();
    });
  });
  document.addEventListener('click', evento => {
    const abrir = evento.target.closest('[data-abrir-dialogo]');
    if (abrir) {
      const dialogo = document.getElementById(abrir.dataset.abrirDialogo);
      abrir.closest('details.fin-menu')?.removeAttribute('open');
      dialogo.dispatchEvent(new CustomEvent('fin:abrir', { detail: abrir }));
      dialogo.showModal();
      return;
    }
    if (evento.target.closest('[data-fechar-dialogo]')) evento.target.closest('dialog').close();
    else if (evento.target.matches?.('dialog.fin-dialogo')) evento.target.close();
  });

  /* ---------------------------------------------------------- visualização de documentos */
  const visor = document.getElementById('fin-visor');
  if (visor) {
    const area = visor.querySelector('[data-visor-conteudo]');
    document.addEventListener('click', evento => {
      const link = evento.target.closest('a[data-documento]');
      if (!link || evento.ctrlKey || evento.metaKey || evento.shiftKey) return;
      const nome = link.dataset.documento;
      const imagem = /\.(png|jpe?g)$/i.test(nome);
      if (!imagem && !/\.(pdf|xml)$/i.test(nome)) return; // formatos de escritório abrem em nova aba
      evento.preventDefault();
      visor.querySelector('h2').textContent = nome;
      visor.querySelector('[data-visor-link]').href = link.href;
      const elemento = document.createElement(imagem ? 'img' : 'iframe');
      elemento[imagem ? 'alt' : 'title'] = nome;
      elemento.src = link.href;
      area.replaceChildren(elemento);
      visor.showModal();
    });
    visor.addEventListener('close', () => area.replaceChildren());
  }

  /* ---------------------------------------------------------- filtros */
  document.querySelectorAll('[data-periodo]').forEach(seletor => seletor.addEventListener('change', () => {
    seletor.form.querySelectorAll('[data-periodo-campo]').forEach(campo => {
      campo.hidden = campo.dataset.periodoCampo !== seletor.value;
      campo.querySelector('input').disabled = campo.hidden;
    });
  }));

  document.querySelectorAll('details.fin-obras').forEach(filtro => {
    const opcoes = [...filtro.querySelectorAll('input[type="checkbox"]')];
    const resumo = filtro.querySelector('[data-obras-resumo]');
    const busca = filtro.querySelector('input[type="search"]');
    const atualizar = () => {
      const marcadas = opcoes.filter(opcao => opcao.checked);
      resumo.textContent = !marcadas.length ? 'Todas as obras'
        : marcadas.length === 1 ? marcadas[0].nextElementSibling.textContent : `${marcadas.length} obras`;
    };
    filtro.addEventListener('change', atualizar);
    busca?.addEventListener('input', () => {
      const termo = busca.value.trim().toLocaleLowerCase('pt-BR');
      opcoes.forEach(opcao => {
        opcao.closest('label').hidden = !opcao.nextElementSibling.textContent.toLocaleLowerCase('pt-BR').includes(termo);
      });
    });
    atualizar();
  });

  /* ---------------------------------------------------------- seleção de contas */
  document.querySelectorAll('[data-selecao]').forEach(area => {
    const todos = area.querySelector('[data-selecionar-todos]');
    const itens = [...area.querySelectorAll('[data-item]')].filter(item => !item.disabled);
    const escopo = seletor => document.querySelectorAll(`${seletor}[data-de="${area.id}"], #${area.id} ${seletor}`);
    const escrever = (nome, texto) => escopo(`[data-saida="${nome}"]`).forEach(saida => { saida.textContent = texto; });

    function atualizar() {
      const marcados = itens.filter(item => item.checked);
      const distintos = campo => new Set(marcados.map(item => item.dataset[campo]).filter(Boolean)).size;
      const datas = marcados.map(item => item.dataset.vencimento).filter(Boolean).sort();
      const semDocumento = marcados.filter(item => item.dataset.documento === '0').length;
      escrever('quantidade', String(marcados.length));
      escrever('total', moeda(marcados.reduce((soma, item) => soma + (centavos(item.dataset.valor) ?? 0n), 0n)));
      escrever('obras', String(distintos('obra')));
      escrever('fornecedores', String(distintos('fornecedor')));
      escrever('periodo', !datas.length ? '—' : datas[0] === datas.at(-1) ? dataBr(datas[0]) : `${dataBr(datas[0])} a ${dataBr(datas.at(-1))}`);
      escrever('documentos', !marcados.length ? '—' : semDocumento ? `${semDocumento} sem documento` : 'Completos');
      escopo('[data-exige-selecao]').forEach(botao => { botao.disabled = !marcados.length; });
      escopo('[data-lista-selecionada]').forEach(lista => lista.replaceChildren(...marcados.map(item => {
        const linha = document.createElement('li');
        const nome = document.createElement('span');
        const detalhe = document.createElement('small');
        const valor = document.createElement('span');
        nome.textContent = item.dataset.nome;
        detalhe.textContent = item.dataset.detalhe;
        valor.textContent = moeda(centavos(item.dataset.valor) ?? 0n);
        nome.append(detalhe);
        linha.append(nome, valor);
        return linha;
      })));
      if (todos) {
        todos.checked = marcados.length > 0 && marcados.length === itens.length;
        todos.indeterminate = marcados.length > 0 && !todos.checked;
        todos.disabled = !itens.length;
      }
    }
    todos?.addEventListener('change', () => {
      itens.forEach(item => { item.checked = todos.checked; });
      atualizar();
    });
    itens.forEach(item => item.addEventListener('change', atualizar));
    window.addEventListener('pageshow', atualizar);
    atualizar();
  });

  /* Confirmação de decisões em lote: o mesmo diálogo atende aprovar, reprovar e corrigir. */
  const decisao = document.getElementById('fin-decisao');
  decisao?.addEventListener('fin:abrir', ({ detail: botao }) => {
    const aprovar = botao.value === 'APROVADO';
    decisao.querySelector('h2').textContent = botao.dataset.titulo;
    decisao.querySelector('[data-explicacao]').textContent = botao.dataset.explicacao;
    const observacao = decisao.querySelector('textarea');
    observacao.required = !aprovar;
    decisao.querySelector('[data-rotulo-observacao]').textContent = aprovar ? 'Observação (opcional)' : 'Justificativa';
    const confirmar = decisao.querySelector('[data-confirmar]');
    confirmar.value = botao.value;
    confirmar.textContent = botao.dataset.titulo;
    confirmar.classList.toggle('fin-btn--primary', aprovar);
    confirmar.classList.toggle('fin-btn--danger', !aprovar);
  });

  /* Malote: revisão da seleção antes da confirmação. */
  const malote = document.getElementById('malote-form');
  if (malote) {
    const dialogo = document.getElementById('malote-confirmacao');
    malote.querySelector('[data-revisar-malote]')?.addEventListener('click', () => {
      dialogo.showModal();
    });
    malote.addEventListener('submit', () => {
      dialogo.close();
      // A resposta é um arquivo: a página continua aberta e precisa ser atualizada.
      const emitido = document.getElementById('malote-emitido');
      emitido.hidden = false;
      emitido.scrollIntoView({ block: 'center' });
      setTimeout(() => malote.querySelectorAll('button, [data-item], [data-selecionar-todos]').forEach(campo => { campo.disabled = true; }));
    });
  }

  /* ---------------------------------------------------------- conferência */
  const conferencia = document.getElementById('conferencia-form');
  if (conferencia) {
    const campo = nome => conferencia.elements.namedItem(nome);
    const saida = document.querySelector('[data-valor-a-pagar]');
    const diferenca = document.querySelector('[data-diferenca]');
    const motivo = document.querySelector('[data-motivo-ajuste]');
    const monetarios = ['valor_original', 'desconto', 'juros', 'multa', 'outros_acrescimos'];
    const inicial = new Map(monetarios.map(nome => [nome, centavos(campo(nome).value) ?? 0n]));
    const contratado = centavos(conferencia.dataset.contratado);
    let alterado = conferencia.dataset.comErros === '1';

    const calcular = () => {
      const valor = nome => centavos(campo(nome).value) ?? 0n;
      const total = valor('valor_original') - valor('desconto') + valor('juros') + valor('multa') + valor('outros_acrescimos');
      saida.textContent = moeda(total > 0n ? total : 0n);
      if (diferenca && contratado !== null) {
        const ajuste = total - contratado;
        diferenca.textContent = ajuste === 0n ? 'Igual ao contratado' : `${ajuste > 0n ? '+' : ''}${moeda(ajuste)} em relação ao contratado`;
      }
      motivo.hidden = !conferencia.dataset.comErros && monetarios.every(nome => valor(nome) === inicial.get(nome));
    };
    const marcar = () => {
      alterado = true;
      document.querySelectorAll('[data-exige-salvo]').forEach(botao => {
        botao.disabled = true;
        botao.title = 'Salve a conferência antes de continuar.';
      });
    };
    const aoEditar = evento => {
      if (evento.target.form !== conferencia || evento.target.type === 'search') return;
      marcar();
      calcular();
    };
    document.addEventListener('input', aoEditar);
    document.addEventListener('change', aoEditar);
    if (alterado) marcar();
    conferencia.addEventListener('submit', () => { alterado = false; });
    window.addEventListener('beforeunload', evento => { if (alterado && !conferencia.dataset.comErros) evento.preventDefault(); });
    calcular();
  }

  const editor = document.getElementById('parcelamento-form');
  if (editor) {
    const linhas = editor.querySelector('[data-linhas]');
    const total = centavos(editor.dataset.total);
    const somar = () => [...linhas.querySelectorAll('[name="parcela_valor"]')].reduce((soma, item) => soma + (centavos(item.value) ?? 0n), 0n);
    const atualizar = () => {
      [...linhas.children].forEach((linha, indice) => { linha.firstElementChild.textContent = indice + 1; });
      const falta = total - somar();
      editor.querySelector('[data-restante]').textContent = falta === 0n ? 'A soma corresponde ao total contratado.'
        : falta > 0n ? `Faltam ${moeda(falta)} para o total contratado.` : `A soma excede o total contratado em ${moeda(-falta)}.`;
      editor.querySelector('[data-confirmar]').disabled = falta !== 0n;
    };
    const dividir = () => {
      const quantidade = BigInt(linhas.children.length);
      const base = total / quantidade;
      [...linhas.querySelectorAll('[name="parcela_valor"]')].forEach((item, indice) => {
        const valor = BigInt(indice) === quantidade - 1n ? total - base * (quantidade - 1n) : base;
        item.value = `${valor / 100n},${String(valor % 100n).padStart(2, '0')}`;
      });
    };
    editor.querySelector('[data-adicionar]').addEventListener('click', () => {
      if (linhas.children.length >= 60) return;
      const nova = linhas.firstElementChild.cloneNode(true);
      nova.querySelectorAll('input').forEach(item => { item.value = ''; });
      linhas.append(nova);
      dividir();
      atualizar();
      nova.querySelector('input').focus();
    });
    linhas.addEventListener('click', evento => {
      if (!evento.target.closest('[data-remover]') || linhas.children.length === 1) return;
      evento.target.closest('[data-linha]').remove();
      dividir();
      atualizar();
    });
    linhas.addEventListener('input', atualizar);
    atualizar();
  }

  /* ---------------------------------------------------------- navegação da conta */
  const ancoras = [...document.querySelectorAll('.fin-ancoras a')];
  if (ancoras.length && 'IntersectionObserver' in window) {
    const secoes = ancoras.map(link => document.getElementById(link.hash.slice(1))).filter(Boolean);
    const visiveis = new Set();
    const observador = new IntersectionObserver(entradas => {
      entradas.forEach(entrada => visiveis[entrada.isIntersecting ? 'add' : 'delete'](entrada.target));
      const atual = secoes.find(secao => visiveis.has(secao));
      if (atual) ancoras.forEach(link => link.classList.toggle('is-active', link.hash === `#${atual.id}`));
    }, { rootMargin: '-120px 0px -45% 0px' });
    secoes.forEach(secao => observador.observe(secao));
  }

  document.addEventListener('submit', evento => {
    const pergunta = evento.submitter?.dataset.confirmar || evento.target.dataset.confirmar;
    if (pergunta && !window.confirm(pergunta)) evento.preventDefault();
  });
})();
