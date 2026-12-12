# Fórmulas do Sistema — Lads Beer

Este documento centraliza **todas as fórmulas/regras de cálculo** do sistema e **onde
elas estão no código**. Ele existe para garantir que qualquer alteração em uma fórmula
seja rastreada em **todas as suas incidências** — pois uma mesma regra costuma aparecer
em vários lugares (backend de venda, fechamento, relatório, dashboard, impressão e
frontend). Ajustar apenas um deles gera inconsistência e **prejuízo financeiro ao cliente**.

> ⚠️ **Regra de ouro (ver AGENTS.md):** antes de alterar qualquer fórmula, localize e
> revise **todas** as ocorrências dela no sistema. Sempre que possível, centralize a
> fórmula em um único helper reutilizado por todos os consumidores.

---

## 1. Preços e margem

Todos os valores monetários são persistidos com 2 casas decimais; custos e taxas,
com 4 casas. O arredondamento canônico é `ROUND_HALF_UP`, centralizado em
`app/services/money_service.py`.

| Fórmula | Código |
|---------|--------|
| Preço de venda a partir de custo + margem sobre venda: `selling_price = cost / (1 − margin_pct/100)` | `app/services/pricing_service.py` → `calculate_selling_price()` |
| Margem a partir de custo + preço: `margin_pct = ((selling_price − cost) / selling_price) × 100` | `app/services/pricing_service.py` → `calculate_margin_pct()` |
| Preço promocional: `discounted_price = price × (1 − best_discount/100)`, com `best_discount = max(discount_pct)` entre as promoções ativas do produto | `app/services/promotion_service.py` → `calculate_discounted_price()` / `get_discounted_price()` |
| **Snapshot de preço por linha:** `OrderItem.unit_price` recebe o preço vigente na inclusão e nunca é reprecificado. O "+" de uma linha de mesa só acrescenta quantidade se o preço da linha for igual ao preço vigente; se mudou, a API recusa e exige novo pedido. No balcão, se o preço mudou, o "+" cria uma nova linha na mesma comanda com o preço vigente | `app/routers/orders.py` → `add_order_item` / `_price_changed_response`; `app/routers/tables.py` → `get_table_detail` (`current_unit_price` / `price_changed`); `static/app.js` → `renderPedidos` / `addItemToRound` / `changeBalcaoQty` |
| Campo `discounted_price` do payload de produtos | `app/routers/products.py` |

**Onde o preço vigente/promocional é consultado (todas as incidências):**
- `app/routers/orders.py` — `create_pedido`, `add_order_item`, `add_pending_order_item`
- `app/routers/consignments.py` — `_consume_stock_for_items` (criação de consignado/atacado)
- `app/routers/products.py` — listagem de produtos
- `app/routers/tables.py` — `get_table_detail` (preço vigente por item via `get_active_promotion_map()` + `calculate_discounted_price()`)

> **Preço promocional e "+" na comanda:** o preço é um snapshot por linha no
> `OrderItem.unit_price`. Se a promoção expirar, for alterada, ou uma nova promoção
> começar, o "+" da linha antiga é recusado na mesa; o garçom deve lançar um novo
> pedido com o preço vigente. No balcão, o "+" cria uma linha separada na mesma
> comanda com o preço vigente. Remover ("-") a linha antiga continua permitido e usa
> o preço congelado. O pedido pendente mantém o preço do momento da reserva.

---

## 2. Estoque e engradados (packs)

