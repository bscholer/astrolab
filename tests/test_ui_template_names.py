"""The UI's template names (ui/src/lib/format.ts) cover every template.

A template without a row there shows as its id split on underscores, and
a row for a template that is gone is dead weight; both have happened.
"""

import re
from pathlib import Path

from server.templates import list_templates

FORMAT_TS = Path(__file__).resolve().parent.parent / "ui" / "src" / "lib" / "format.ts"


def _ui_template_ids() -> set[str]:
    src = FORMAT_TS.read_text()
    table = src.split("const TEMPLATE_NAMES", 1)[1].split("\n};", 1)[0]
    return set(re.findall(r"^  (\w+): \{", table, re.MULTILINE))


def test_every_template_has_a_ui_name_and_no_more():
    assert _ui_template_ids() == {t.id for t in list_templates()}
