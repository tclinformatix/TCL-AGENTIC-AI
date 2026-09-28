"""Turning a BOQ line into a budget that fits inside it.

A BOQ line says *what* and *how much*: "RCC-30SCBP, cast-in-situ pile concrete,
1,235.87 Cum at 17,430.89". A budget says what that is made of -- cement, sand,
stone chips, reinforcement, labour, formwork, plant -- with a quantity and a
rate against each, and it has to come to less than the BOQ line does or the job
loses money on that item.

Four steps, and the division of labour between them is the whole design:

1. :mod:`.decompose` -- a model proposes **quantities per unit of work**. This
   is the one judgement in the pipeline that genuinely needs a model: knowing
   that a cubic metre of 30 MPa concrete takes about 400 kg of cement is
   construction knowledge, not arithmetic, and it is not in the ERP.
2. :mod:`.resolve` -- Python matches each component to a real
   `inventory_management.Item`, because `BOQBudgetingLine.boq_item` is a hard
   foreign key. An ambiguous match is a question, never a guess.
3. :mod:`.rates` -- Python prices each component from **this company's own
   purchase history**, and records where each figure came from.
4. :mod:`.fit` -- Python multiplies, totals, compares against the BOQ line, and
   when it does not fit, says which components are responsible.

The model is asked for exactly one thing -- coefficients -- and never for a
price and never for a total. That is not caution for its own sake: a budget is
a number somebody commits to in a tender, and `agent.interactions.Fact` already
states the rule this follows: numbers the user is about to act on must not have
been through a language model.
"""