| Fórmula | Código |
|---------|--------|
| É engradado: `is_pack = product.pack_unit_product_id IS NOT NULL` | `app/services/stock_service.py` → `is_pack()` |
| Estoque do engradado em unidades de venda: `pack_stock = unit.stock // pack_size` | `app/services/stock_service.py` → `pack_stock_for_product()` |
| Custo total do estoque físico: `Σ (unit.cost × unit.stock)` somente para produtos unitários; engradados são ignorados por refletirem o mesmo estoque | `app/services/stock_service.py` → `inventory_cost_for_product()` / `total_inventory_cost()`; `app/routers/dashboards.py` → `dashboard_estoque()` |
| Conversão física no consumo: `unit_quantity = requested_packs × pack_size` | `app/routers/orders.py` → `_resolve_pack_stock()` |
| Consumo de estoque: `stock -= unit_quantity` (checa insuficiência antes) | `app/routers/orders.py` → `_check_and_consume_stock()`; `app/routers/consignments.py` → `_check_and_consume_stock_consignment()`; `app/routers/stock.py` → `_apply_pack_stock_change()` |
| Status: pack `em_falta` se `pack_stock ≤ 0`; unitário `em_falta` se `stock ≤ 2`; ambos `em_risco` se `≤ min_stock` | `app/services/stock_service.py` → `stock_status()` |
| Custo (COGS) de item = `unit_cost` congelado no momento da venda (fallback: custo atual do produto) | `app/routers/orders.py` (criação do `OrderItem`) e `app/routers/financial.py` |
| Custo (COGS) de engradado = custo do **produto unitário vinculado** × `pack_size`, congelado na venda (fallback: `product.cost` do pack) | `app/services/stock_service.py` → `resolved_sale_unit_cost()`; consumido em `app/routers/orders.py` (`create_pedido`, `add_order_item`, `add_pending_order_item`) e `app/routers/consignments.py` (`_consume_stock_for_items`) |
| Custo cadastrado do pack sincronizado com o unitário: `pack.cost = unit.cost × pack_size` (ao salvar o unitário com custo novo ou o pack sem custo explícito) | `app/routers/stock.py` → `update_product` / `create_product` |
| Ativação de engradado exige unitário ativo; ao inativar um produto unitário, todos os engradados com `pack_unit_product_id` apontando para ele são inativados no mesmo commit. A reativação do unitário **não** reativa os engradados (reativação manual) | `app/routers/stock.py` → `update_product` / `_deactivate_linked_packs` / `PACK_UNIT_INACTIVE_ERROR`; `app/core/migrations.py` → `_product_pack_active_cascade` |
| Reparo único: packs com `cost = 0`, `stock` fantasma e itens históricos de pack com `unit_cost` 0/null recebem o custo derivado do unitário (best effort, custo atual) | `app/services/financial_migration_service.py` → `_backfill_pack_cost_integrity()` (versão `20260915_01_pack_cost_integrity`) |
| Histórico de engradado grava `source_quantity` em engradados, `conversion_factor = pack_size`, `quantity` em unidades físicas e `unit_cost_snapshot` do produto físico | `app/routers/orders.py`, `app/routers/stock.py`, `app/services/refund_service.py` |

---

## 3. Comanda — total, pagamento parcial e fechamento

| Fórmula | Código |
|---------|--------|
| Total da comanda: `order.total = Σ (unit_price × quantity)` | `app/routers/orders.py` → `create_pedido`, `add_order_item` (recalculado por `SUM`) |
| **Pagamento parcial — modelo:** o operador informa o **valor a abater (produto)**; o **Total a pagar** é `abater + serviço/gorjeta` e é esse total que é enviado como `amount` | `static/app.js` → `updatePartialPaymentSummary()` / `submitPartialPayment()` |
| **Parcial com gorjeta fixa (custom):** `product_portion = total_a_pagar − custom`, `service_portion = custom` | `app/routers/orders.py` → `partial_payment` (bloco `custom`) |
| **Parcial com taxa %:** `product_portion = total_a_pagar / (1 + pct/100)`, `service_portion = total_a_pagar − product_portion` | `app/routers/orders.py` → `partial_payment` (bloco `apply_service_charge`) |
| **Parcial sem taxa:** `product_portion = total_a_pagar`, `service_portion = 0` | `app/routers/orders.py` → `partial_payment` |
| Acumuladores: `partial_payment += product_portion`; `partial_service_charge += service_portion` | `app/routers/orders.py` → `partial_payment` |
| Fechamento — restante de produto: `remaining_product = max(0, total − partial_payment)` | `app/routers/orders.py` → `close_order` |
| Fechamento — taxa: `service_charge_amount = remaining_product × (pct/100)` (ou gorjeta custom) | `app/routers/orders.py` → `close_order` |
| Fechamento — final: `final_total = remaining_product + remaining_service` | `app/routers/orders.py` → `close_order` |
| Taxa total persistida: `order.service_charge_amount = partial_service_charge + remaining_service` | `app/routers/orders.py` → `close_order` |
| **Balcão:** usa o mesmo endpoint e as mesmas fórmulas de parcial/fechamento das mesas; não há cálculo paralelo | `app/routers/orders.py` → `partial_payment` / `close_order`; `static/app.js` → `calculatePaymentTotals()` |
| **Balcão 100% pago em parciais:** `final_total = 0` → nenhum `OrderPayment` final é criado, `payment_method` fica `nao_informado` e o fechamento não exige forma/valor recebido | `app/routers/orders.py` → `close_order` |
| **Crédito de pagamentos diretos no balcão:** `credited_waiter_name = usuário que registrou o pagamento` (parcial ou final), independentemente do cargo; mesas mantêm a regra de gerente/garçom escolhido | `app/routers/orders.py` → `partial_payment` / `close_order` |

