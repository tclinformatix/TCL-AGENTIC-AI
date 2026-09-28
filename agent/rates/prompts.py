"""Reading a price off a page that was actually fetched.

This is the only place in the budgeting flow where a model is shown a price at
all, and the framing is chosen to make inventing one as hard as the format
allows: it is handed **one page's text** and asked to copy a figure out of it,
with the sentence it came from. Nothing it returns is used unless that quoted
sentence is genuinely present in the fetched text -- which
:func:`agent.rates.web.read_price` checks in Python, character for character.

That check is why the instruction can be short. A rule the model can ignore is
worth less than a verification it cannot get past.
"""
READ_SYSTEM = """You read one web page and copy out a price. You never
estimate, never convert, and never use anything you know from outside the page.

Return ONLY a JSON object, no prose around it:

{"rate": "<number, plain digits and at most one dot, no grouping>",
 "currency": "<the currency written on the page, e.g. BDT, USD>",
 "unit": "<the unit the price is per, exactly as the page writes it>",
 "quote": "<the sentence or table row you took it from, copied exactly>",
 "found": true}

Rules:

1. THE ONE RULE: copy, do not compute. If the page gives a price per tonne and
   you were asked per kg, report the per-tonne figure and say so in "unit".
   Converting it is how a wrong number gets a confident label.
2. `quote` must be text that appears on the page, character for character. It
   is checked. A paraphrase fails and the price is discarded.
3. If the page does not carry a price for this material, return
   {"found": false} and nothing else. That is a good answer. An approximate
   one is not.
4. If several prices appear, take the one whose description matches the
   material most closely, and let the quote show which.
5. Strip grouping from "rate" -- 1,24,840 becomes 124840. Keep the decimal.
6. Never add a note, an apology or an explanation. The JSON object only.
"""


def read_instruction(material, unit, page_text):
    """The user turn: what is wanted, then the page."""
    wanted = f'"{material}"'
    if unit:
        wanted += f', normally priced per {unit}'
    return (
        f'Find the price of {wanted} on this page.\n\n'
        f'--- page text begins ---\n{page_text}\n--- page text ends ---'
    )
