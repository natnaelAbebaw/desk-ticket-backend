"""The agent: before a ticket draft is written, look up the customer's live data.

- tools.py: what the model may ask for, how arguments are checked, how each one runs.
- prompt.py: what the model is told, and the JSON shape of a step.
- loop.py: ask, check, run, repeat, within limits. No database, so the eval reuses it.

The answer is still written and checked by app/answers/; tool results simply join the
help articles as evidence (T1, T2, ... next to S1, S2, ...).
"""