> **Atenção no pagamento parcial:** o `amount` enviado ao backend é o **Total a pagar**
> (abater + serviço/gorjeta), não o valor a abater isolado. O troco é calculado sobre
> esse total. No modo "Por Itens", o abater é o subtotal dos itens selecionados (produto)
> e a gorjeta personalizada pode ser maior ou igual a esse subtotal — ela é um valor
> adicional de serviço, não um limite do abatimento. No modo "Por Valor", o abatimento
> de produto deve continuar positivo (a gorjeta sozinha não abate produto). A taxa de
> serviço/gorjeta do parcial é **apenas do pagamento atual**
> (`partial_service_charge`) e **não aumenta o restante da conta** dos demais membros da
> mesa — o "Restante" exibido e a validação usam somente o produto
> (`order.total − order.partial_payment`). O "Já pago" do modal de pagamento parcial
> também mostra só o produto abatido (`order.partial_payment`); a gorjeta paga fica em
> `partial_service_charge` (registrada à parte, nunca no abatimento).

> **Atenção:** `order.service_charge_amount` (persistido) **inclui** o serviço já pago em
> parciais; já o `final_total` usa **apenas** o serviço do restante. Não confundir os dois.

---

## 4. Impressão da nota (Nota Não Fiscal)

| Fórmula | Código |
|---------|--------|
| **Mesa comum — sem taxa (`SUBTOTAL`):** `subtotal = max(0, total_da_nota − produto_já_pago)` | `app/routers/orders.py` → `_print_order_receipt()` |
| **Mesa comum — com taxa (`TOTAL`):** `total_com_taxa = subtotal + percentage_amount(subtotal, pct_configurado)`, exibido como `TAXA OPCIONAL (pct%)` | idem |
| Gorjeta já recebida em pagamentos parciais: exibida separadamente (`GORJETA JA PAGA`), nunca recalculada nem cobrada de novo | idem |
| **Balcão:** `pago_agora = (total − produto_pago_anteriormente) + (taxa_total − serviço_pago_anteriormente)` | idem e `app/services/printer_service.py` → `build_order_receipt()` |
| **Balcão com parciais:** lista `PAGAMENTOS PARCIAIS` com uma linha por forma e valor bruto líquido de estornos | `app/routers/orders.py` → `_receipt_partial_payments()` / `_print_order_receipt()`; `build_order_receipt()` |
| **Balcão 100% pago:** mantém `PAGO NO FECHAMENTO R$ 0,00`, mas omite `Pagamento:`, `VALOR RECEBIDO` e `TROCO` | `build_order_receipt()` (`paid_now > 0`) |
| Balcão em dinheiro: `troco = valor_recebido − pago_agora`; cartão/Pix não exibem `VALOR RECEBIDO` nem `TROCO` | `app/routers/orders.py` → `close_order()` |
| Reimpressão por falha | usa o snapshot completo da nota original, inclusive horário, valores recebidos e troco | `app/services/notification_service.py` / `app/routers/notifications.py` |

**Rótulos na nota de mesa (redesenhados):** `TOTAL PRODUTOS` → `PAGO ANTES
(PRODUTOS)` (se houver) → `SUBTOTAL` (valor sem taxa) → `TAXA OPCIONAL (pct%)` →
`TOTAL` (valor com taxa). Os antigos rótulos `A PAGAR SEM TAXA` /
`A PAGAR COM TAXA` foram substituídos por `SUBTOTAL` / `TOTAL`
(`app/services/printer_service.py` → branch `table_quote`).

**Tipos de nota:**

- **Mesa comum:** é uma cotação. Sempre mostra ambas as opções de pagamento, com e
  sem a taxa configurada, para decisão do cliente. A decisão é lançada depois pelo
  garçom no fechamento e não é persistida pela impressão.
- **Nota modificada:** os itens, cliente e identificação podem divergir da comanda
  apenas no papel, mas o backend recalcula subtotais e as duas opções de pagamento.
- **Balcão:** é um comprovante definitivo; mostra o valor efetivamente computado,
  a(s) forma(s) de pagamento, o valor recebido e o troco. Com pagamentos parciais,
  detalha cada forma em `PAGAMENTOS PARCIAIS`. Quando o valor restante é zero, não
  imprime forma de pagamento, valor recebido nem troco.
- **Estornada/cancelada:** recebe marca textual `NÃO COBRAR` e exibe apenas o valor
  original para referência histórica.

