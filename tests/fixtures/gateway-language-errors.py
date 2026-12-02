"""Inventory literal gateway errors without importing or running the producers."""
import ast
import json
from pathlib import Path

root = Path(__file__).resolve().parents[2]
errors = {}
for package in ('bridge', 'relay'):
    for path in sorted((root / package).rglob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Raise) or not isinstance(node.exc, ast.Call) or not node.exc.args:
                continue
            message = node.exc.args[0]
            if isinstance(message, ast.Constant) and isinstance(message.value, str):
                errors.setdefault(message.value, f'{path.relative_to(root)}:{node.lineno}')
print(json.dumps(errors))
