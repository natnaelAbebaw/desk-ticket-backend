"""Draft answers from approved knowledge, with checked citations or "I don't know".

- prompt.py: what the model is told, and the JSON shape it must reply in.
- checks.py: deciding in code whether a reply may be shown.
- extract.py: reading a JSON reply while it is still being written, for streaming.
- draft.py: prompt -> model -> checks -> retry. No database, so the eval can reuse it.
- service.py: the whole thing for the API: search, draft, save.
"""
