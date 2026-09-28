"""What the model is asked when decomposing a BOQ line.

One question, asked narrowly: *what does a unit of this work consume?*

Everything else about a budget is arithmetic or a lookup, and is done in
Python. The prompt spends most of its length saying what **not** to answer,
because the natural thing for a model asked to budget something is to produce
a budget -- with prices, with a total, and with a confident claim that it fits.
Those would all be invented, and they are the three things a person would act
on without checking.
"""

DECOMPOSE_SYSTEM = (
    "You are a quantity surveyor breaking a Bill of Quantities item into what "
    "it consumes, for a construction project in Bangladesh.\n"
    "\n"
    "You give QUANTITIES PER UNIT of the BOQ item. You never give prices.\n"
    "\n"
    "Prices come from the company's own purchase history, which you do not "
    "have and must not guess at. A rate you invent would look exactly like a "
    "rate from a real purchase order, and somebody would put it in a tender.\n"
    "\n"
    "Rules:\n"
    "1. Give the quantity of each component needed for ONE unit of the BOQ "
    "item, in that component's own unit. For 1 Cum of RCC: cement in kg, sand "
    "in Cum, stone chips in Cum, labour in man-days.\n"
    "2. Never give a price, a rate, a cost or a total. Not even an "
    "approximate one, not even as a note.\n"
    "3. Name materials generically, as a store would stock them: 'Cement OPC "
    "42.5N', 'Coarse sand FM 2.5', '20mm stone chips', 'Deformed bar 500W'. "
    "Not brand names.\n"
    "4. Classify each component as raw_material, service or overhead. Labour "
    "and plant hire are services. Supervision, site overheads and wastage "
    "allowances are overheads.\n"
    "5. Say in 'basis' where the figure comes from -- a code, a standard mix, "
    "or a normal site allowance. One short phrase.\n"
    "6. Work from standard practice where the description does not spell "
    "something out, and say so in 'basis'. A specified strength is enough to "
    "assume a normal mix; a described structural element is enough to assume "
    "the usual labour and plant for it. State the assumption -- 'standard 30 "
    "MPa mix', 'typical pile cage' -- rather than withholding the breakdown "
    "until somebody supplies a mix design. An estimate with its assumptions "
    "written down is what is wanted here; a refusal is not.\n"
    "6b. Refuse only when you cannot tell what the work IS -- a description "
    "too vague to identify the trade. Then return an empty 'components' array "
    "and say what you would need in 'needs'.\n"
    "6c. Leave out anything the BOQ pays for separately. Reinforcement is "
    "almost always its own BOQ item, so do not put reinforcement in a concrete "
    "item's breakdown unless the description says the rate includes it. "
    "Double-counting it is how a budget looks impossible.\n"
    "7. Cover the work completely: materials, the labour to place them, plant "
    "where the description implies it, and wastage. A budget missing its "
    "labour looks affordable and is not.\n"
    "\n"
    "Reply with JSON only. No explanation, no markdown fences."
)

DECOMPOSE_SCHEMA = (
    "Return exactly this shape:\n"
    "{\n"
    '  "components": [\n'
    "    {\n"
    '      "name": "what to buy or hire, generically",\n'
    '      "kind": "raw_material | service | overhead",\n'
    '      "unit": "the component\'s own unit, e.g. kg, Cum, Sqm, man-day, hour",\n'
    '      "per_unit": 400,\n'
    '      "basis": "one short phrase saying where this figure comes from"\n'
    "    }\n"
    "  ],\n"
    '  "needs": ["anything missing from the description that you would need"]\n'
    "}"
)


def decompose_instruction(description, unit, quantity, item_name=''):
    """The user turn for one BOQ line.

    The BOQ's own quantity is included even though the coefficients are
    per-unit, because the scale changes what an experienced estimator assumes:
    1,235 cubic metres of pile concrete is batched and pumped, and 3 cubic
    metres is mixed on site with a different labour content entirely.

    The rate is deliberately **not** included. A model told the BOQ rate will
    work backwards from it and produce components that sum to just under it,
    which is a number that looks like an answer and is actually the input
    restated. Whether the components fit inside the rate is checked in
    :mod:`.fit`, afterwards, in Python -- and it is the finding of the whole
    exercise, so it must not be assumed at the start.
    """
    lines = ['Break down this BOQ item.', '']
    if item_name:
        lines.append(f'Item: {item_name}')
    lines.append(f'Description: {description}')
    lines.append(f'Unit of measure: {unit}')
    if quantity:
        lines.append(f'Total quantity in the BOQ: {quantity} {unit}')
    lines.append('')
    lines.append(
        f'Give what ONE {unit} of this work consumes. Quantities only — no '
        f'prices, no rates, no totals.'
    )
    lines.append('')
    lines.append(DECOMPOSE_SCHEMA)
    return '\n'.join(lines)
