"""Tests of the Wikidata lookup run by the taxonomy enhancer."""
import json
import runpy
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
import requests
import yaml

SOURCE = Path(__file__).resolve().parents[1] / "src"
ARABIDOPSIS = json.dumps(
    {
        "head": {"vars": ["ott", "wd", "img"]},
        "results": {
            "bindings": [
                {
                    "ott": {"type": "literal", "value": "309263"},
                    "wd": {"type": "uri", "value": "http://www.wikidata.org/entity/Q158695"},
                }
            ]
        },
    }
)


@pytest.fixture
def enhancer(tmp_path, monkeypatch):
    """Run the taxonomy enhancer on one sample of Arabidopsis thaliana.

    OpenTree is replaced by a resolver that matches the species to OTT id 309263.
    ``run(wikidata)`` executes the script, where ``wikidata`` receives each request
    sent to Wikidata and returns ``(status, body)``. Returns the sample's
    ``taxo_output`` directory.
    """
    source = tmp_path / "module" / "src"
    shutil.copytree(SOURCE, source)
    sample = tmp_path / "samples" / "s1"
    sample.mkdir(parents=True)
    (sample / "s1_metadata.tsv").write_text(
        "sample_id\tsample_type\tsource_taxon\ns1\tsample\tArabidopsis thaliana\n"
    )
    parameters = tmp_path / "params" / "user.yml"
    parameters.parent.mkdir()
    parameters.write_text(
        yaml.safe_dump(
            {
                "general": {"treated_data_path": str(tmp_path / "samples")},
                "taxo-info-fetching": {"recompute": False},
            }
        )
    )
    monkeypatch.syspath_prepend(str(source))
    monkeypatch.delitem(sys.modules, "taxo_resolver", raising=False)
    import git
    import opentree
    import taxo_resolver

    def resolve(samples_metadata, organism_header, do_taxo_resolving, path_to_results_folders, project_name):
        Path(path_to_results_folders, project_name + "_species.json").write_text("{}")
        return pd.DataFrame({"matched_name": ["Arabidopsis thaliana"], "ott_id": [309263]})

    monkeypatch.setattr(taxo_resolver, "taxa_lineage_appender", resolve)
    monkeypatch.setattr(opentree.OT, "about", lambda: {"taxonomy_about": {}})
    head = SimpleNamespace(head=SimpleNamespace(object=SimpleNamespace(hexsha="0" * 40)))
    monkeypatch.setattr(git, "Repo", lambda **options: head)

    def run(wikidata):
        def send(session, request, **options):
            status, body = wikidata(request)
            response = requests.Response()
            response.status_code = status
            response.url = request.url
            response._content = body.encode()
            return response

        monkeypatch.setattr(requests.Session, "send", send)
        runpy.run_path(str(source / "taxo_info_fetcher.py"), run_name="__main__")

    return run, sample / "taxo_output"


def test_wikidata_request_names_enpkg_as_user_agent(enhancer):
    run, _ = enhancer
    agents = []

    def wikidata(request):
        agents.append(request.headers["User-Agent"])
        return 200, ARABIDOPSIS

    run(wikidata)
    assert len(agents) == 1
    assert "github.com/enpkg/enpkg_full" in agents[0]


def test_refused_lookup_stops_and_the_next_run_retries_the_sample(enhancer):
    run, taxo_output = enhancer
    refusal = "Please set a user-agent and respect our robot policy https://w.wiki/4wJS"

    with pytest.raises(SystemExit) as stopped:
        run(lambda request: (403, refusal))
    message = str(stopped.value.code)
    assert "https://query.wikidata.org/sparql" in message
    assert "\n" not in message
    assert not (taxo_output / "s1_taxo_metadata.tsv").exists()

    run(lambda request: (200, ARABIDOPSIS))
    stored = pd.read_csv(taxo_output / "s1_taxo_metadata.tsv", sep="\t")
    assert list(stored["wd.value"]) == ["http://www.wikidata.org/entity/Q158695"]
