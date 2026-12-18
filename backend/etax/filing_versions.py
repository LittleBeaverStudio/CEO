"""税局归档名中的实际申报日、更正标志、申报时间和表单标识。"""
import re


def filing_version(filename: str) -> tuple[str, str]:
    match = re.search(r"_申报(\d{8}-[01]-\d{6})_([0-9a-f]{12})_", filename)
    return match.groups() if match else ("", "")