**Incidências de impressão da nota:** fechamento do balcão (`close_order`), botão
`/comanda/{id}/imprimir-nota` e reimpressão de notificação
(`app/routers/notifications.py` → `_rebuild_printer_data`). Todas passam por
`build_order_receipt` e usam o mesmo conteúdo textual no simulador de terminal.
O destino depende do local: mesas usam `printer_nota`; Balcão e Balcão 2 usam
`printer_nota_balcao_1` e `printer_nota_balcao_2`, sem fallback entre si. Se a
impressora do balcão não estiver configurada, a venda fecha normalmente e gera
notificação de falha para reimpressão.

> ⚠️ Para editar a lógica da nota, verifique **backend + frontend** juntos: o rascunho da
> nota no navegador (`static/app.js` → `buildPrintReceiptDraftFromOrder`,
> `recalculatePrintReceiptDraft`, `renderPrintReceiptView`, `confirmPrintReceipt`)
> recalcula os mesmos valores e envia ao backend.

---

## 5. Consignado / Fiado

| Fórmula | Código |
|---------|--------|
| Conversão mesa/balcão → fiado: `remaining_product = max(0, order.total − order.partial_payment)`; `remaining_service = 0` (se não opt-in) ou gorjeta fixa ou `remaining_product × pct/100` | `app/routers/consignments.py` → `convert_order_to_consignment()` |
| `product_total = order.total`; `service_total = partial_service_charge + remaining_service`; `total = product_total + service_total` | idem |
| `amount_paid = partial_payment + partial_service_charge` | idem |
| `balance = max(0, total − amount_paid)` | idem |
| Pagamento do consignado usa **principal primeiro**: `product_portion = min(amount, product_total − Σ product_portion pago)`; `service_portion = amount − product_portion` | `app/routers/consignments.py` → `add_payment()` / `split_consignment_payment()` |
| Produto total efetivo (auto-cura de legado): se `product_total = 0`, usa `source_order.total`; fallback `Σ (unit_price × quantity)` dos itens; depois `total − service_total`; persiste a correção antes de dividir o pagamento | `app/routers/consignments.py` → `_resolve_consignment_product_total()` |
| Retroativo: legados com `product_total = 0` e `total > 0` têm `product_total`/`service_total` preenchidos (precedência `source_order.total` → itens → `total − service_total`) e os `ConsignmentPayment` re-divididos (produto primeiro), sem mexer em `amount_paid`/`balance`/`status`; pula cancelados e estornados (inclusive estorno ligado só por `order_id` da comanda de origem) | `app/services/financial_migration_service.py` → `_repair_legacy_consignment_product_totals()`; script `scripts/repair_legacy_consignments.py` |
| Após o pagamento: `amount_paid += amount`; `balance = max(0, total − amount_paid)`; `status = "pago"` quando `balance = 0` | idem |
| `_recalculate_totals`: criação direta → `total = Σ (unit_price × quantity)`; conversão → preserva `total`; sempre `balance = max(0, total − amount_paid)` | `app/routers/consignments.py` → `_recalculate_totals()` |
| **Conversão de balcão:** `waiter_id = usuário que converteu`; snapshot `credited_waiter_name = nome do usuário que converteu`; a gorjeta reconhecida na quitação é creditada a ele. `req.waiter_id` (escolha de funcionário) continua exclusivo das mesas | `app/routers/consignments.py` → `convert_order_to_consignment()` |

> **Nota de consistência:** a taxa de serviço no fiado é **opt-in** — só entra no `total`
> se o operador marcar. O `ConvertToFiadoRequest` carrega `apply_service_charge` e
> `service_charge_custom`. A gorjeta/taxa paga em pagamentos parciais anteriores é
> registrada nas `ConsignmentPayment` (faturamento e caixa recebem o valor cheio) e
> compõe `amount_paid`, preservando a invariante `amount_paid + balance = total`.
> O valor de produto continua separado em `product_portion`, para que faturamento e
> lucro nunca tratem gorjeta como receita de produto.
>
> **Garçom creditado no fiado (mesas):** quando um gerente escolhe um funcionário no
> fechamento, `ConsignmentOrder.credited_waiter_id` e o snapshot
> `credited_waiter_name` preservam essa escolha mesmo que o funcionário não possua
> login. A venda, a taxa reconhecida na quitação e eventuais estornos usam esse mesmo
> funcionário. Sem escolha manual, permanece o usuário que abriu a comanda. O gerente
> que executa a conversão fica registrado em `Order.closed_by_id`, mas não recebe o
> crédito automaticamente.
>
> **Garçom creditado no fiado (balcão):** o crédito é sempre do operador que converteu
> a venda em fiado, independentemente de quem abriu a comanda ou de escolha manual.
> A gorjeta/taxa de serviço é reconhecida apenas na quitação do consignado e creditada
> a esse operador. A venda fiado do balcão não imprime comprovante nem fichas.
>
> **Consignado cancelado (P1.5):** o cancelamento em Consignados devolve o estoque e
> estorna os pagamentos. Para métricas de venda (ranking de produto/categoria/garçom,
> "itens vendidos", consumo do cliente e COGS), o consignado `status = "cancelado"` é
> **excluído de todos os períodos** — mesmo tratamento de `Order.is_estorno` — e seus
> `PaymentRefund` **não** são subtraídos de novo (evita quantidade/custo negativos).
> Receita, caixa, taxa de cartão e gorjeta continuam por transação: o pagamento entra
> na data do pagamento e o estorno sai na data do cancelamento. Helper central:
> `app/services/refund_reporting_service.py` → `refund_reverses_product_metrics()` /
> `refund_reverses_product_metrics_clause()`. A variante
> `refund_from_cancelled_consignment()` é usada nos totais de garçom e no consumo do
> cliente, que ainda somam a venda direta estornada e netam pelo refund.

