"""Tests of the NPClassifier endpoint queried by the structures metadata fetcher."""
import json
import runpy
import shutil
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
import yaml

SCRIPT = Path(__file__).resolve().parents[1] / "src" / "chemo_info_fetcher.py"
ETHANOL_CLASSES = json.dumps(
    {
        "class_results": ["Fatty alcohols"],
        "superclass_results": ["Fatty acyls"],
        "pathway_results": ["Fatty acids"],
        "isglycoside": False,
    }
)
WIKIDATA_ETHANOL = json.dumps(
    {
        "results": {
            "bindings": [
                {
                    "wd": {"value": "http://www.wikidata.org/entity/Q153"},
                    "ik": {"value": "LFQSCWFLJHTTHZ-UHFFFAOYSA-N"},
                    "isomeric_smiles": {"value": "CCO"},
                }
            ]
        }
    }
)


@pytest.fixture
def fetcher(tmp_path, monkeypatch):
    """Run the fetcher on one SIRIUS annotation against a fake classifier.

    ``run(classifier, endpoint=None, smiles="CCO")`` executes the script and returns
    its globals. ``classifier`` receives each request sent to the classifier and
    returns ``(status, body)`` or raises. ``endpoint`` is written to
    ``params/user.yml`` when given. ``smiles`` is the structure of the annotation,
    ethanol by default.
    """
    script = tmp_path / "module" / "src" / SCRIPT.name
    script.parent.mkdir(parents=True)
    shutil.copyfile(SCRIPT, script)
    workspace = tmp_path / "samples" / "sample" / "pos" / "sample_WORKSPACE_SIRIUS"
    workspace.mkdir(parents=True)
    database = tmp_path / "structures.db"
    monkeypatch.chdir(tmp_path)

    def run(classifier, endpoint=None, smiles="CCO"):
        (workspace / "compound_identifications.tsv").write_text(
            f"InChIkey2D\tsmiles\nLFQSCWFLJHTTHZ\t{smiles}\n"
        )
        fetching = {
            "sql_db_path": f"{tmp_path}/",
            "sql_db_name": database.name,
            "gnps_id": None,
        }
        if endpoint is not None:
            fetching["npclassifier_url"] = endpoint
        parameters = tmp_path / "params" / "user.yml"
        parameters.parent.mkdir(exist_ok=True)
        parameters.write_text(
            yaml.safe_dump(
                {
                    "general": {"treated_data_path": str(tmp_path / "samples")},
                    "chemo-info-fetching": fetching,
                }
            )
        )

        def send(session, request, **options):
            if urlsplit(request.url).path.endswith("/classify"):
                status, body = classifier(request)
            else:
                status, body = 200, WIKIDATA_ETHANOL
            response = requests.Response()
            response.status_code = status
            response.url = request.url
            response._content = body.encode()
            return response

        monkeypatch.setattr(requests.Session, "send", send)
        return runpy.run_path(str(script), run_name="__main__")

    return run, database


def stored_classifications(database):
    with sqlite3.connect(database) as connection:
        return connection.execute(
            "SELECT smiles, npc_pathway, npc_superclass, npc_class"
            " FROM structures_metadata"
        ).fetchall()


def test_default_endpoint_is_the_gnps2_classifier(fetcher):
    run, database = fetcher

    def classifier(request):
        if urlsplit(request.url).hostname != "npclassifier.gnps2.org":
            raise requests.ConnectTimeout(request=request)
        return 200, ETHANOL_CLASSES

    run(classifier)
    assert stored_classifications(database) == [
        ("CCO", "Fatty acids", "Fatty acyls", "Fatty alcohols")
    ]


def test_endpoint_is_read_from_user_parameters(fetcher):
    run, _ = fetcher
    requested = []

    def classifier(request):
        requested.append(request.url)
        return 200, ETHANOL_CLASSES

    run(classifier, endpoint="http://classifier.example/classify")
    assert requested == ["http://classifier.example/classify?smiles=CCO"]


@pytest.mark.parametrize(
    "smiles",
    [
        "C[N+](C)(C)C",
        "CC#N",
        "C%10CCCCC%10",
        "N[C@@H](C)C(=O)O",
        "F/C=C\\F",
    ],
)
def test_smiles_reaches_the_classifier_unaltered(fetcher, smiles):
    run, _ = fetcher
    received = []

    def classifier(request):
        received.append(parse_qs(urlsplit(request.url).query))
        return 200, ETHANOL_CLASSES

    run(classifier, smiles=smiles)
    assert received == [{"smiles": [smiles]}]


@pytest.mark.parametrize(
    "failure",
    [
        requests.ConnectTimeout("connection timed out"),
        requests.ConnectionError("connection refused"),
        requests.ReadTimeout("read timed out"),
        (502, "<title>502 Bad Gateway</title>"),
        (404, "<title>404 Not Found</title>"),
    ],
)
def test_unanswering_endpoint_stops_the_stage_without_writing(fetcher, failure):
    run, database = fetcher

    def classifier(request):
        if isinstance(failure, Exception):
            raise failure
        return failure

    with pytest.raises(SystemExit) as stopped:
        run(classifier, endpoint="http://classifier.example/classify")
    message = str(stopped.value.code)
    assert "http://classifier.example/classify" in message
    assert "\n" not in message
    assert not database.exists()


def test_rate_limited_request_is_retried_without_retry_after(fetcher, monkeypatch):
    run, _ = fetcher
    session = run(lambda request: (200, ETHANOL_CLASSES))["session"]
    monkeypatch.undo()
    statuses = [429, 200]
    served = []

    class RateLimited(BaseHTTPRequestHandler):
        def do_GET(self):
            status = statuses[len(served)]
            served.append(status)
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *arguments):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), RateLimited) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            response = session.get(f"http://127.0.0.1:{server.server_port}/sparql", timeout=5)
        finally:
            server.shutdown()
    assert response.status_code == 200
    assert served == [429, 200]


def test_structure_the_classifier_cannot_parse_is_recorded_as_unknown(fetcher):
    run, database = fetcher
    run(lambda request: (500, "<title>500 Internal Server Error</title>"))
    assert stored_classifications(database) == [
        ("CCO", "unknown", "unknown", "unknown")
    ]
