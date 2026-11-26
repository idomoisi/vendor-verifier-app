"""VENDOR_ALIASES edits must land in the target vendor's tuple and nowhere else (NET-15576).

The same alias editor lives in the Streamlit app (github_pr.py) and the Coralogix
pipeline (pipeline/vendor_verifier_batch_pr.py), and in medigateio/labeler_app.
These tests run against both copies here and fail if the helpers drift apart.
"""

from __future__ import annotations

import ast
import inspect
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "pipeline"))

import github_pr  # noqa: E402
import vendor_verifier_batch_pr as batch_pr  # noqa: E402

MODULES = [github_pr, batch_pr]
SHARED_HELPERS = [
    "_quote_py_string",
    "_find_matching_close",
    "_vendor_aliases_span",
    "_vendor_alias_entries",
    "_verify_alias_edit",
]

DEVICE_PY = '''class Vendor:
    JVL = "JVL"
    Kingsoft = "Kingsoft"
    Acme = "Acme"
    Zeta = "Zeta"

    # Vendors from manuf file #

VENDOR_ALIASES = {
    Vendor.Acme: (
        "Acme Corp",
        "Acme (Europe)",
    ),
    Vendor.JVL: ("JVL Industri Elektronik",),
    Vendor.Kingsoft: (
        "Kingsoft",
        "Kingsoft Corp.",
        "Kingsoft Office Software Corporation",
        "KINGSOFT OFFICE SOFTWARE CORPORATION LIMITED",
        "Kingsoft Corporation",
    ),
    Vendor.Zeta: (
        "Zeta Inc",
        "Zeta Co"
    ),
}

assert all(
    isinstance(value, tuple)
    for value in VENDOR_ALIASES.values()
)
'''


@pytest.fixture(params=MODULES, ids=lambda m: m.__name__)
def edit_alias(request):
    return request.param._edit_device_py_alias


def _aliases(content: str) -> dict[str, list[str]]:
    return {
        key: list(ast.literal_eval(value))
        for key, value in github_pr._vendor_alias_entries(content)
    }


def _assert_only_target_changed(before: str, after: str, enum: str, alias: str) -> None:
    old, new = _aliases(before), _aliases(after)
    key = f"Vendor.{enum}"
    assert new[key] == [*old.get(key, []), alias]
    assert {k: v for k, v in new.items() if k != key} == {
        k: v for k, v in old.items() if k != key
    }


def test_helpers_are_identical_across_copies() -> None:
    for name in SHARED_HELPERS:
        assert inspect.getsource(getattr(github_pr, name)) == inspect.getsource(
            getattr(batch_pr, name)
        ), name


def test_single_line_tuple_target_does_not_touch_next_entry(edit_alias) -> None:
    """JVL (single-line) is followed by multi-line Kingsoft: the NET-15575 bug."""
    out = edit_alias(DEVICE_PY, "JVL", "JVL Industrie Elektronik A/S")

    _assert_only_target_changed(DEVICE_PY, out, "JVL", "JVL Industrie Elektronik A/S")
    assert (
        '    Vendor.JVL: ("JVL Industri Elektronik", "JVL Industrie Elektronik A/S"),\n'
    ) in out
    assert _aliases(out)["Vendor.Kingsoft"] == _aliases(DEVICE_PY)["Vendor.Kingsoft"]


def test_multi_line_tuple_target_appends_inside_its_own_tuple(edit_alias) -> None:
    out = edit_alias(DEVICE_PY, "Kingsoft", "Kingsoft Ltd Shanghai")

    _assert_only_target_changed(DEVICE_PY, out, "Kingsoft", "Kingsoft Ltd Shanghai")
    assert (
        '        "Kingsoft Corporation",\n'
        '        "Kingsoft Ltd Shanghai",\n'
        "    ),\n"
    ) in out


def test_multi_line_tuple_followed_by_another_entry(edit_alias) -> None:
    out = edit_alias(DEVICE_PY, "Acme", "Acme GmbH")

    _assert_only_target_changed(DEVICE_PY, out, "Acme", "Acme GmbH")


def test_last_entry_in_dict_without_trailing_comma(edit_alias) -> None:
    out = edit_alias(DEVICE_PY, "Zeta", "Zeta Ltd")

    _assert_only_target_changed(DEVICE_PY, out, "Zeta", "Zeta Ltd")


def test_target_without_existing_entry_is_added_inside_the_dict(edit_alias) -> None:
    out = edit_alias(DEVICE_PY, "Brand", "Brand Intl")

    _assert_only_target_changed(DEVICE_PY, out, "Brand", "Brand Intl")
    assert list(_aliases(out))[-1] == "Vendor.Brand"
    assert "assert all(" in out


