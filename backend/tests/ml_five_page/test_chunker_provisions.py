"""ML Five-Page Scan copy of tests/test_chunker_provisions.py: the same checks, run against app.ml_five_page. Generated from the 5-Page test on 3 Dec 2026; keep the two in step."""
"""Section and rule labels for knowledge chunks (2 Dec 2026). An Act's sections and the Rules' rules start with their number, not with the word "Section", so
the stored labels were a chapter at best and a cross-reference at worst. These pin how numbered provisions are read."""
from app.ml_five_page.rag.chunker import chunk_pages, provision_at, provision_kind, provision_markers


def _pages(*texts):
    return [{"page_number": i + 1, "text": t} for i, t in enumerate(texts)]


def _labels(pages, kind):
    return [label for _p, _o, label in provision_markers(pages, kind)]


def test_numbered_sections_of_an_act_are_read_in_order():
    pages = _pages("1. (1) This Act may be called the Act.\n2. In this Act, unless the context otherwise requires.\n", "3. Subject to the provisions of this Act.\n")
    assert _labels(pages, "Section") == ["Section 1", "Section 2", "Section 3"]


def test_a_footnote_numbered_lower_than_the_last_section_is_not_a_section():
    pages = _pages("1. Short title.—(1) This Act may be called the Act.\n2. Definitions.—In this Act ...\n3. Authentication of electronic records.—(1) ...\n"
                   "3A. Electronic signature.—(1) ...\n1. Ins. by Act 10 of 2009.\n2. Subs. by s. 22.\n3. Ins. by s. 4.\n")
    assert _labels(pages, "Section") == ["Section 1 — Short title", "Section 2 — Definitions", "Section 3 — Authentication of electronic records",
                                         "Section 3A — Electronic signature"]


def test_a_table_of_contents_is_not_read_as_sections():
    contents = "\n".join(f"{n}. Title of section {n}." for n in range(1, 20))
    pages = _pages(contents, "1. Short title.—(1) This Act may be called the Act.\n")
    labels = _labels(pages, "Section")
    assert labels[0] == "Arrangement of sections" and labels[1].startswith("Section 1")


def test_rules_carry_their_titles_and_schedules_are_named():
    pages = _pages("3. Notice given by Data Fiduciary to Data Principal.—(1) The notice shall ...\n4. Registration and obligations of Consent Manager.—(1) A person ...\n",
                   "FIRST SCHEDULE\n1. Conditions of registration.\n2. Obligations.\n")
    assert _labels(pages, "Rule") == ["Rule 3 — Notice given by Data Fiduciary to Data Principal", "Rule 4 — Registration and obligations of Consent Manager", "First Schedule"]


def test_the_provision_in_force_carries_over_to_the_next_page():
    markers = [(0, 10, "Section 7"), (1, 50, "Section 8")]
    assert provision_at(markers, 1, 20) == "Section 7" and provision_at(markers, 1, 60) == "Section 8" and provision_at(markers, 0, 5) is None


def test_a_document_that_is_not_an_act_or_rules_keeps_the_heading_pattern_only():
    assert provision_kind("govt_notification", "DPDP Board Members Update") is None
    assert provision_kind("dpdp_act", "DPDP Act 2023") == "Section" and provision_kind("dpdp_rules", "DPDP Rules") == "Rule"
    assert provision_kind("other", "IT Act 2000 (updated)") == "Section"
    pages = _pages("1. The Board has been constituted. " + "Text " * 50)
    assert all(c.metadata["section"] is None for c in chunk_pages(pages))       # no kind given: numbered lines are not read


def test_chunks_are_labelled_with_the_section_at_their_middle():
    body = "7. A Data Fiduciary may process personal data for certain legitimate uses. " + "word " * 300 + "\n8. (1) A Data Fiduciary shall be responsible. " + "more " * 20
    chunks = chunk_pages(_pages(body), kind="Section")
    assert chunks[0].metadata["section"] == "Section 7"
