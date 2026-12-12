"""Tests of the per-sample taxonomy lookup used by the ISDB annotation."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from helpers import load_taxo_metadata  # noqa: E402


@pytest.fixture
def repository(tmp_path):
    """Sample A carries a taxonomy, sample B ran stage 03 without a match, sample C never ran it."""
    taxo_output = tmp_path / "A" / "taxo_output"
    taxo_output.mkdir(parents=True)
    (taxo_output / "A_taxo_metadata.tsv").write_text(
        "query_otol_species\tmatched_name\nArabidopsis thaliana\tArabidopsis thaliana\n"
    )
    (tmp_path / "B" / "taxo_output").mkdir(parents=True)
    (tmp_path / "B" / "taxo_output" / "B_species.json").write_text("{}")
    (tmp_path / "C").mkdir()
    return str(tmp_path)


def test_sample_with_taxonomy_gets_its_own(repository):
    taxonomy = load_taxo_metadata(repository, "A")
    assert list(taxonomy["query_otol_species"]) == ["Arabidopsis thaliana"]


@pytest.mark.parametrize("sample", ["B", "C"])
def test_sample_without_taxonomy_gets_none_after_one_with_taxonomy(repository, sample):
    load_taxo_metadata(repository, "A")
    assert load_taxo_metadata(repository, sample) is None