def test_empty_aliases_dict_gets_new_entry(edit_alias) -> None:
    content = (
        'class Vendor:\n    A = "A"\n\nVENDOR_ALIASES = {\n}\n\n'
        "assert all(\n    isinstance(value, tuple)\n)\n"
    )

    out = edit_alias(content, "A", "A Corp")

    assert _aliases(out) == {"Vendor.A": ["A Corp"]}


def test_parentheses_and_hash_inside_alias_strings(edit_alias) -> None:
    content = DEVICE_PY.replace(
        '    Vendor.JVL: ("JVL Industri Elektronik",),',
        '    Vendor.JVL: (\n        "JVL (Denmark) # old",\n        "JVL )",\n    ),',
    )

    out = edit_alias(content, "JVL", "JVL ApS")

    _assert_only_target_changed(content, out, "JVL", "JVL ApS")


def test_alias_with_quote_is_escaped(edit_alias) -> None:
    out = edit_alias(DEVICE_PY, "JVL", 'JVL "Motor" ApS')

    _assert_only_target_changed(DEVICE_PY, out, "JVL", 'JVL "Motor" ApS')


def test_long_single_line_tuple_is_expanded_one_per_line(edit_alias) -> None:
    long_alias = "JVL Industrie Elektronik A/S, Denmark and Subsidiaries"
    out = edit_alias(DEVICE_PY, "JVL", long_alias)

    _assert_only_target_changed(DEVICE_PY, out, "JVL", long_alias)
    assert max(len(line) for line in out.splitlines() if "JVL" in line) <= 88


def test_key_outside_vendor_aliases_is_not_used_as_anchor(edit_alias) -> None:
    content = DEVICE_PY.replace(
        "VENDOR_ALIASES = {",
        'OTHER = {\n    Vendor.JVL: (\n        "x",\n    ),\n}\n\nVENDOR_ALIASES = {',
    )

    out = edit_alias(content, "JVL", "JVL ApS")

    assert '    Vendor.JVL: (\n        "x",\n    ),' in out
    _assert_only_target_changed(content, out, "JVL", "JVL ApS")


def test_duplicate_key_is_refused(edit_alias) -> None:
    content = DEVICE_PY.replace(
        "    Vendor.Zeta: (",
        '    Vendor.JVL: (\n        "dup",\n    ),\n    Vendor.Zeta: (',
    )

    with pytest.raises(ValueError, match="more than once"):
        edit_alias(content, "JVL", "JVL ApS")


def test_streamlit_rejects_alias_that_already_exists() -> None:
    with pytest.raises(ValueError, match="already exists"):
        github_pr._edit_device_py_alias(DEVICE_PY, "JVL", "JVL Industri Elektronik")


def test_pipeline_skips_alias_that_already_exists() -> None:
    out = batch_pr._edit_device_py_alias(DEVICE_PY, "JVL", "JVL Industri Elektronik")

    assert out == DEVICE_PY


def _row(raw: str, *, status: str, duplicate_of: str | None = None, **kw):
    return batch_pr.BatchPrRow(
        vendor_name_raw=raw,
        jira_ticket="NET-1",
        status=status,
        verdict="LEGIT",
        confidence_score=None,
        official_name=kw.get("official_name"),
        enum_name=kw.get("enum_name"),
        duplicate_of=duplicate_of,
        should_add_alias=kw.get("should_add_alias", True),
        website=None,
        hardware_evidence=None,
        supported_protocols=None,
    )


def test_batch_with_aliases_for_single_and_multi_line_targets_stays_in_place() -> None:
    rows = [
        _row("JVL Industrie Elektronik A/S", status="DUPLICATE", duplicate_of="JVL"),
        _row("Kingsoft Ltd Shanghai", status="DUPLICATE", duplicate_of="Kingsoft"),
        _row("JVL ApS", status="DUPLICATE", duplicate_of="JVL"),
    ]
    types_py = "class VulnerabilityRelevanceSource:\n    pass\n"

    out, _types = batch_pr.apply_batch_edits(DEVICE_PY, types_py, rows)

    got = _aliases(out)
    want = _aliases(DEVICE_PY)
    want["Vendor.JVL"] += ["JVL Industrie Elektronik A/S", "JVL ApS"]
    want["Vendor.Kingsoft"] += ["Kingsoft Ltd Shanghai"]
    assert got == want
