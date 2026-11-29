"""出力の検証（spec-convert 5 章のテキストの形式）。形として正しいことだけを確かめる。"""
from __future__ import annotations

import csv
import io
import json

TEXT_EXT = {".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".xml", ".svg", ".md", ".txt", ".html", ".htm",
            ".py", ".ps1", ".psm1", ".bat", ".cmd", ".sql", ".ini", ".cfg", ".toml", ".js", ".ts", ".css", ".sh", ".log"}
BINARY_EXT = {".xlsx", ".docx", ".pptx", ".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip"}


def is_text_target(ext: str) -> bool:
    return ext.lower() in TEXT_EXT


def check(text: str, ext: str) -> str | None:
    """問題があればエラーの文を返す（作り直しの依頼に添える）。"""
    ext = ext.lower()
    if not text.strip():
        return "出力が空です"
    try:
        if ext in (".csv", ".tsv"):
            rows = list(csv.reader(io.StringIO(text), delimiter="\t" if ext == ".tsv" else ","))
            rows = [r for r in rows if r]
            if rows:
                n = len(rows[0])
                for i, r in enumerate(rows, 1):
                    if len(r) != n:
                        return f"{i} 行目の列の数が {len(r)} で、1 行目の {n} と違います"
        elif ext == ".json":
            json.loads(text)
        elif ext == ".jsonl":
            for i, line in enumerate(text.splitlines(), 1):
                if line.strip():
                    try:
                        json.loads(line)
                    except json.JSONDecodeError as e:
                        return f"{i} 行目が JSON として読めません: {e.msg}"
        elif ext in (".yaml", ".yml"):
            import yaml
            list(yaml.safe_load_all(text))
        elif ext in (".xml", ".svg"):
            import xml.dom.minidom
            import xml.sax
            parser = xml.sax.make_parser()
            parser.setFeature(xml.sax.handler.feature_external_ges, False)  # 外部の実体を読まない
            parser.setFeature(xml.sax.handler.feature_external_pes, False)
            xml.dom.minidom.parseString(text, parser)  # parser を渡す形は str を取る
        elif ext == ".py":
            compile(text, "output.py", "exec")
    except json.JSONDecodeError as e:
        return f"JSON として読めません（{e.lineno} 行目: {e.msg}）"
    except SyntaxError as e:
        return f"Python の構文の誤り（{e.lineno} 行目: {e.msg}）"
    except Exception as e:  # noqa: BLE001  yaml・xml の各種のエラー
        return f"{ext[1:].upper()} として読めません（{type(e).__name__}: {str(e).splitlines()[0][:120]}）"
    return None