---

## 6. Caixa

| Fórmula | Código |
|---------|--------|
| `expected_cash = initial_cash + cash_inflows − total_sangria + total_suprimento` | `app/services/cash_service.py` → `compute_session_cash_summary()` |
| `discrepancy = final_cash − expected_cash` (sobra se > 0; falta se < 0) | `app/routers/financial.py` (resumo de fechamento) |
| `cash_inflows` = pagamentos em dinheiro da sessão (finais, parciais e consignados) − estornos em dinheiro registrados na sessão | `app/services/cash_service.py` → `compute_cash_inflows()` |
| Movimento automático `Fechamento de caixa` = `gross_total` (todos os métodos) — **incidência única** do movimento, reutilizada pelo fechamento manual e automático | `app/routers/financial.py` → `finalize_cash_session()` (chamado por `app/routers/cash_register.py` e `app/core/scheduler.py`) |
| Movimento `Taxa de cartão` = soma das taxas de cartão da sessão — mesma incidência única acima | idem |
| Movimento `Diária - {funcionário}` = `DailyPayment.amount` como `saida` automática na Posição de Caixa, lançado no ato do registro da diária; recebe `session_id` se houver sessão aberta e `daily_payment_id` para rastreio. **Não** altera `expected_cash` (despesa não é necessariamente paga com o dinheiro do caixa) | `app/routers/employees.py` → `pay_daily()` |
| Posição de caixa = `Σ entradas − Σ saídas`; cada estorno novo cria uma saída automática no valor bruto devolvido | `app/routers/cash_register.py` e `app/services/refund_service.py` |
| Abrir caixa automático (scheduler): `initial_cash = final_cash` da última sessão fechada | `app/core/scheduler.py` → `auto_open_cash_register()` |
| **Fechamento automático (scheduler):** no minuto configurado (`auto_close_time`, tentativa única), se NÃO houver comandas abertas (`Order.status == "aberta"`, incluindo balcão) fecha de verdade com `final_cash = expected_cash` (discrepância 0 assumida, sem conferência humana); se houver comandas abertas, NÃO fecha — cria notificação com a contagem e envia relatório **parcial**. O fechamento efetivo usa exatamente os mesmos movimentos do fechamento manual (via `finalize_cash_session`) | `app/core/scheduler.py` → `auto_close_cash_register()` / `app/services/notification_service.py` → `create_cash_register_close_notification()` / `create_cash_register_auto_closed_notification()` |
| Relatório automático com caixa aberto: período = `session.opened_at` até o instante da geração, mesmo quando atravessa a meia-noite (parcial no bloqueio por comandas; final após fechar) | `app/core/scheduler.py` → `_send_auto_partial_report()` / `app/routers/financial.py` → `_build_session_report()` / `send_session_close_report_email()` |

> **Diária na posição de caixa:** ao registrar `POST /api/funcionarios/diaria`, o sistema
> grava `DailyPayment` + `Expense` (`category="diaria"`) + `CashPositionMovement`
> (`type="saida"`, `source="automatico"`, título `Diária - {funcionário}`) no mesmo commit.
> A diária reduz a Posição de Caixa (`entrada − saida`) e continua reduzindo o
> `net_profit` via `total_expenses`, mas **nunca** entra em `expected_cash`/`cash_inflows`.
> O movimento guarda `daily_payment_id`; se o funcionário for excluído (cascade das
> diárias), a FK vira `NULL` e o movimento permanece no histórico da posição.
> As diárias lançadas antes desta regra não são retroagidas (sem backfill).
> Incidências: `app/routers/employees.py` → `pay_daily()`; consumidores automáticos
> `app/routers/cash_register.py` → `get_cash_position()` e `app/routers/dashboards.py`
> → `dashboard_gestao()` (ambos somam todos os `CashPositionMovement`).

