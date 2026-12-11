from pathlib import Path

import pytest

from vektor_alloc import synth
from vektor_alloc.catalog import write_catalog_csv
from vektor_alloc.edge.collector import run_collector


@pytest.fixture(scope="session")
def fixture_catalog_csv(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("catalog") / "fixture_catalog.csv"
    write_catalog_csv(list(synth.FIXTURE_CATALOG.values()), path)
    return path


@pytest.fixture(scope="session")
def hospital_files(tmp_path_factory) -> dict:
    folder = tmp_path_factory.mktemp("hospital")
    rows, grouping, truth = synth.group_cases(synth.FIXTURE_CATALOG, synth.TEST_GROUP, seed=3)
    synth.write_rows(folder / "Fall.csv", synth.FALL_HEADER, rows)
    synth.write_rows(folder / "grouping.csv", synth.GROUPING_HEADER, grouping)
    return {"fall": folder / "Fall.csv", "grouping": folder / "grouping.csv", "truth": truth, "rows": rows}


@pytest.fixture(scope="session")
def edge_run(tmp_path_factory, hospital_files, fixture_catalog_csv) -> dict:
    out = tmp_path_factory.mktemp("edge_out")
    run = run_collector(hospital_files["fall"], out, hospital_files["grouping"], fixture_catalog_csv, audit_csv=True)
    return {"out": out, "manifest": run.manifest, "local": run.local_audit, "local_dir": run.local_dir}
