import ast

src = open("brain/tools/catalog.py").read()
tree = ast.parse(src)
partes = [ast.get_source_segment(src, n) for n in tree.body
          if isinstance(n, ast.Assign) or (isinstance(n, ast.FunctionDef) and n.name in ("_item_dia", "_opcao", "_limite"))]
ns: dict = {}
exec("from typing import Any\n" + "\n".join(partes), ns)
print([ns["_limite"](x) for x in (None, 2, 6, 50, 0, "x", -1)])
o = {"id": 1, "days": [{"day": 1, "items": [{"title": "B", "start": None, "highlights": list("abcd"), "net_price": 3}]}]}
print(ns["_opcao"](o)["days"])
