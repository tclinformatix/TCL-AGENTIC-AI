"""Turning a document somebody attached into BOQ rows that can be imported.

The pipeline is deliberately four separable steps, and the order matters:

1. :mod:`.tables` gets *something* out of the file -- rows from a spreadsheet,
   rows from a Word table, text from a PDF, or page images when the PDF is a
   scan.
2. :mod:`.extractor` asks a model to transcribe each page into a fixed schema.
   This is the only step a language model is involved in, and it is asked to
   **transcribe, never to compute**.
3. :mod:`.arithmetic` checks what came back against itself. This is what turns
   "a model read a number" into "a number consistent with two others that were
   read independently", and it is the reason the rest can be trusted.
4. :mod:`.pipeline` runs all of it in Celery, one page at a time, resumable.

Why a model at all, rather than a table parser? Because the documents are real
ones. The sample this was built against is an 18-page scan of a printed BOQ
with merged cells, descriptions wrapping over six lines, section headers
interleaved with items, and a summary page whose grand total disagrees with the
last page's by two paise. No table parser survives that. A model reads it well
-- and then Python checks the arithmetic, which is the half a model is worst at
and Python is perfect at.
"""