---

## 7. Relatórios financeiros (diário / parcial / final)

| Fórmula | Código |
|---------|--------|
| `total_sales = Σ order.total` (pedidos não-fiado fechados no período, **excluindo `is_estorno = True`**) + `Σ ConsignmentPayment.product_portion` recebido no período − `Σ PaymentRefund.product_amount` de **estornos parciais** (vendas não-estornadas) no período | `app/routers/financial.py` → `_build_daily_report()` / `_build_session_report()` / `compute_period_profit()` / `list_sales()` / `_period_totals()` |
| `billing_total` (faturamento exibido, **com** taxa de serviço) = `total_sales` líquido + `total_service_charge` líquido, onde `total_service_charge` = serviço direto pago (`OrderPayment.service_amount`) + gorjeta de consignado quitado (só na quitação) − serviço estornado | `app/routers/financial.py` → `_net_service_in_period()` / `_period_totals()` / `list_sales()`; `app/routers/dashboards.py` → `dashboard_geral`, `dashboard_vendas`, `dashboard_gestao` |
| `total_cogs = Σ (unit_cost × quantity)` (itens de pedido) | idem |
| `gross_profit = total_sales − total_cogs` | idem |
| `total_card_fees = Σ card_fee_amount` congelado no pagamento; o estorno não devolve esse custo | idem + `app/services/payment_service.py` |
| `operating_expenses = total_card_fees + total_expenses + retained_service_loss` | idem |
| `net_profit = gross_profit − operating_expenses` | idem |
| `gross_total = Σ pagamentos diretos + Σ pagamentos de consignado − Σ estornos`, todos pela data da transação | idem |
| `net_total = gross_total − total_service_charge − total_card_fees − total_expenses` | idem |
| Taxa de cartão: `card_fee_amount = gross_amount × card_fee_rate/100`; taxa e custo ficam congelados no pagamento | `app/services/payment_service.py` → `card_fee_snapshot()` e `OrderPayment`/`ConsignmentPayment` |
| COGS de consignado: **integral na criação** = Σ (`unit_cost` congelado na venda × qty) dos consignados **não cancelados** criados no período. Consignado cancelado é excluído de **todos** os períodos (estoque devolvido) e seu estorno **não** reverte custo de novo | `app/routers/financial.py` → `_consignment_cogs_in_period()` / `_apply_refunds_to_report()` / `compute_period_profit()`; `app/services/refund_reporting_service.py` |
| Lucro do dashboard de gestão (`compute_period_profit`) — mesma base + COGS de consignados | `app/routers/financial.py` → `compute_period_profit()` |
| Série mensal do dashboard de Gestão (`by_month`): cada mês local usa a mesma base de `compute_period_profit` no intervalo do mês local completo (`America/Sao_Paulo`); cobre janeiro a dezembro do ano selecionado (padrão: ano atual), com seletor de ano. Inclui meses sem movimento e meses futuros zerados. O gráfico usa `total_sales` (produto, **sem** taxa de serviço) e `gross_profit = total_sales − total_cogs` | `app/routers/dashboards.py` → `_monthly_sales_profit_series()` / `_gestao_monthly_payload()`; endpoints `GET /api/dashboards/gestao` e `GET /api/dashboards/gestao/monthly` |

> **Consignado — prejuízo na venda, faturamento por pagamento, repasse na quitação:**
> - **COGS (custo)** é reconhecido **integralmente quando o consignado é criado**
>   (venda vira consignado), usando o `unit_cost` **congelado na venda**
>   (`_consignment_cogs_in_period`). Alterar o custo do produto depois não muda
>   o custo do que já foi vendido. Por isso o dia da conversão pode mostrar
>   Lucro Bruto negativo (prejuízo que se recupera conforme o cliente paga).
> - **Faturamento** (`total_sales`) entra **pelos pagamentos recebidos**:
>   `product_amount = amount − service_portion` por pagamento.
> - **Repasse ao garçom** (`total_service_charge` / `by_waiter`) é creditado
>   **apenas quando o consignado fica 100% pago** (`status = "pago"`), na data em
>   que isso acontece (`_consignment_tips_paid_in_period`).
> - Cada `ConsignmentPayment` guarda `service_portion` (gorjeta de parcial
>   convertido) e cada `ConsignmentOrderItem` guarda `unit_cost` (custo congelado).
> - O estorno guarda dois estados da taxa: `service_was_recognized` informa se ela
>   já havia sido reconhecida; `service_already_repassed` informa se o caixa da
>   quitação já havia fechado. Taxa reconhecida e ainda não repassada é revertida;
>   taxa já repassada permanece como `retained_service_loss`; taxa de fiado ainda
>   não reconhecida não é subtraída dos relatórios de repasse.
> - `sale_was_recognized` congela se produto/COGS/rankings já tinham sido
>   reconhecidos. Estorno de pagamento em comanda ainda aberta movimenta o caixa,
>   mas não subtrai receita ou custo que ainda não haviam entrado nos relatórios.

> **Vendas estornadas (P1.4):** vendas com `Order.is_estorno = True` (estorno integral via
> Financeiro → Estornar Venda) são **excluídas de todos os períodos** nos agregadores de
> produto/COGS/rankings (`total_sales`, `total_cogs`, `by_table`, rankings, `dashboard_geral`,
> `dashboard_vendas`, `dashboard_gestao`). Os `PaymentRefund` dessas vendas **não** são
> subtraídos de novo (evita dupla exclusão); estornos **parciais** (venda continua
> `is_estorno = False`) seguem sendo subtraídos na data do estorno. Serviço/gorjeta e
> caixa mantêm o modelo por transação: o pagamento entra e o estorno sai na data do
> estorno (`gross_total`, `cash_inflows`, posição de caixa); gorjeta já repassada vira
> `retained_service_loss` e taxa de cartão não é devolvida.

> **Consignados cancelados (P1.5):** consignados com `status = "cancelado"`
> (cancelamento em Consignados ou estorno integral da venda de origem) são
> **excluídos de todos os períodos** nos agregadores de produto/COGS/rankings
> (`items_ranking`, `top_products`, `by_product`, `by_category`, `by_waiter`,
> consumo e ranking de itens do cliente). Seus `PaymentRefund`/`PaymentRefundItem`
> **não** são subtraídos de novo — inclusive o "refund zero" (`gross_amount = 0`,
> `payment_method = "fiado"`, sem `consignment_payment_id`) criado quando o fiado
> não tinha pagamento parcial. Isso evita quantidade e custo negativos no período do
> cancelamento. Regra central em `app/services/refund_reporting_service.py`:
> `refund_reverses_product_metrics()` / `refund_reverses_product_metrics_clause()`;
> `refund_from_cancelled_consignment()` / `refund_not_from_cancelled_consignment_clause()`
> cobrem os totais que ainda somam a venda direta estornada (garçom e consumo do
> cliente). Receita, `gross_total`, `cash_inflows`, taxa de cartão e gorjeta mantêm o
> modelo por transação (pagamento entra, estorno sai na data do cancelamento).


> **Atenção (`net_profit` vs `net_total`):** `net_profit` é sobre **vendas (produto)** e
> desconta taxas/despesas; `net_total` é sobre **`gross_total` (tudo que entrou)** e
> desconta serviço + taxas + despesas. São definições diferentes — não confundir.

> **Faturamento exibido (`billing_total`) vs lucro:** a taxa de serviço é **repasse ao
> garçom**, não receita de produto. Por isso `billing_total` (usado nos cards
> "Faturamento" dos dashboards e em "Hoje/Semana/Mês"/"Total do dia" do Financeiro)
> **soma** a taxa paga ao total de produto, mas `net_profit`/`gross_profit`/`total_cogs`
> **continuam calculados apenas sobre o produto** (`compute_period_profit` não é
> alterado). O campo `total_sales` (produto) e `total_service_charge` (repasse)
> permanecem disponíveis separados.

**Incidências de pagamentos em relatórios (janela de período):**
`compute_session_close_metrics`, `compute_period_profit`, `_build_daily_report`,
`_build_session_report` e `compute_payment_breakdown`. Todos usam os registros
canônicos `OrderPayment`, `ConsignmentPayment` e `PaymentRefund`, filtrados por
`created_at`.

---

## 8. Vendas (módulo Financeiro → list_sales)

| Fórmula | Código |
|---------|--------|
| `total_sales` = vendas diretas fechadas (**excluindo `is_estorno = True`**) + parcelas de **produto** dos consignados − produto de **estornos parciais**, pela data de cada evento | `app/routers/financial.py` → `list_sales()` / `_period_totals()` |
| `billing_total` = `total_sales` + `total_service_charge` (taxa paga: direta + gorjeta de consignado quitado − serviço estornado) | `app/routers/financial.py` → `list_sales()` / `_period_totals()` |
| `consignment_paid` = Σ `ConsignmentPayment.amount` (bruto, inclui gorjeta) recebido no período − Σ estornos brutos de consignado (`PaymentRefund.gross_amount` com `consignment_payment_id`) no período; a parcela de produto continua separada para compor `total_sales` | `app/routers/financial.py` → `list_sales()`; `app/routers/dashboards.py` → `dashboard_geral` / `dashboard_vendas` |
| Por forma de pagamento / hora = pagamentos canônicos no método/hora da transação − estornos no mesmo método/hora em que ocorreram | `app/services/cash_service.py` → `compute_payment_breakdown()` |

> **Card "Hoje/Semana/Mês" e "Total do dia" (Financeiro):** o valor exibido é o
> `billing_total` (`total_sales` + `total_service_charge`). A gorjeta de consignado
> convertido é **repasse**, reconhecida no faturamento apenas na quitação; `total_sales`
> (produto) e `service_charge` continuam retornados separados. Implementado em
> `app/routers/financial.py` → `_period_totals` (endpoint `/api/financeiro/dashboard`)
> e `list_sales` (endpoint `/api/financeiro/vendas`).

---

## 9. Perdas de estoque

| Fórmula | Código |
|---------|--------|
| Valor da perda: `amount = unit_cost_snapshot × quantity`; apenas registros antigos sem snapshot usam o custo atual como fallback | `app/routers/financial.py` → `_get_perdas()` |
| Critério de perda: movimentação `saida` manual sem `order_id` e sem `consignment_order_id` | idem |

---

## 10. Consumo do cliente (módulo Clientes)

| Fórmula | Código |
|---------|--------|
| `total_spent = Σ order.total` (pedidos finalizados não-fiado) + `Σ ConsignmentOrder.product_total` dos consignados **não cancelados** na criação − `Σ PaymentRefundItem.product_amount` (exceto refunds de consignado cancelado) | `app/routers/customers.py` → `customer_summary()` |
| Rankings de produto/cliente/garçom reconhecem o consignado na criação; consignado cancelado é **excluído de todos os períodos** e seu refund **não** subtrai de novo (ver P1.5) | `app/routers/customers.py`, `app/routers/dashboards.py`, `app/routers/financial.py`; `app/services/refund_reporting_service.py` |

---

## 11. Funcionários — pagamentos mensais

O painel de pagamentos do funcionário é **somente leitura** e agrega as diárias
efetivamente registradas em `DailyPayment`. Não recalcula nem altera caixa,
despesas, posição de caixa ou o fluxo de `pay_daily()`.

| Fórmula | Código |
|---------|--------|
| `valor_pago_no_mes = Σ DailyPayment.amount` do funcionário, agrupado pelo **mês local** (`America/Sao_Paulo`) de `payment_date`; meses sem pagamento retornam `0` | `app/routers/employees.py` → `_monthly_payment_breakdown()` / `employee_payment_dashboard()` |
| `valor_pago_no_ano = Σ DailyPayment.amount` no intervalo `[01/01 00:00 local, 01/01 do ano seguinte 00:00 local)` | idem |
| Competência do pagamento = `payment_date` informado no lançamento (inclusive retroativo), **não** `created_at` | idem |

> **Incidências:** `app/routers/employees.py` (endpoint
> `GET /api/funcionarios/{employee_id}/dashboard`), `static/app.js`
> (`loadEmployeeDashboard` / `renderEmployeeMonthChart`) e
> `tests/test_employee_monthly_payments.py`. A diária continua gerando
> `Expense` e `CashPositionMovement` em `pay_daily()`, sem duplicação de valor.

---

## Checklist para alterar qualquer fórmula (obrigatório)

1. **Localize a fórmula** na lista acima e abra o(s) arquivo(s) citado(s).
2. **Busque todas as incidências** da mesma regra no código (`grep` por nomes de campos
   como `partial_payment`, `service_charge_amount`, `final_total`, `gross_total`,
   `expected_cash`, `unit_cost`, `balance`, `amount_paid`, etc.).
3. **Verifique backend E frontend** — o frontend recalcula valores idênticos e os envia
   ao backend (impressão de nota, fechamento, balcão, consignado).
4. **Confira os pontos de agregação** (relatórios, dashboards, caixa) que consomem o mesmo
   valor.
5. **Mantenha a invariante** sempre que aplicável: `TOTAL − Pago = Restante`,
   `Pago + Saldo = Total` (consignado), `expected_cash` vs `gross_total`.
6. **Rode a verificação** de sintaxe Python/JS dos arquivos alterados e, se possível,
   teste os fluxos afetados antes do deploy.
